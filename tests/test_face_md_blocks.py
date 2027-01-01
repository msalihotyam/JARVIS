"""FACEMD1: markdown -> typed blocks for the reading view (jarvis/face/md_blocks.py). Pure; no file, network or DB."""

import ast
import contextlib
import io
import os
import sys
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path

from jarvis.face import md_blocks as md
from jarvis.face.md_blocks import Inline
from tests.adversarial import HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "jarvis" / "face" / "md_blocks.py"

SAMPLE = (
    "# Title\n\nSome **bold** and *italic* and `code` and [a link](https://example.com/x).\n\n"
    "- one\n- two\n  - two.a\n  - two.b\n\n3. three\n4. four\n\n"
    "| L | C | R |\n|:--|:-:|--:|\n| 1 | 2 | 3 |\n\n"
    "```python\nprint('hi')\n```\n\n> [!NOTE]\n> careful\n\n---\n\n### End\nlast para\n"
)


def text(*parts):
    return tuple(Inline("text", p) for p in parts)


def links(doc):
    """Every link/image chip anywhere: block inlines, list items and their children, table header and rows."""
    groups = []
    for b in doc.blocks:
        groups += [b.inlines, *b.header, *(cell for row in b.rows for cell in row)]
        for item in b.items:
            groups += [item.inlines, *(c.inlines for c in kids(item))]
    return [i for g in groups for i in g if i.kind in ("link", "image")]


def kids(item):
    """Every child item of a list item, across all its child runs."""
    return [c for run in item.lists for c in run.items]


def flat(inl):
    return "".join(i.text for i in inl)


def shape(doc):
    """List blocks as [(item text, [child texts])] per block, for nesting asserts."""
    return [[(flat(i.inlines), [flat(c.inlines) for c in kids(i)]) for i in b.items] for b in doc.blocks]


def runs(doc):
    """List blocks as (ordered, start, [(item text, [(ordered, start, [child texts])])]) - every run's type and start."""
    def run(b):
        return (b.ordered, b.start, [(flat(i.inlines), [run(r)[:2] + ([flat(c.inlines) for c in r.items],)
                                                         for r in i.lists]) for i in b.items])
    return [run(b) for b in doc.blocks]


# Default_Ignorable_Code_Point that are not Cf (from Unicode DerivedCoreProperties), one per range end
IGNORABLE_NOT_CF = "͏ᅟᅠ឴឵᠋᠍᠏ㅤ︀️ﾠ\U000e0100\U000e01ef"


class StaticTests(unittest.TestCase):
    def test_pure_imports_and_no_io_calls(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
        self.assertLessEqual(imported, {"__future__", "csv", "re", "string", "unicodedata", "dataclasses",
                                        "urllib.parse", "json", "math"})
        called = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        self.assertFalse(called & {"open", "eval", "exec", "compile", "__import__"})

    def test_deterministic(self):
        self.assertEqual(md.parse(SAMPLE), md.parse(SAMPLE))


class AcceptanceTests(unittest.TestCase):
    def test_1_every_block_kind(self):
        doc = md.parse(SAMPLE)
        self.assertEqual(doc.refused, "")
        self.assertFalse(doc.truncated)
        self.assertEqual([b.kind for b in doc.blocks], ["heading", "paragraph", "list", "list", "table", "code",
                                                        "quote", "rule", "heading", "paragraph"])
        h, p, ul, ol, table, code, quote, _, h3, _ = doc.blocks
        self.assertEqual((h.level, h.inlines), (1, text("Title")))
        self.assertEqual(h3.level, 3)
        self.assertEqual(p.inlines, (
            Inline("text", "Some "), Inline("bold", "bold"), Inline("text", " and "), Inline("italic", "italic"),
            Inline("text", " and "), Inline("code", "code"), Inline("text", " and "),
            Inline("link", "a link", "https://example.com/x"), Inline("text", ".")))
        self.assertFalse(ul.ordered)
        self.assertEqual([i.inlines for i in ul.items], [text("one"), text("two")])
        self.assertEqual([c.inlines for c in kids(ul.items[1])], [text("two.a"), text("two.b")])
        self.assertEqual((ol.ordered, ol.start, len(ol.items)), (True, 3, 2))
        self.assertEqual(table.header, (text("L"), text("C"), text("R")))
        self.assertEqual(table.rows, ((text("1"), text("2"), text("3")),))
        self.assertEqual(table.align, ("left", "center", "right"))
        self.assertEqual((code.language, code.text), ("python", "print('hi')"))
        self.assertEqual((quote.note, quote.inlines), ("note", text("careful")))

    def test_1_heading_levels_cap_at_3_and_nesting_stops_at_2(self):
        self.assertEqual([b.level for b in md.parse("# a\n## b\n### c\n###### d\n").blocks], [1, 2, 3, 3])
        self.assertEqual(md.parse("####### x\n").blocks[0].kind, "paragraph")
        doc = md.parse("1. a\n   - b\n      - c\n")
        item = doc.blocks[0].items[0]
        self.assertEqual([c.inlines for c in kids(item)], [text("b"), text("c")])  # deeper -> level 2
        self.assertTrue(all(not c.lists for c in kids(item)))
        self.assertEqual([(r.kind, r.ordered) for r in item.lists], [("list", False)])

    def test_1_plain_quote_and_escapes(self):
        doc = md.parse("> just a quote\n\n\\*not italic\\* and \\`no code\\`\n")
        self.assertEqual((doc.blocks[0].kind, doc.blocks[0].note), ("quote", ""))
        self.assertEqual(doc.blocks[1].inlines, text("*not italic* and `no code`"))

    def test_2_raw_html_stays_visible_text(self):
        raw = '<script>alert(1)</script> <img src="http://x/y.png" onerror=z> <b>hi</b>'
        doc = md.parse(raw + "\n")
        self.assertEqual(doc.blocks[0].inlines, text(raw))
        self.assertEqual(md.parse("<div>\n\n# x\n").blocks[0].inlines, text("<div>"))

    def test_3_only_http_links_and_images_are_chips(self):
        doc = md.parse("[a](http://a.example/) ![cat](https://img.example/c.png)\n")
        self.assertEqual(links(doc), [Inline("link", "a", "http://a.example/"),
                                      Inline("image", "cat", "https://img.example/c.png")])
        self.assertEqual(links(md.parse("![](https://img.example/c.png)\n"))[0].text, "https://img.example/c.png")
        self.assertEqual(md.parse("hi! there\n").blocks[0].inlines, text("hi! there"))

    def test_4_streaming_closed_blocks_never_change(self):
        full = md.parse(SAMPLE)
        for k in range(len(SAMPLE) + 1):
            doc = md.parse(SAMPLE[:k])
            with self.subTest(k=k):
                self.assertEqual(doc.blocks[:doc.stable], full.blocks[:doc.stable])
                self.assertLessEqual(doc.stable, len(doc.blocks))
        self.assertEqual(md.parse(SAMPLE + "\n").stable, len(full.blocks))
        self.assertLess(md.parse("# a\n#").stable, 1 + 1)  # the growing "#" line is never final
        self.assertEqual(md.parse("para\n---").stable, 0)

    def test_4_unclosed_fence_is_code_to_the_end(self):
        doc = md.parse("intro\n\n```js\nlet a = 1;\n# not a heading\n\n- not a list\n")
        self.assertEqual([b.kind for b in doc.blocks], ["paragraph", "code"])
        self.assertEqual(doc.blocks[1].text, "let a = 1;\n# not a heading\n\n- not a list")
        self.assertEqual(doc.stable, 1)


def best_of_3(source):
    best = None
    for _ in range(3):
        start = time.perf_counter()
        doc = md.parse(source)
        took = time.perf_counter() - start
        best = took if best is None else min(best, took)
    return best, doc


class NegativeTests(unittest.TestCase):
    def test_1_unclosed_nested_and_list_fences(self):
        doc = md.parse("```\nnever closed\n- x\n")
        self.assertEqual([(b.kind, b.text) for b in doc.blocks], [("code", "never closed\n- x")])
        doc = md.parse("````text\n```\ninner\n```\n````\nafter\n")  # STUDIOCSV2: an md fence now renders
        self.assertEqual([b.kind for b in doc.blocks], ["code", "paragraph"])
        self.assertEqual((doc.blocks[0].language, doc.blocks[0].text), ("text", "```\ninner\n```"))
        doc = md.parse("- a\n```\ncode\n```\n- b\n")
        self.assertEqual([b.kind for b in doc.blocks], ["list", "code", "list"])
        self.assertEqual(doc.blocks[1].text, "code")
        doc = md.parse("- a\n  ```\n  - code\n")  # an indented fence in a list still opens code
        self.assertEqual(doc.refused, "")
        self.assertIn("code", [b.kind for b in doc.blocks])

    def test_2_ragged_or_headerless_table_is_paragraph(self):
        for source in ("| a | b |\n|---|---|\n| 1 | 2 | 3 |\n", "|---|---|\n| 1 | 2 |\n",
                       "| a | b |\n|---|\n| 1 | 2 |\n", "| a | b |\n| 1 | 2 |\n"):
            with self.subTest(source=source):
                self.assertEqual([b.kind for b in md.parse(source).blocks], ["paragraph"])

    def test_3_unsafe_schemes_stay_text(self):
        for href in ("javascript:alert(1)", "JaVaScRiPt:alert(1)", "file:///etc/passwd",
                     "data:text/html,<b>x</b>", "\\\\server\\share\\x", "//host.example/x", "HTTP://a.example/",
                     "Https://a.example/", "https://user@a.example/", "vbscript:x", "https:///nohost",
                     "https://a.example/a b", "ftp://a.example/"):
            for source in (f"[x]({href})\n", f"![x]({href})\n", f"- [x]({href})\n"):
                with self.subTest(source=source):
                    doc = md.parse(source)
                    self.assertEqual(doc.refused, "")
                    self.assertEqual(links(doc), [])

    def test_4_deep_nesting_huge_input_and_wide_table_are_capped(self):
        for source in (">" * 10_000 + " x", "- " * 10_000 + "x", "  " * 10_000 + "- x", "[" * 10_000,
                       "*" * 10_000 + "x", "`" * 10_000 + "x", "](" * 10_000, "[a](" * 10_000,
                       "1. " * 10_000, "#" * 10_000 + " x", "|" * 10_000 + "\n" + "|-" * 10_000):
            with self.subTest(source=source[:12]):
                doc = md.parse(source)
                self.assertEqual(doc.refused, "")
                self.assertLessEqual(len(doc.blocks), md.MAX_BLOCKS)
        doc = md.parse("**x** [y](https://a.example/) `z`\n" * 30_000)  # about 1 MB
        self.assertTrue(doc.truncated)
        self.assertLessEqual(len(doc.blocks), md.MAX_BLOCKS)
        wide = "|" + "h|" * 10_000 + "\n|" + "-|" * 10_000 + "\n|" + "c|" * 10_000 + "\n"
        table = md.parse(wide).blocks[0]
        self.assertEqual((table.kind, len(table.header), len(table.rows[0])), ("table", 64, 64))
        self.assertTrue(md.parse(wide).truncated)
        self.assertTrue(md.parse("| " + "x" * 5_000 + " |\n|---|\n").truncated)  # cell text cap

    def test_4_linear_time_against_plain_text(self):
        size = 1_000_000
        plain, _ = best_of_3(("plain words " * 8 + "\n") * (size // 97))
        for chunk in ("*a _b `c [d](e ![f] ", "> - 1. # ``` | ", "[" * 50 + "](" * 50 + "\n", "**_`" * 25 + "\n"):
            source = (chunk * (size // len(chunk) + 1))[:size]
            took, doc = best_of_3(source)
            with self.subTest(chunk=chunk[:10]):
                self.assertEqual(doc.refused, "")
                self.assertLess(took, plain * 25 + 0.05)

    def test_5_bidi_and_zero_width_removed_from_targets_kept_in_text(self):
        doc = md.parse("[a\u202eb](https://ex.example/a\u200bb\u202e\u2066c\ufeff)\n")
        self.assertEqual(links(doc), [Inline("link", "a\u202eb", "https://ex.example/abc")])
        self.assertEqual(md.parse("x\u202ey\u200bz\n").blocks[0].inlines, text("x\u202ey\u200bz"))

        def check(value):
            doc = md.parse(f"{value} [t{value}](https://a.example/{value}) ![i](https://b.example/?q={value})\n")
            self.assertEqual(doc.refused, "")
            for link in links(doc):
                self.assertTrue(link.href.startswith(("http://", "https://")))
                self.assertFalse([c for c in link.href if c in "\u200b\u200e\u200f\u202a\u202b\u202c\u202d"
                                  "\u202e\u2066\u2067\u2068\u2069\ufeff" or not c.isprintable()])

        each(self, HOSTILE_TEXT, check)

    def test_6_line_endings_give_same_blocks(self):
        lf = md.parse(SAMPLE)
        for source in (SAMPLE.replace("\n", "\r\n"), SAMPLE.replace("\n", "\r"),
                       # a "\r" is always followed by "\r\n" here, so no accidental CRLF pair forms
                       "".join(line + ("\r\n", "\n", "\r")[i % 3] for i, line in enumerate(SAMPLE.split("\n")))):
            with self.subTest(source=source[:20]):
                self.assertEqual(md.parse(source).blocks, lf.blocks)

    def test_8_nesting_is_relative_to_the_root_marker_indent(self):
        cases = {
            "- a\n- b\n": [[("a", []), ("b", [])]],
            " - a\n - b\n": [[("a", []), ("b", [])]],
            "  - a\n  - b\n": [[("a", []), ("b", [])]],
            "   - a\n   - b\n   - c\n": [[("a", []), ("b", []), ("c", [])]],
            "\t- a\n\t- b\n": [[("a", []), ("b", [])]],  # tab root (expands to 4)
            "  - a\n   - b\n": [[("a", []), ("b", [])]],  # root + 1 is still a sibling
            "  - a\n    - b\n  - c\n": [[("a", ["b"]), ("c", [])]],  # root + 2 nests
            "   1. a\n      - b\n   2. c\n": [[("a", ["b"]), ("c", [])]],
            "   - a\n- b\n  - c\n": [[("a", []), ("b", ["c"])]],  # root drifts 3 -> 0, child measured from 0
            "  - a\n  1. b\n": [[("a", [])], [("b", [])]],  # type switch at an indented root: new list
        }
        for source, want in cases.items():
            with self.subTest(source=source):
                self.assertEqual(shape(md.parse(source)), want)
        for child in ("  - c\n", "  1. c\n"):  # child overflow is dropped and flagged, never promoted to a root
            with self.subTest(child=child):
                doc = md.parse("- p\n" + child * (md.MAX_ITEMS + 3) + "- q\n")
                self.assertTrue(doc.truncated)
                self.assertEqual([(t, len(c)) for t, c in shape(doc)[0]], [("p", md.MAX_ITEMS), ("q", 0)])
                self.assertEqual(len(doc.blocks), 1)
        doc = md.parse("1. step\n\n   - a\n   - b\n")  # common LLM shape: blank line, then an indented list
        self.assertEqual([b.kind for b in doc.blocks], ["list", "list"])
        self.assertEqual(shape(doc)[1], [("a", []), ("b", [])])
        source = "  - a\n  - b\n    - b.1\n  - c\n\nend\n"
        full = md.parse(source)
        for k in range(len(source) + 1):
            doc = md.parse(source[:k])
            with self.subTest(k=k):
                self.assertEqual(doc.blocks[:doc.stable], full.blocks[:doc.stable])

    def test_11_every_list_run_keeps_its_own_type_and_start(self):
        ul, ol = False, True
        cases = {
            "- p\n  - u\n  1. o\n": [(ul, 1, [("p", [(ul, 1, ["u"]), (ol, 1, ["o"])])])],  # CDX-FACEMD1FIX F1 repro
            "- p\n  3. x\n  4. y\n": [(ul, 1, [("p", [(ol, 3, ["x", "y"])])])],  # child start kept
            "- p\n  0. x\n": [(ul, 1, [("p", [(ol, 0, ["x"])])])],
            "- p\n  999999999. x\n": [(ul, 1, [("p", [(ol, 999999999, ["x"])])])],
            "1. p\n   2. x\n   - u\n": [(ol, 1, [("p", [(ol, 2, ["x"]), (ul, 1, ["u"])])])],  # ol -> ul
            "- p\n  1. a\n  - b\n  5. c\n": [(ul, 1, [("p", [(ol, 1, ["a"]), (ul, 1, ["b"]), (ol, 5, ["c"])])])],
            "- p\n  - u\n      7. deep\n": [(ul, 1, [("p", [(ul, 1, ["u"]), (ol, 7, ["deep"])])])],  # level 3 -> 2
            "- p\n  - u\n  + v\n  * w\n": [(ul, 1, [("p", [(ul, 1, ["u", "v", "w"])])])],  # bullet char: same run
            "- p\n  1. a\n  2) b\n": [(ul, 1, [("p", [(ol, 1, ["a", "b"])])])],  # delimiter: same run
            "- p\n  - u\n  2. o\n  more\n": [(ul, 1, [("p", [(ul, 1, ["u"]), (ol, 2, ["o\nmore"])])])],
            # mixed nesting at both levels: each root run and each child run has its own type and start
            "4. a\n   - x\n   2. y\n- b\n  3. z\n  - w\n": [
                (ol, 4, [("a", [(ul, 1, ["x"]), (ol, 2, ["y"])])]),
                (ul, 1, [("b", [(ol, 3, ["z"]), (ul, 1, ["w"])])]),
            ],
            "- a\n  1. x\n7. b\n   - y\n": [(ul, 1, [("a", [(ol, 1, ["x"])])]), (ol, 7, [("b", [(ul, 1, ["y"])])])],
        }
        for source, want in cases.items():
            with self.subTest(source=source):
                self.assertEqual(runs(md.parse(source)), want)
        doc = md.parse("- p\n" + "  - c\n  1. d\n" * md.MAX_ITEMS + "- q\n")  # child cap counts every run
        self.assertTrue(doc.truncated)
        self.assertEqual([(t, len(c)) for t, c in shape(doc)[0]], [("p", md.MAX_ITEMS), ("q", 0)])
        self.assertEqual(len(doc.blocks[0].items[0].lists), md.MAX_ITEMS)
        source = "3. a\n   - x\n   2. y\n- b\n  4. z\n\nend\n"
        full = md.parse(source)
        for k in range(len(source) + 1):
            doc = md.parse(source[:k])
            with self.subTest(k=k):
                self.assertEqual(doc.blocks[:doc.stable], full.blocks[:doc.stable])

    def test_12_lines_of_a_capped_child_are_dropped_with_it(self):
        full = "  - c\n" * md.MAX_ITEMS
        kept = [("p", ["c"] * md.MAX_ITEMS)]
        cases = {  # CDX-FACEMD1FIX2 F1 repro first; every tail belongs to the dropped child, never to the last kept "c"
            "  7. dropped\n  tail\n": kept,
            "  - dropped\ntail\n": kept,  # unindented lazy line
            "  - dropped\n  tail\n  more\n": kept,
            "  - dropped\n      - deeper\n  tail\n": kept,  # level 3 under a dropped child: dropped too
            "  1. dropped\n  - dropped\n  ---\n": kept,  # other-type run and rule-like lazy line
            "  - dropped\n  tail\n- q\n  more\n  - k\n": kept + [("q\nmore", ["k"])],  # next root item resumes
            "  - dropped\n\ntail\n": None,  # blank line: tail is a paragraph again
            "  - dropped\n# h\n": None,
        }
        for tail, want in cases.items():
            with self.subTest(tail=tail):
                doc = md.parse("- p\n" + full + tail)
                self.assertTrue(doc.truncated)
                if want is None:
                    self.assertEqual(shape(doc)[0], kept)
                    self.assertEqual([b.kind for b in doc.blocks[1:]], ["paragraph" if "tail" in tail else "heading"])
                else:
                    self.assertEqual(shape(doc), [want])
        # the same at the top-level item cap: the last root item (MAX_ITEMS-th) is full, the next root spills into a new list
        doc = md.parse("- r\n" * (md.MAX_ITEMS - 1) + "- p\n" + full + "  7. dropped\n  tail\n- q\n  more\n")
        self.assertTrue(doc.truncated)
        self.assertEqual([len(b.items) for b in doc.blocks], [md.MAX_ITEMS, 1])
        self.assertEqual(shape(doc)[0][-1], kept[0])
        self.assertEqual(shape(doc)[1], [("q\nmore", [])])
        source = "- p\n" + full + "  - dropped\n  tail\n- q\n  more\n\nend\n"
        whole = md.parse(source)
        for k in range(len(source) - 40, len(source) + 1):  # prefixes around the dropped child stay stable
            doc = md.parse(source[:k])
            with self.subTest(k=k):
                self.assertEqual(doc.blocks[:doc.stable], whole.blocks[:doc.stable])

    def test_9_default_ignorable_removed_from_targets_kept_in_text(self):
        for ch in IGNORABLE_NOT_CF:
            with self.subTest(ch=hex(ord(ch))):
                doc = md.parse(f"[x{ch}](https://ex.example/a{ch}b)\n")
                self.assertEqual(links(doc), [Inline("link", f"x{ch}", "https://ex.example/ab")])
                doc = md.parse(f"[x](ht{ch}tps://ex.example/)\n")  # inside the scheme: stripped, then checked
                self.assertEqual(links(doc), [Inline("link", "x", "https://ex.example/")])
                doc = md.parse(f"[x]({ch}javascript:alert(1))\n")
                self.assertEqual(links(doc), [])
        for ch in "⁥￰\U000e0080":  # unassigned default-ignorables: the whole link stays text
            with self.subTest(ch=hex(ord(ch))):
                self.assertEqual(links(md.parse(f"[x](https://ex.example/a{ch}b)\n")), [])

    def test_10_links_helper_sees_children_and_table_cells(self):
        doc = md.parse("- a\n  - [c](https://c.example/)\n\n| [h](https://h.example/) |\n|---|\n"
                       "| [r](https://r.example/) |\n")
        self.assertEqual([i.href for i in links(doc)], ["https://c.example/", "https://h.example/",
                                                        "https://r.example/"])
        for href in ("javascript:alert(1)", "https://ex.example/͏"):
            source = f"- a\n  - [c]({href})\n\n| [h]({href}) |\n|---|\n| [r]({href}) |\n"
            with self.subTest(href=href):
                for link in links(md.parse(source)):
                    self.assertTrue(link.href.startswith("https://"))
                    self.assertFalse(set(link.href) & set(IGNORABLE_NOT_CF))

    def test_7_non_text_is_refused(self):
        class Sneaky(str):
            pass

        for value in (None, b"# x", bytearray(b"x"), 1, 1.5, ["# x"], {"a": 1}, object(), Sneaky("# x"),
                      True, False, -0.0):
            with self.subTest(value=repr(value)):
                self.assertEqual(md.parse(value), md.Doc(refused="not_text"))


def fence(lang, body, closed=True):
    return f"```{lang}\n{body}\n" + ("```\n" if closed else "")


def code(lang, body):
    return md.Block("code", language=lang, text=body)


def cells_of(*values):
    return tuple(text(v) if v else () for v in values)


class CsvTableTests(unittest.TestCase):
    """STUDIOCSV1: a closed csv/tsv fence is one table of plain-text cells; everything else is unchanged code."""

    def test_csv_and_tsv_fences_are_one_plain_text_table(self):
        want = md.Block("table", header=cells_of("ad", "adet"), rows=(cells_of("elma", "3"), cells_of("armut", "")),
                        align=("", ""))
        for source in (fence("csv", "ad,adet\nelma,3\narmut,"), fence("tsv", "ad\tadet\nelma\t3\narmut\t"),
                       fence("CSV", 'ad, adet\n"elma",3\n\narmut,')):
            with self.subTest(source=source):
                self.assertEqual(md.parse(source), md.Doc(blocks=(want,), stable=1))

    def test_ragged_rows_are_padded_or_cut_to_the_header(self):
        doc = md.parse(fence("csv", "a,b,c\n1\n1,2,3,4,5"))
        self.assertEqual(doc.blocks[0].rows, (cells_of("1", "", ""), cells_of("1", "2", "3")))
        self.assertFalse(doc.truncated)

    def test_caps_set_truncated_like_pipe_tables(self):
        wide, long_ = ",".join(str(i) for i in range(65)), "x" * 1001
        cases = {"cols": fence("csv", f"{wide}\n{wide}"), "rows": fence("csv", "h\n" + "\n".join("r" * 501)),
                 "cell": fence("csv", f"h\n{long_}")}
        for name, source in cases.items():
            with self.subTest(cap=name):
                doc = md.parse(source)
                self.assertTrue(doc.truncated)
                table = doc.blocks[0]
                self.assertEqual(table.kind, "table")
                self.assertLessEqual(len(table.header), md.MAX_TABLE_COLS)
                self.assertLessEqual(len(table.rows), md.MAX_TABLE_ROWS)
                self.assertTrue(all(len(c[0].text) <= md.MAX_CELL_CHARS for r in table.rows for c in r if c))
        self.assertEqual(len(md.parse(cases["cols"]).blocks[0].header), 64)
        self.assertEqual(len(md.parse(cases["rows"]).blocks[0].rows), 500)
        self.assertEqual(md.parse(cases["cell"]).blocks[0].rows, ((text("x" * 1000),),))
        at_cap = fence("csv", ",".join("h" * 64) + "\n" + "y" * 1000 + "\n" + "\n".join("y" * 499))
        self.assertFalse(md.parse(at_cap).truncated)

    def test_fallbacks_keep_the_code_block(self):
        huge = "x" * 131_073  # over csv.field_size_limit(): csv.Error
        for lang, body in (("csv", "only,one,row"), ("tsv", "h"), ("csv", ""), ("csv", "\n\n"),
                           ("csv", f"a,b\n{huge},1")):
            with self.subTest(body=body[:20]):
                as_text = md.parse(fence("text", body))  # what any non-table fence gives today, caps included
                want = md.Doc(blocks=tuple(replace(b, language=lang) for b in as_text.blocks), stable=1,
                              truncated=as_text.truncated)
                self.assertEqual(md.parse(fence(lang, body)), want)
                self.assertEqual(want.blocks[0].kind, "code")

    def test_unclosed_fence_stays_code_and_not_final(self):
        self.assertEqual(md.parse(fence("csv", "a,b\n1,2", closed=False)),
                         md.Doc(blocks=(code("csv", "a,b\n1,2"),), stable=0))
        growing = md.parse("```csv\na,b\n1,2\n```")  # closer line may still grow: a table, not final yet
        self.assertEqual((growing.blocks[0].kind, growing.stable), ("table", 0))

    def test_negative_cells_are_never_interpreted(self):
        doc = md.parse(fence("csv", 'h,i,j\n"=cmd|\' /C calc\'!A0","<b>x</b>","[a](http://x)"'))
        self.assertEqual(doc.blocks[0].rows, (cells_of("=cmd|' /C calc'!A0", "<b>x</b>", "[a](http://x)"),))
        self.assertEqual(links(doc), [])

    def test_other_fence_languages_are_unchanged(self):
        for lang in ("", "python", "json", "csvx", "tsv2"):  # markdown: MdFenceTests (STUDIOCSV2)
            with self.subTest(lang=lang):
                self.assertEqual(md.parse(fence(lang, "a,b\n1,2")),
                                 md.Doc(blocks=(code(lang, "a,b\n1,2"),), stable=1))

    def test_negative_hostile_cells_never_raise_and_stay_text(self):
        def check(value):
            doc = md.parse(fence("csv", f"h,i\n{value},{value}"))
            self.assertEqual(doc.refused, "")
            for b in doc.blocks:
                inl = [i for c in (*b.header, *(c for r in b.rows for c in r)) for i in c]
                self.assertTrue(all(i.kind == "text" and i.href == "" for i in inl))
        each(self, HOSTILE_TEXT, check)


class MdFenceTests(unittest.TestCase):
    """STUDIOCSV2: a closed md/markdown fence is its blocks, one level deep; everything else is unchanged."""

    BODY = "# Baslik\n\nmetin **kalin**\n\n- a\n- b\n\n| x | y |\n|---|---|\n| 1 | 2 |"

    def test_closed_md_fence_is_its_blocks(self):
        want = md.parse(self.BODY + "\n").blocks
        self.assertEqual([b.kind for b in want], ["heading", "paragraph", "list", "table"])
        for lang in ("md", "markdown", "MD", "Markdown"):
            with self.subTest(lang=lang):
                self.assertEqual(md.parse(fence(lang, self.BODY)), md.Doc(blocks=want, stable=4))
        # the row CsvTableTests used to hold: ```markdown is no longer a code block
        self.assertEqual(md.parse(fence("markdown", "a,b\n1,2")), md.Doc(blocks=(md.Block("paragraph", inlines=text(
            "a,b\n1,2")),), stable=1))
        doc = md.parse("once\n\n" + fence("md", "# ic") + "sonra\n")
        self.assertEqual(([b.kind for b in doc.blocks], doc.stable), (["paragraph", "heading", "paragraph"], 2))  # the open last paragraph may still grow

    def test_nested_md_fence_stays_code(self):
        doc = md.parse("````md\n# ic\n```md\n# derin\n```\n````\n")
        self.assertEqual(doc, md.Doc(blocks=(md.parse("# ic\n").blocks[0], code("md", "# derin")), stable=2))

    def test_negative_ten_deep_md_fences_render_one_level(self):
        source = "x"
        for size in range(4, 14):  # innermost fence 4 backticks, outermost 13: each one strictly inside the next
            source = f"{'`' * size}md\n{source}\n{'`' * size}"
        lines = source.split("\n")
        doc = md.parse(source + "\n")
        self.assertEqual(doc, md.Doc(blocks=(code("md", "\n".join(lines[2:-2])),), stable=1))

    def test_inner_blocks_count_against_max_blocks(self):
        doc = md.parse("p\n\n" * (md.MAX_BLOCKS - 2) + fence("md", "a\n\nb\n\nc") + "sonra\n")
        self.assertTrue(doc.truncated)
        self.assertEqual(len(doc.blocks), md.MAX_BLOCKS)
        self.assertEqual([b.inlines for b in doc.blocks[-2:]], [text("a"), text("b")])

    def test_inner_truncation_propagates(self):
        table = "| h |\n|---|\n| {} |"
        doc = md.parse(fence("md", table.format("x" * (md.MAX_CELL_CHARS + 1))))
        self.assertEqual(([b.kind for b in doc.blocks], doc.truncated), (["table"], True))
        self.assertFalse(md.parse(fence("md", table.format("x" * md.MAX_CELL_CHARS))).truncated)

    def test_unclosed_md_fence_stays_code_and_not_final(self):
        self.assertEqual(md.parse(fence("md", "# a\n\nb", closed=False)),
                         md.Doc(blocks=(code("md", "# a\n\nb"),), stable=0))
        growing = md.parse("```md\n# a\n```")  # closer line may still grow: rendered, not final yet
        self.assertEqual(([b.kind for b in growing.blocks], growing.stable), (["heading"], 0))

    def test_other_fence_languages_are_unchanged(self):
        for lang in ("", "mdx", "markdownx", "md5", "text", "python"):
            with self.subTest(lang=lang):
                self.assertEqual(md.parse(fence(lang, "# a")), md.Doc(blocks=(code(lang, "# a"),), stable=1))
        self.assertEqual(md.parse(fence("csv", "a,b\n1,2")).blocks[0].kind, "table")

    def test_empty_md_fence_stays_code(self):
        for body in ("", "\n\n", "   "):
            with self.subTest(body=body):
                self.assertEqual(md.parse(fence("md", body)), md.Doc(blocks=(code("md", body),), stable=1))

    def test_negative_html_and_unsafe_links_stay_text(self):
        body = "<b>x</b> [a](javascript:alert(1)) <script>y</script>"
        doc = md.parse(fence("md", body))
        self.assertEqual(doc.blocks, md.parse(body + "\n").blocks)
        self.assertEqual(links(doc), [])
        self.assertIn("<b>x</b>", "".join(i.text for i in doc.blocks[0].inlines))

    def test_negative_hostile_inner_text_never_raises(self):
        def check(value):
            doc = md.parse(fence("md", f"{value}\n\n[l]({value})"))
            self.assertEqual(doc.refused, "")
            self.assertTrue(all(i.href.startswith(("http://", "https://")) for i in links(doc)))
        each(self, HOSTILE_TEXT, check)


_ARMED = {"thread": None}
_EVENTS: list = []


def _audit(event, args):
    if _ARMED["thread"] == threading.get_ident():  # only the parsing thread; other threads never pollute the record
        _EVENTS.append((event, str(args)[:80]))


sys.addaudithook(_audit)  # cannot be removed: _ARMED gates it
WRITE_EVENTS = ("os.mkdir", "os.rmdir", "os.remove", "os.rename", "os.replace", "os.truncate", "os.chmod", "os.link",
                "os.symlink", "os.utime", "os.chdir", "os.putenv", "os.unsetenv", "shutil.", "tempfile.")
CALL_EVENTS = ("socket.", "http.", "urllib.", "ftplib.", "smtplib.", "subprocess.", "os.system", "os.exec", "os.spawn",
               "os.posix_spawn", "os.startfile", "os.kill", "winreg.", "ctypes.", "_winapi.", "webbrowser.", "sqlite3.",
               "import", "exec", "compile")
PATHS = ("data\\jarvis.db", "data/jarvis.db", "~\\.jarvis\\x", "~/.Jarvis/x", ".env", ".ENV.local", "\\\\server\\share\\f",
         "C:\\dev\\JARVIS\\data\\jarvis.db")
DOCS = (SAMPLE, fence("md", MdFenceTests.BODY), fence("markdown", "# a\n\n```csv\na,b\n1,2\n```"),
        fence("csv", "a,b\n1,2"), "````md\n# ic\n```md\n# derin\n```\n````\n", fence("md", "# a", closed=False),
        fence("md", "| h |\n|---|\n| " + "x" * (md.MAX_CELL_CHARS + 1) + " |"),
        *(fence("md", f"{p}\n\n[l]({p}) [f](file:///{p}) ![i]({p}) <{p}>") for p in PATHS),
        *(fence("md", f"{v}\n\n[l]({v})") for v in HOSTILE_TEXT),
        "[a][r]\n\n[r]: data/jarvis.db\n", "<file:///C:/dev/JARVIS/.env>\n", "<div>\n<img src=\"~/.jarvis/x\">\n</div>\n")


class MdFenceNegativeTests(unittest.TestCase):
    """STUDIOCSV2 spec negative_tests 1-3 (as STUDIOCSV1): the parser never touches the disk, the network or a process."""

    def events(self, call):
        _EVENTS.clear()
        _ARMED["thread"] = threading.get_ident()
        try:
            call()
        finally:
            _ARMED["thread"] = None
        return list(_EVENTS)

    def parse_all(self):
        # shortcut: os.stat/os.path.exists/os.getenv raise no audit event, so a bare stat is not caught; the
        # StaticTests import whitelist (no os/pathlib) is the guard for that, upgrade if md_blocks ever imports os.
        threads, out, err, docs = threading.active_count(), io.StringIO(), io.StringIO(), []
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertNoLogs(level="DEBUG"):
            seen = self.events(lambda: docs.extend(md.parse(d) for d in DOCS))
        self.assertEqual([d.refused for d in docs], [""] * len(DOCS))  # a refused parse would pass vacuously
        self.assertEqual((threading.active_count(), out.getvalue(), err.getvalue()), (threads, "", ""))
        return seen

    def test_hook_is_live(self):  # a dead hook would make the three negatives pass vacuously
        seen = self.events(lambda: open(os.devnull, "rb").close())
        self.assertIn("open", [e for e, _ in seen])

    def test_negative_1_parse_writes_nothing_so_git_status_stays_clean(self):
        seen = self.parse_all()
        self.assertEqual([e for e in seen if e[0] in ("open", "os.listdir", "os.scandir", "glob.glob")
                          or e[0].startswith(WRITE_EVENTS)], [])

    def test_negative_2_no_model_auth_or_network_call(self):
        seen = self.parse_all()
        self.assertEqual([e for e in seen if e[0].startswith(CALL_EVENTS)], [])

    def test_negative_3_live_db_home_and_env_files_never_opened(self):
        seen = self.parse_all()
        self.assertEqual([e for e in seen if e[0] in ("open", "os.listdir", "os.scandir", "glob.glob")
                          or e[0].startswith("sqlite3.")], [])
        for p in PATHS:  # the paths stay inert text in the result
            doc = md.parse(fence("md", f"[l]({p}) ![i]({p})"))
            with self.subTest(path=p):
                self.assertEqual(links(doc), [])


class ChartValueTests(unittest.TestCase):
    """A chart with a value that is no number stays the code block it was written as."""

    def refused(self, values):
        for kind in ("line", "bar"):
            body = ('{"type": "%s", "title": "T", "labels": ["a", "b"], "series": [{"name": "s", "values": [1, 2]}, '
                    '{"name": "t", "values": %s}]}' % (kind, values))
            with self.subTest(kind=kind, values=values):
                self.assertEqual([b.kind for b in md.parse(fence("chart", body)).blocks], ["code"])

    def test_the_same_chart_of_numbers_is_a_chart(self):
        for kind in ("line", "bar"):
            body = '{"type": "%s", "title": "T", "labels": ["a", "b"], "series": [{"name": "s", "values": [1, 2]}]}' % kind
            self.assertEqual([b.kind for b in md.parse(fence("chart", body)).blocks], ["chart"])

    def test_neg_a_series_of_nulls_is_refused(self):
        self.refused("[null, null]")

    def test_neg_a_text_value_in_a_chart_is_refused(self):
        for values in ('["1", 2]', '["", 2]', '["null", 2]', "[true, 2]", "[[], 2]", "[NaN, 2]", "[1e999, 2]",
                       '["1", null]', '[null, "null"]', "[true, null]", "[null, NaN]", "[null, 1e999]", "[null, {}]"):
            self.refused(values)

    def test_a_null_beside_a_number_is_kept_as_no_value(self):
        for values, want in (("[null, 2]", (None, 2.0)), ("[1, null]", (1.0, None))):
            for kind in ("line", "bar"):
                body = '{"type": "%s", "title": "T", "labels": ["a", "b"], "series": [{"name": "s", "values": %s}]}' % (kind, values)
                with self.subTest(kind=kind, values=values):
                    block, = md.parse(fence("chart", body)).blocks
                    self.assertEqual((block.kind, block.series), ("chart", (("s", want),)))
