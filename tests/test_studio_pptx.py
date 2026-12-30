"""PPTXOUT1: PowerPoint producer from structured content, bytes only (jarvis/studio_pptx.py)."""

import ast
import builtins
import datetime
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import types
import unicodedata
import unittest
import zipfile
import zlib
from unittest import mock
from xml.etree import ElementTree

from jarvis import image_header, studio_deps, studio_pptx
from jarvis.studio_deps import STUDIO_MISSING, Refused
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

render = studio_pptx.render_pptx
MISSING = Refused(STUDIO_MISSING)


class StrSub(str):
    pass


def bad(field):
    return Refused("bad_input:" + field)


def deck(*slides, title="Sunum", **extra):
    return {"title": title, "slides": list(slides), **extra}


def bul(text="b", level=0):
    return {"text": text, "level": level}


def bullets(items=(), title="s"):
    return {"type": "bullets", "title": title, "bullets": list(items)}


def table(rows, title="s", **extra):
    return {"type": "table", "title": title, "rows": rows, **extra}


SAMPLE = deck(
    bullets([bul("Bir", 0), bul("İki", 1), bul("Üç", 2)], title="Gündem"),
    table([["Ad", "Not"], ["Ali"], ["Ayşe", "90"]], title="Notlar", header=True),
    table([["x"]], title="Tek"),
    bullets([], title="Boş"),
    subtitle="Alt başlık",
)


def columns(left=(), right=(), title="s", **extra):
    return {"type": "columns", "title": title, "left": list(left), "right": list(right), **extra}


def picture(data, title="s", **extra):
    return {"type": "picture", "title": title, "picture": data, **extra}


def chunk(name, body):
    return len(body).to_bytes(4, "big") + name + body + zlib.crc32(name + body).to_bytes(4, "big")


def png_of(kind, *chunks, width=2, height=1):
    """A png of 2 x 1 pixels with these depth/colour/.../interlace bytes and these chunks after the header."""
    size = width.to_bytes(4, "big") + height.to_bytes(4, "big")
    return b"\x89PNG\r\n\x1a\n" + b"".join(chunk(*one) for one in ((b"IHDR", size + kind), *chunks))


def png(width=2, height=1):
    size = width.to_bytes(4, "big") + height.to_bytes(4, "big")
    pixels = zlib.compress((b"\x00" + b"\x80" * width) * height)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", size + b"\x08\x00\x00\x00\x00")
            + chunk(b"IDAT", pixels) + chunk(b"IEND", b""))


def jpeg(width=2, height=1):
    frame = b"\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x01\x01\x11\x00"
    return (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            b"\xff\xc0\x00\x0b" + frame + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x00\xff\xd9")


WEBP = b"RIFF" + (22).to_bytes(4, "little") + b"WEBPVP8X" + (10).to_bytes(4, "little") + bytes(4) + b"\x01\0\0\0\0\0"


def lib_missing():
    """find_spec reports every module missing: the real require() refuses."""
    return mock.patch.object(importlib.util, "find_spec", return_value=None)


def chars(total):
    """Table rows whose cells hold exactly `total` characters (500 per cell, 12 cells per row)."""
    cells = ["x" * 500] * (total // 500) + (["x" * (total % 500)] if total % 500 else [])
    return [cells[i:i + 12] for i in range(0, len(cells), 12)]


class ContractTests(unittest.TestCase):
    """Every GİRDİ SÖZLEŞMESİ line, judged with the library reported missing."""

    def check(self, value, expected):
        with lib_missing():
            self.assertEqual(render(value), expected)

    def test_deck_is_dict_with_title_optional_subtitle_and_slides(self):
        self.check(deck(), MISSING)
        self.check(deck(subtitle="alt"), MISSING)
        self.check([("title", "x"), ("slides", [])], bad("deck"))
        self.check(deck(notes="gizli"), bad("deck"))
        self.check({"slides": []}, bad("title"))
        self.check({"title": "x"}, bad("slides"))

    def test_title_1_to_200_no_newline(self):
        self.check(deck(title="x" * 200), MISSING)
        self.check(deck(title="  " + "x" * 200 + "  "), MISSING)
        self.check(deck(title="x" * 201), bad("title"))
        self.check(deck(title=""), bad("title"))
        self.check(deck(title="   "), bad("title"))
        self.check(deck(title="a\nb"), bad("title"))
        self.check(deck(title="a\rb"), bad("title"))
        self.check(deck(title=StrSub("x")), bad("title"))

    def test_subtitle_0_to_300(self):
        self.check(deck(subtitle=""), MISSING)
        self.check(deck(subtitle="x" * 300), MISSING)
        self.check(deck(subtitle="x" * 301), bad("subtitle"))
        self.check(deck(subtitle=None), bad("subtitle"))
        self.check(deck(subtitle=StrSub("x")), bad("subtitle"))

    def test_slides_list_of_0_to_100(self):
        self.check(deck(*[bullets()] * 100), MISSING)
        self.check(deck(*[bullets()] * 101), bad("slides"))
        self.check({"title": "x", "slides": (bullets(),)}, bad("slides"))
        self.check(deck("not a slide"), bad("slide"))

    def test_slide_type_bullets_or_table(self):
        self.check(deck({"title": "s", "bullets": []}), bad("slide_type"))
        self.check(deck({"type": "image", "title": "s"}), bad("slide_type"))
        self.check(deck({"type": StrSub("bullets"), "title": "s", "bullets": []}), bad("slide_type"))

    def test_slide_title_1_to_200(self):
        self.check(deck(bullets(title="x" * 200), table([["x"]], title="x" * 200)), MISSING)
        self.check(deck(bullets(title="")), bad("slide_title"))
        self.check(deck(bullets(title="x" * 201)), bad("slide_title"))
        self.check(deck(table([["x"]], title="")), bad("slide_title"))
        self.check(deck({"type": "bullets", "bullets": []}), bad("slide_title"))

    def test_bullets_list_0_to_12_of_text_and_level(self):
        self.check(deck(bullets([bul()] * 12)), MISSING)
        self.check(deck(bullets([bul()] * 13)), bad("bullets"))
        self.check(deck({"type": "bullets", "title": "s"}), bad("bullets"))
        self.check(deck({"type": "bullets", "title": "s", "bullets": (bul(),)}), bad("bullets"))
        self.check(deck(bullets(["metin"])), bad("bullet"))
        self.check(deck(bullets([{"text": "x"}])), bad("bullet"))
        self.check(deck(bullets([dict(bul(), href="x")])), bad("bullet"))

    def test_bullet_text_1_to_500(self):
        self.check(deck(bullets([bul("x" * 500)])), MISSING)
        self.check(deck(bullets([bul("")])), bad("text"))
        self.check(deck(bullets([bul("x" * 501)])), bad("text"))

    def test_bullet_level_int_0_to_2(self):
        self.check(deck(bullets([bul("x", 0), bul("x", 1), bul("x", 2)])), MISSING)
        for level in (-1, 3, True, False, 1.0, "1", None):
            self.check(deck(bullets([bul("x", level)])), bad("level"))

    def test_table_rows_cells_and_header(self):
        self.check(deck(table([[""] * 12] * 50, header=False)), MISSING)
        self.check(deck(table([["x" * 500]], header=True)), MISSING)
        self.check(deck(table([])), bad("rows"))
        self.check(deck(table([["x"]] * 51)), bad("rows"))
        self.check(deck(table([[]])), bad("rows"))
        self.check(deck(table([["x"] * 13])), bad("rows"))
        self.check(deck(table([("x",)])), bad("rows"))
        self.check(deck(table("x")), bad("rows"))
        self.check(deck({"type": "table", "title": "s"}), bad("rows"))
        self.check(deck(table([["x" * 501]])), bad("cell"))
        self.check(deck(table([[1]])), bad("cell"))
        self.check(deck(table([["x"]], header=1)), bad("header"))

    def test_unknown_keys_refused(self):
        self.check(deck(dict(bullets(), notes="gizli")), bad("slide"))
        self.check(deck(dict(bullets(), rows=[["x"]])), bad("slide"))
        self.check(deck(table([["x"]], merge=True)), bad("slide"))
        self.check(deck(table([["x"]]), extra=1), bad("deck"))

    def test_total_characters_at_most_200000(self):
        # deck title "T" + slide title "s" + cells = 200000 exactly
        self.check(deck(table(chars(199998)), title="T"), MISSING)
        self.check(deck(table(chars(199999)), title="T"), bad("too_much"))
        self.check(deck(*[table(chars(6000))] * 34, title="T"), bad("too_much"))


HOSTILE_VALUES = tuple(v for v in HOSTILE_NUMBERS if v != "1") + (
    StrSub("x"),  # str subclass
    b"x",  # bytes
    [["x"]],  # nested lists
    {"x": 1},  # dict where a list, str or int is expected
    "x" * 10**6,  # 10**6-char string
)
NON_LIST = tuple(v for v in HOSTILE_VALUES if type(v) is not list)

# XML 1.0 cannot carry these; tab, LF and CR stay allowed
CONTROL = (
    [chr(c) for c in range(0x00, 0x09)]
    + ["\x0b", "\x0c"]
    + [chr(c) for c in range(0x0E, 0x20)]
    + ["\ud800", "\udbff", "\udc00", "\udfff", "￾", "￿"]
)


class HostileInputTests(unittest.TestCase):
    """tests.adversarial corpus in every field: a bad_input refusal, never an exception."""

    def refused(self, value, field=None):
        with lib_missing():
            out = render(value)
        self.assertIsInstance(out, Refused)
        if field is None:
            self.assertTrue(out.reason.startswith("bad_input:"), out)
        else:
            self.assertEqual(out, bad(field))

    def test_hostile_values_in_every_field(self):
        each(self, HOSTILE_VALUES, lambda v: self.refused(v, "deck"))
        each(self, HOSTILE_VALUES, lambda v: self.refused(deck(title=v), "title"))
        each(self, HOSTILE_VALUES, lambda v: self.refused(deck(subtitle=v), "subtitle"))
        each(self, HOSTILE_VALUES, lambda v: self.refused({"title": "x", "slides": v}))
        each(self, HOSTILE_VALUES, lambda v: self.refused(deck(v)))
        each(self, HOSTILE_VALUES, lambda v: self.refused(deck({"type": v, "title": "s"}), "slide_type"))
        each(self, HOSTILE_VALUES, lambda v: self.refused(deck(bullets(title=v)), "slide_title"))
        each(self, NON_LIST, lambda v: self.refused(deck({"type": "bullets", "title": "s", "bullets": v}), "bullets"))
        each(self, HOSTILE_VALUES, lambda v: self.refused(deck(bullets([v])), "bullet"))
        each(self, HOSTILE_VALUES, lambda v: self.refused(deck(bullets([bul(v)])), "text"))
        each(self, HOSTILE_VALUES + ("1",), lambda v: self.refused(deck(bullets([bul("x", v)])), "level"))
        each(self, NON_LIST, lambda v: self.refused(deck(table(v)), "rows"))
        each(self, NON_LIST, lambda v: self.refused(deck(table([v])), "rows"))
        each(self, HOSTILE_VALUES, lambda v: self.refused(deck(table([[v]])), "cell"))
        each(self, HOSTILE_VALUES[2:] + ("1",), lambda v: self.refused(deck(table([["x"]], header=v)), "header"))

    def test_hostile_text_never_raises(self):
        def check(text):
            with lib_missing():
                self.assertIn(render(deck(bullets([bul(text)]))), (MISSING, bad("text")))
                self.assertIn(render(deck(table([[text]]))), (MISSING, bad("cell"), bad("cell_script")))
                self.assertIn(render(deck(subtitle=text)), (MISSING, bad("subtitle")))

        each(self, HOSTILE_TEXT, check)

    def test_deep_nesting_refused(self):
        nested = ["x"]
        for _ in range(10000):
            nested = [nested]
        self.refused(deck(table([nested])), "cell")
        self.refused(deck(bullets([nested])), "bullet")

    def test_xml_invalid_control_characters_refused(self):
        def check(ch):
            self.refused(deck(title="T" + ch), "title")
            self.refused(deck(title=ch + "T"), "title")
            self.refused(deck(subtitle="a" + ch), "subtitle")
            self.refused(deck(bullets(title="a" + ch)), "slide_title")
            self.refused(deck(table([["x"]], title="a" + ch)), "slide_title")
            self.refused(deck(bullets([bul("a" + ch)])), "text")
            self.refused(deck(table([["a" + ch]])), "cell")

        each(self, CONTROL, check)

    def test_tab_newline_carriage_return_allowed_in_text(self):
        with lib_missing():
            self.assertEqual(render(deck(bullets([bul("a\tb\nc")]), table([["a\nb"]]))), MISSING)

    def test_cr_in_body_and_cell_refused(self):
        for value in ("c\rd", "c\r\r\nd", "c\n\rd", "\r"):
            with self.subTest(value=value):
                self.refused(deck(bullets([bul(value)])), "text")
                self.refused(deck(table([[value]])), "cell")
                self.refused(deck(subtitle=value), "subtitle")
                self.refused(deck(bullets(title=value)), "slide_title")

    def test_neg_bare_cr_is_still_refused(self):
        for value in ("a\rb", "a\r", "\ra", "a\r\nb\rc", "a\r\r\nb"):
            with self.subTest(value=value):
                self.refused(deck(title=value), "title")
                self.refused(deck(bullets(title=value)), "slide_title")
                self.refused(deck(bullets([bul(value)])), "text")
                self.refused(deck(table([[value]])), "cell")

    def test_crlf_counts_as_one_character(self):
        with lib_missing():
            self.assertEqual(render(deck(table([["\r\n" * 500]]))), MISSING)
        self.refused(deck(table([["\r\n" * 500 + "x"]])), "cell")
        self.refused(deck(table([["x" * 499 + "\r\n" * 2]])), "cell")

    def test_title_over_limit_before_strip_refused(self):
        with lib_missing():
            self.assertEqual(render(deck(title=" " * 999 + "x")), MISSING)
        self.refused(deck(title=" " * 1000 + "x"), "title")
        self.refused(deck(title="x" + " " * 10**6), "title")


class MissingLibraryTests(unittest.TestCase):
    """Negative 1: validation first, then require(); the library is imported only past both."""

    def test_valid_input_refused_studio_missing(self):
        for value in (SAMPLE, deck(), deck(bullets())):
            with lib_missing(), mock.patch.dict(sys.modules, {"pptx": None}):
                self.assertEqual(render(value), MISSING)

    def test_invalid_input_refused_before_the_probe(self):
        with lib_missing() as find_spec:
            self.assertEqual(render(deck(bullets([bul("x", 9)]))), bad("level"))
            find_spec.assert_not_called()
            render(SAMPLE)
            find_spec.assert_called()

    def test_module_imports_without_the_library(self):
        tree = ast.parse(pathlib.Path(studio_pptx.__file__).read_text(encoding="utf-8"))
        top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        names = {a.name for n in top for a in n.names} | {n.module for n in top if isinstance(n, ast.ImportFrom)}
        self.assertNotIn("pptx", {name.split(".")[0] for name in names})


class _Para:
    def __init__(self, text=""):
        self.text, self.level = text, 0


class _Frame:
    def __init__(self):
        self.paragraphs = [_Para()]
        self._txBody = types.SimpleNamespace(bodyPr=ElementTree.Element("bodyPr"))

    @property
    def text(self):
        return "\n".join(p.text for p in self.paragraphs)

    @text.setter
    def text(self, value):
        self.paragraphs = [_Para(value)]

    def add_paragraph(self):
        self.paragraphs.append(_Para())
        return self.paragraphs[-1]


class _Placeholder:
    def __init__(self):
        self.text_frame = _Frame()

    @property
    def text(self):
        return self.text_frame.text

    @text.setter
    def text(self, value):
        self.text_frame.text = value


class _Table:
    def __init__(self, rows, cols, geometry):
        self.first_row, self.geometry = True, geometry
        self.cells = [[types.SimpleNamespace(text=None) for _ in range(cols)] for _ in range(rows)]

    def cell(self, r, c):
        return self.cells[r][c]

    def dump(self):
        return {"first_row": self.first_row, "cells": [[c.text for c in r] for r in self.cells]}


class _Shapes:
    def __init__(self):
        self.title, self.tables, self.pictures = types.SimpleNamespace(text=None), [], []

    def add_picture(self, stream, left, top, width, height):
        self.pictures.append([stream.read().hex(), left, top, width, height])

    def add_table(self, rows, cols, left, top, width, height):
        self.tables.append(_Table(rows, cols, [left, top, width, height]))
        return types.SimpleNamespace(table=self.tables[-1])


class _Slide:
    def __init__(self, layout):
        self.layout, self.shapes, self.placeholders = layout, _Shapes(), {1: _Placeholder()}
        if layout == 3:
            self.placeholders[2] = _Placeholder()
        self.notes = None

    @property
    def notes_slide(self):  # made on first use, as the library does
        self.notes = self.notes or types.SimpleNamespace(notes_text_frame=_Frame())
        return self.notes

    def dump(self):
        extra = {}  # only what a slide has, so the dump of a slide without them is the old one
        if 2 in self.placeholders:
            extra["right"] = [[p.text, p.level] for p in self.placeholders[2].text_frame.paragraphs]
        if self.notes:
            extra["notes"] = self.notes.notes_text_frame.text
        if self.shapes.pictures:
            extra["pictures"] = self.shapes.pictures
        body = [[p.text, p.level] for p in self.placeholders[1].text_frame.paragraphs]
        tables = [t.dump() for t in self.shapes.tables]
        return {"layout": self.layout, "title": self.shapes.title.text, "body": body, "tables": tables, **extra}


class _Presentation:
    """Stand-in for python-pptx: records the calls and saves them as a zip."""

    slide_width, slide_height = 9144000, 6858000

    def __init__(self):
        self.core_properties = types.SimpleNamespace()
        self.slide_layouts = list(range(11))
        self.slides = types.SimpleNamespace(items=[], add_slide=self.add_slide)

    def add_slide(self, layout):
        self.slides.items.append(_Slide(layout))
        return self.slides.items[-1]

    def save(self, stream):
        body = [s.dump() for s in self.slides.items]
        props = {k: str(v) for k, v in vars(self.core_properties).items()}
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr("body.json", json.dumps(body))
            z.writestr("props.json", json.dumps(props, sort_keys=True))


def fake_library(presentation=_Presentation):
    fake = types.ModuleType("pptx")
    fake.Presentation = presentation
    return mock.patch.dict(sys.modules, {"pptx": fake})


def present():
    return mock.patch.object(studio_deps, "require", return_value=None)


def unpack(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return z.infolist(), json.loads(z.read("body.json")), json.loads(z.read("props.json"))


def slide(layout, title, body=(("", 0),), tables=()):
    return {"layout": layout, "title": title, "body": [list(b) for b in body], "tables": list(tables)}


class FakeLibraryRenderTests(unittest.TestCase):
    """Rendering, determinism and caps against a stand-in library (the studio extra is optional)."""

    def render(self, value):
        with present(), fake_library():
            return render(value)

    def test_rendering_maps_every_slide(self):
        _, body, props = unpack(self.render(SAMPLE))
        self.assertEqual(body, [
            slide(0, "Sunum", [("Alt başlık", 0)]),
            slide(1, "Gündem", [("Bir", 0), ("İki", 1), ("Üç", 2)]),
            slide(5, "Notlar", tables=[
                {"first_row": True, "cells": [["Ad", "Not"], ["Ali", ""], ["Ayşe", "90"]]}]),
            slide(5, "Tek", tables=[{"first_row": False, "cells": [["x"]]}]),
            slide(1, "Boş"),
        ])
        self.assertEqual(props, {
            "title": "Sunum", "author": "JARVIS", "last_modified_by": "JARVIS",
            "created": "2000-01-01 00:00:00+00:00", "modified": "2000-01-01 00:00:00+00:00"})

    def test_title_slide_without_subtitle_and_stripped_title(self):
        _, body, props = unpack(self.render(deck(title="  Başlık ")))
        self.assertEqual(body, [slide(0, "Başlık")])
        self.assertEqual(props["title"], "Başlık")

    def test_table_fits_the_slide_width(self):
        with present(), fake_library():
            prs = []
            with mock.patch.object(sys.modules["pptx"], "Presentation", lambda: prs.append(_Presentation()) or prs[0]):
                self.assertIsInstance(render(deck(table([["a", "b"], ["c", "d"]]))), bytes)
        frame = prs[0].slides.items[1].shapes.tables[0]
        self.assertEqual(frame.geometry, [457200, 1371600, 9144000 - 914400, 2 * 914400 * 2 // 5])

    def tables(self, rows, header):
        """Render one table slide and return [(slide title, table)] for the slides after the title slide."""
        prs = []
        with present(), fake_library():
            with mock.patch.object(sys.modules["pptx"], "Presentation", lambda: prs.append(_Presentation()) or prs[0]):
                self.assertIsInstance(render(deck(table(rows, title="Uzun", header=header))), bytes)
        slides = prs[0].slides.items[1:]
        for s in slides:
            self.assertEqual(len(s.shapes.tables), 1)
            _, top, _, height = s.shapes.tables[0].geometry
            self.assertLessEqual(top + height, _Presentation.slide_height)
        return [(s.shapes.title.text, s.shapes.tables[0]) for s in slides]

    def test_50_row_table_continues_on_next_slide(self):
        rows = [[str(n)] for n in range(50)]
        out = self.tables(rows, False)
        self.assertEqual([len(t.cells) for _, t in out], [13, 13, 13, 11])
        self.assertEqual([title for title, _ in out], ["Uzun"] * 4)
        self.assertEqual([r[0].text for _, t in out for r in t.cells], [str(n) for n in range(50)])

    def test_continued_table_repeats_the_header_row(self):
        out = self.tables([["Ad"]] + [[str(n)] for n in range(49)], True)
        self.assertEqual([len(t.cells) for _, t in out], [13, 13, 13, 13, 2])
        self.assertEqual([t.cells[0][0].text for _, t in out], ["Ad"] * 5)
        self.assertEqual([t.first_row for _, t in out], [True] * 5)
        self.assertEqual([r[0].text for _, t in out for r in t.cells[1:]], [str(n) for n in range(49)])

    def test_table_splits_only_past_the_slide_and_keeps_one_width(self):
        for header in (False, True):
            self.assertEqual(len(self.tables([["a"]] * 13, header)), 1)
            self.assertEqual(len(self.tables([["a"]] * 14, header)), 2)
        self.assertEqual(len(self.tables([["a"]], True)), 1)
        out = self.tables([["a"]] * 13 + [["b", "c", "d"]], False)
        self.assertEqual([len(t.cells[0]) for _, t in out], [3, 3])

    def test_multi_line_cells_stay_on_the_slide(self):
        # inches: one line 0.4, each further line 0.3; 5.5 free, so 7 rows of 3 lines are too many for one slide
        for name, cell in (
            ("breaks", "a\nb\nc"),
            ("blank lines", "\n\n"),
            ("other separators", "a\u2028b\u2029c"),
            ("wrapped", "x" * 150),  # 64 characters a line in one 9 inch column
            ("wide letters", "W" * 75),
            ("words", ("y" * 40 + " ") * 3),
            ("tabs", "\t" * 20),
        ):
            for header in (False, True):
                with self.subTest(name=name, header=header):
                    rows = [["h"]] * header + [[cell]] * 12
                    out = self.tables(rows, header)
                    self.assertEqual([len(t.cells) - header for _, t in out], [5, 5, 2])
                    self.assertEqual([r[0].text for _, t in out for r in t.cells[header:]], [cell] * 12)

    def test_tallest_cell_and_narrow_columns_set_the_row_height(self):
        self.assertEqual(len(self.tables([["a", "b\nb\nb"]] * 6, False)), 2)
        self.assertEqual(len(self.tables([["x" * 20]] * 13, False)), 1)
        # twelve columns hold 4 characters a line, so 20 characters take 5 lines
        self.assertEqual([len(t.cells) for _, t in self.tables([["x" * 20] * 12] * 6, False)], [3, 3])

    def line_count(self, cell, columns):
        """Lines counted for a row of equal cells, from its planned height."""
        height = studio_pptx._row_height([cell] * columns, (9144000 - 914400) // columns)
        return (height - 914400 * 2 // 5) // (914400 * 3 // 10) + 1

    def test_neg_long_words_past_the_slide_are_refused(self):
        words = ("memnuniyeti development ve management memnuniyeti management management memnuniyeti "
                 "management management management")
        for name, cell, columns in (
            ("words at 6 columns", words, 6),
            ("words at 12 columns", " ".join(["bcdef"] * 10), 12),
            ("hyphens at 6 columns", "-".join(["abcde"] * 19), 6),
            ("wide letters at 12 columns", "Wa" * 19, 12),
            ("widest signs at 12 columns", "\u2030" * 19, 12),
            ("question marks at 2 columns", "\n".join([("b" * 9 + "'" + "b" * 8 + "?") * 3] * 7), 2),
        ):
            with self.subTest(name=name):
                self.assertEqual(self.render(deck(table([[cell] * columns]))), bad("slide 1 row 1 too tall"))

    def test_long_words_page_by_their_real_lines(self):
        # 6 columns hold 9 characters a line: three words of 6 take 3 lines, so 5 rows fill a slide
        for cell in ("abcdef ghijkl abcdef", "abcdef-ghijkl-abcdef", "abcdef/ghijkl/abcdef"):
            for header in (False, True):
                with self.subTest(cell=cell, header=header):
                    out = self.tables([["h"] * 6] * header + [[cell] * 6] * 12, header)
                    self.assertEqual([len(t.cells) - header for _, t in out], [5, 5, 2])

    def test_lines_of_a_cell(self):
        for cell, columns, lines in (
            ("", 12, 1),
            ("abcd abcd abcd", 12, 3),  # the space after a full line takes no line
            ("a abcd", 12, 2),
            ("abcde", 12, 2),
            ("a abcde", 12, 3),  # a word wider than a line starts on a new one
            ("abcdef f", 12, 2),  # its rest shares a line with the next word
            ("WaWaW", 12, 3),  # a wide letter is not cut in two
            ("-".join(["abcde"] * 10), 6, 10),
            ("\u2013".join(["abcde"] * 10), 6, 10),
            ("ab-cd ab-cd", 6, 2),
            ("m\u00fc\u015fteri memnuniyeti", 6, 3),
            ("abcdefg:hijk", 6, 2),
            ("-oboe,\u011fnmha", 6, 3),  # more lines when the comma is no place to break
            ("abc/defghijk", 6, 2),
            ("a b-cdef", 12, 3),
            ("-ab/cdef", 12, 3),  # more lines when the slash is no place to break
            ("/ab:cdef", 12, 3),  # more lines when the slash is one and the colon is not
            ("\u2030\u2030a", 12, 3),  # a sign on neither width list counts as four
            ("\u2264\u2265a", 12, 2),
            ("\u20ac\u20baa", 12, 2),
            ("g\u0306u\u0308s\u0327i\u0307", 12, 1),  # a mark takes no width
            # more lines when a closing sign is a place to break and the apostrophe is not
            (("b" * 9 + "'" + "b" * 8 + "?") * 3, 2, 3),
            (("b" * 9 + "'" + "b" * 8 + "!") * 3, 2, 3),
            (("b" * 9 + "'" + "b" * 8 + ")") * 3, 2, 3),
            (" " * 40, 6, 5),
            ("\t" * 2, 6, 2),
            ("a\n\nb", 6, 3),
        ):
            with self.subTest(cell=ascii(cell), columns=columns):
                self.assertEqual(self.line_count(cell, columns), lines)

    def test_circumflex_letters_page_alike_in_both_forms(self):
        """Word writes "k\u00e2r\u0131" in one form, a text from a Mac may hold the other; both take the same lines."""
        for wide in "\u00c2\u00ce\u00db\u00c7\u00d6\u00dc\u011e\u0130\u015e":  # a capital stays two units wide
            for form in ("NFC", "NFD"):
                with self.subTest(wide=ascii(wide), form=form):
                    self.assertEqual(self.line_count(unicodedata.normalize(form, wide * 3), 12), 2)
        for narrow in "\u00e2\u00ee\u00fb\u00e7\u00f6\u00fc\u011f\u015f":
            for form in ("NFC", "NFD"):
                with self.subTest(narrow=ascii(narrow), form=form):
                    self.assertEqual(self.line_count(unicodedata.normalize(form, narrow * 4), 12), 1)
                    self.assertEqual(self.line_count(unicodedata.normalize(form, narrow * 5), 12), 2)
        for form in ("NFC", "NFD"):
            with self.subTest(form=form):
                cell = unicodedata.normalize(form, "k\u00e2r\u0131")
                self.assertEqual([len(t.cells) for _, t in self.tables([[cell] * 12] * 13, False)], [13])

    def test_neg_cell_text_that_cannot_be_measured_is_refused(self):
        def never(*_):
            raise AssertionError("a presentation was made")

        for name, text in (
            ("ideograph", "\u6f22"),
            ("corner bracket", "\u300c"),
            ("kana", "\u30ab"),
            ("hangul", "\uac00"),
            ("fullwidth Latin", "\uff21"),
            ("ideographic space", "\u3000"),
            ("Arabic word", "\u0633\u0644\u0627\u0645"),
            ("Arabic digit", "\u0663"),
            ("Hebrew", "\u05d0"),
            ("Devanagari", "\u0915"),
            ("Thai", "\u0e01"),
            ("emoji", "\U0001f600"),
            ("old emoji", "\u2600"),
            ("variation selector", "\ufe0f"),
            ("joiner", "\u200d"),
            ("zero width space", "\u200b"),
            ("direction mark", "\u202e"),
            ("soft hyphen", "\u00ad"),
            ("private use", "\ue000"),
            ("acute mark", "e\u0301"),
            ("Cyrillic mark", "\u0430\u0483"),
            ("Turkish mark behind another letter", "x\u0306"),
            ("Turkish mark twice", "g\u0306\u0306"),
            ("Turkish mark alone", "\u0327"),
        ):
            for cell in (text, "abc " + text, text + " abc", "a\n" + text):
                for rows in ([[cell]], [["a", "b"], ["c", cell]], [[cell, "b"], ["c", "d"]]):
                    with self.subTest(name=name, cell=ascii(cell), rows=ascii(rows)):
                        with present(), fake_library(never):
                            self.assertEqual(render(deck(bullets(), table(rows, header=True))), bad("cell_script"))

    def test_unassigned_greek_not_taken(self):
        def never(*_):
            raise AssertionError("a presentation was made")

        unassigned = (
            "\u038b\u038d\u03a2\u1f16\u1f17\u1f1e\u1f1f\u1f46\u1f47\u1f4e\u1f4f\u1f58\u1f5a\u1f5c\u1f5e\u1f7e\u1f7f"
            "\u1fb5\u1fc5\u1fd4\u1fd5\u1fdc\u1ff0\u1ff1\u1ff5\u1fff")
        for ch in unassigned:
            with self.subTest(cell=ascii(ch)), present(), fake_library(never):
                self.assertEqual(render(deck(table([["a", "\u0391" + ch]]))), bad("cell_script"))
        blocks = [*range(0x384, 0x3e2), *range(0x3f0, 0x400), *range(0x1f00, 0x1fff)]
        for ch in map(chr, blocks):  # every other sign of the blocks stays
            self.assertEqual(bool(studio_pptx._CELL.fullmatch(ch)), ch not in unassigned, ascii(ch))

    def test_thin_space_cell(self):
        for ch in "\u200b\u200c\u2060\u3000\ufeff":  # no width, or as wide as an ideograph
            with self.subTest(cell=ascii(ch)):
                self.assertEqual(self.render(deck(table([["10" + ch + "000"]]))), bad("cell_script"))
        for ch in "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f":
            with self.subTest(cell=ascii(ch)):
                cell = "10" + ch + "000" + ch + "\u20ba"
                self.assertEqual(self.tables([[cell]], False)[0][1].cells[0][0].text, cell)
                self.assertEqual(self.line_count(ch * 2, 12), 1)  # two units each, four on a line
                self.assertEqual(self.line_count(ch * 3, 12), 2)
                # more lines when the space is a place to break and the apostrophe is not
                self.assertEqual(self.line_count(("b" * 9 + "'" + "b" * 8 + ch) * 3, 2), 3)

    def test_thin_space_rule(self):
        """A space may stay with the piece before it instead of starting a line; the most lines count."""
        thin = "\u2009"
        for cell, columns, lines in (("/a" + thin * 2, 12, 3), ("!a" + thin * 2, 12, 3), ("-a" + thin * 2, 12, 3),
                                     ("-a/" + thin + "-!" + thin * 2, 12, 5), ("-a/!" + thin * 2, 8, 3)):
            with self.subTest(cell=ascii(cell), columns=columns):
                self.assertEqual(self.line_count(cell, columns), lines)

    def test_cell_text_that_can_be_measured_is_kept(self):
        for cell in (
            "\u00e7\u011f\u0131\u00f6\u015f\u00fc\u00c7\u011e\u0130\u00d6\u015e\u00dc \u00e2\u00ee\u00fb",
            "g\u0306 i\u0307 o\u0308 U\u0308 c\u0327 S\u0327 a\u0302",
            "\u018f\u0259 \u00e9\u0219 \u1e9e",
            "\u0391\u03b8\u03ae\u03bd\u03b1",
            "\u041c\u043e\u0441\u043a\u0432\u0430",
            "12.345,67 \u20ac \u20ba $ \u00a3",
            "\u2264 5 \u2265 \u2260 \u2248 \u2212 \u00d7 \u00f7 \u00b1 + = < >",
            "2020\u20132024 \u2014 \u201ca\u201d \u2018b\u2019 \u2026 \u2022 %5 \u2030",
            "m\u00b2 CO\u2082 25 \u00b0C\u00a0\u00a7",
            "a\tb\nc",
        ):
            with self.subTest(cell=ascii(cell)):
                self.assertEqual(self.tables([[cell]], False)[0][1].cells[0][0].text, cell)

    def test_foreign_text_outside_tables_is_kept(self):
        text = "\u6f22\u300c \u0633\u0644 \U0001f600"
        _, body, _ = unpack(self.render(deck(
            bullets([bul(text)], title=text), table([["a"]], title=text), title=text, subtitle=text)))
        self.assertEqual([s["title"] for s in body], [text] * 3)
        self.assertEqual([body[0]["body"], body[1]["body"]], [[[text, 0]]] * 2)

    def test_neg_row_higher_than_a_page_is_refused(self):
        tall, most = "x\n" * 200, "\n".join("x" * 18)  # 18 lines = 5.5 inches, the most that fits
        self.assertEqual(self.render(deck(bullets(), table([["a"], [tall]]))), bad("slide 2 row 2 too tall"))
        self.assertEqual(self.render(deck(table([[tall], ["a"]], header=True))), bad("slide 1 row 1 too tall"))
        self.assertEqual(self.render(deck(table([["x" * 500] * 12]))), bad("slide 1 row 1 too tall"))
        self.assertEqual(len(self.tables([[most]], False)), 1)
        self.assertEqual(self.render(deck(table([[most + "\nx"]]))), bad("slide 1 row 1 too tall"))
        # the repeated header takes its part of the page
        self.assertEqual(self.render(deck(table([["h"], ["a"], [most]], header=True))), bad("slide 1 row 3 too tall"))

    def test_neg_pages_over_the_limit_are_refused(self):
        def never(*_):
            raise AssertionError("a slide was made")

        long = table([["a"]] * 50)  # 4 pages
        _, body, _ = unpack(self.render(deck(*[long] * 25)))
        self.assertEqual(len(body), 1 + 100)
        with mock.patch.object(_Presentation, "add_slide", never):
            self.assertEqual(self.render(deck(*[long] * 25, bullets())), bad("pages"))
            self.assertEqual(self.render(deck(*[long] * 100)), bad("pages"))

    def test_crlf_text_is_accepted(self):
        _, body, _ = unpack(self.render(deck(
            bullets([bul("a\r\nb")], title="s\r\nt"), table([["c\r\nd\r\n"]], title="u\r\nv"),
            subtitle="e\r\nf")))
        self.assertEqual(body, [
            slide(0, "Sunum", [("e\nf", 0)]),
            slide(1, "s\nt", [("a\nb", 0)]),
            slide(5, "u\nv", tables=[{"first_row": False, "cells": [["c\nd\n"]]}]),
        ])

    def test_two_renders_byte_identical_across_clock(self):
        with mock.patch("time.time", return_value=1_000_000_000.0):
            first = self.render(SAMPLE)
        with mock.patch("time.time", return_value=1_900_000_000.0):
            second = self.render(SAMPLE)
        self.assertEqual(first, second)
        infos, _, _ = unpack(first)
        self.assertEqual([i.filename for i in infos], ["[Content_Types].xml", "body.json", "props.json"])
        self.assertEqual({i.date_time for i in infos}, {(1980, 1, 1, 0, 0, 0)})

    def test_output_over_cap_refused_too_large(self):
        with mock.patch.object(studio_pptx, "MAX_BYTES", 10):
            self.assertEqual(self.render(SAMPLE), Refused("too_large"))
        size = len(self.render(SAMPLE))
        with mock.patch.object(studio_pptx, "MAX_BYTES", size):
            self.assertIsInstance(self.render(SAMPLE), bytes)
        self.assertEqual(studio_pptx.MAX_BYTES, 2 * 1024 * 1024)

    def test_library_error_refused_render_failed(self):
        class Broken(_Presentation):
            def add_slide(self, layout):
                raise ValueError("lxml says no")

        with present(), fake_library(Broken):
            self.assertEqual(render(SAMPLE), Refused("render_failed"))
        with present(), mock.patch.dict(sys.modules, {"pptx": None}):
            self.assertEqual(render(SAMPLE), Refused("render_failed"))

    def test_unexpected_validation_error_refused_not_raised(self):
        with mock.patch.object(studio_pptx, "_validate", side_effect=RecursionError):
            self.assertEqual(render(SAMPLE), Refused("render_failed"))


class RichContractTests(unittest.TestCase):
    """PPTXRICH1: what notes, columns and pictures refuse, judged with the library reported missing."""

    def check(self, value, expected):
        with lib_missing():
            self.assertEqual(render(deck(value)), expected)

    def test_neg_picture_that_is_not_png_or_jpeg_is_refused(self):
        self.assertEqual(image_header.read_header(WEBP).kind, "webp")
        cut = png()[:20], jpeg()[:20], b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"
        for data in (WEBP, b"", b"GIF89a" + bytes(30), b"BM" + bytes(60), b"<svg/>", b"MZ" + bytes(60),
                     b"PK\x03\x04" + bytes(30), b"%PDF-1.7", b"II*\x00" + bytes(30), png(0, 1), *cut):
            with self.subTest(data=data[:8]):
                self.check(picture(data), bad("picture"))

    def test_neg_oversize_picture_is_refused(self):
        limit = studio_pptx.MAX_PICTURE
        self.assertEqual(limit, 1024 * 1024)
        self.check(picture(png().ljust(limit, b"\0")), MISSING)
        with mock.patch.object(image_header, "read_header", side_effect=AssertionError("looked inside")):
            self.check(picture(png().ljust(limit + 1, b"\0")), bad("picture_size"))

    def test_neg_picture_with_too_many_pixels_is_refused(self):
        self.assertEqual(studio_pptx.MAX_SIDE, 9000)
        for make in (jpeg, png):
            self.check(picture(make(9000, 1)), MISSING)
            self.check(picture(make(1, 9000)), MISSING)
            self.check(picture(make(9001, 1)), bad("picture_size"))
            self.check(picture(make(1, 9001)), bad("picture_size"))

    def test_neg_picture_path_or_link_is_refused(self):
        class BytesSub(bytes):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp, "a.png")
            path.write_bytes(png())
            with path.open("rb") as handle:
                for value in (str(path), path, os.fsencode(path), handle, "https://example.com/a.png",
                              b"https://example.com/a.png", "data:image/png;base64,AA==", io.BytesIO(png()),
                              bytearray(png()), memoryview(png()), BytesSub(png()), [png()], None, 1, True):
                    with self.subTest(value=type(value).__name__):
                        self.check(picture(value), bad("picture"))
        self.check({"type": "picture", "title": "s"}, bad("picture"))
        for key in ("path", "link", "url", "alt"):
            self.check(picture(png(), **{key: "x"}), bad("slide"))

    def test_neg_pictures_of_a_deck_are_counted_together(self):
        one = png().ljust(studio_pptx.MAX_PICTURE, b"\0")
        with lib_missing():
            self.assertEqual(render(deck(picture(one), picture(one))), MISSING)
            self.assertEqual(render(deck(picture(one), picture(one), picture(png()))), bad("too_much"))

    def test_neg_speaker_notes_are_text_up_to_the_cap(self):
        kinds = bullets(), table([["x"]]), columns(), picture(png())
        for one in kinds:
            with self.subTest(kind=one["type"]):
                self.check(dict(one, speaker_notes="x" * 3000), MISSING)
                self.check(dict(one, speaker_notes="x" * 3001), bad("speaker_notes"))
                self.check(dict(one, notes="x"), bad("slide"))
        for value in (None, 1, b"x", ["x"], StrSub("x"), "a\x00b", "a\rb", "\ud800"):
            self.check(dict(bullets(), speaker_notes=value), bad("speaker_notes"))
        with lib_missing():
            full = [dict(bullets(title="t"), speaker_notes="x" * 2999)] * 66
            rest = 200000 - 66 * 3000 - len("Sunum") - 1
            self.assertEqual(render(deck(*full, dict(bullets(title="t"), speaker_notes="x" * rest))), MISSING)
            self.assertEqual(render(deck(*full, dict(bullets(title="t"), speaker_notes="x" * (rest + 1)))),
                             bad("too_much"))

    def test_neg_each_column_follows_the_bullet_rules(self):
        self.check(columns([bul()] * 12, [bul()] * 12), MISSING)
        for side in ("left", "right"):
            with self.subTest(side=side):
                for value in ([bul()] * 13, (bul(),), "x", None, {}):
                    self.check(dict(columns(), **{side: value}), bad(side))
                self.check({k: v for k, v in columns().items() if k != side}, bad(side))
                self.check(dict(columns(), **{side: ["x"]}), bad("bullet"))
                self.check(dict(columns(), **{side: [bul("")]}), bad("text"))
                self.check(dict(columns(), **{side: [bul("x", 3)]}), bad("level"))
        self.check(columns(bullets=[]), bad("slide"))
        self.check(dict(bullets(), left=[]), bad("slide"))


class WholePictureTests(unittest.TestCase):
    """PK4STUDIO1: a png or jpeg that is cut off or damaged is refused before it goes into a deck."""

    def check(self, whole, **pictures):
        with lib_missing():
            for name, data in pictures.items():
                with self.subTest(name=name):
                    self.assertEqual(render(deck(picture(data))), MISSING if whole else bad("picture"))

    def test_damaged_picture_is_refused(self):
        for data in png(40, 30), jpeg(40, 30):
            for cut in range(1, len(data)):
                with lib_missing(), self.subTest(cut=cut):
                    self.assertEqual(render(deck(picture(data[:-cut]))), bad("picture"))
        data = bytearray(png(40, 30))
        data[45] ^= 1  # one bit inside the pixels
        self.check(False, bit=bytes(data))
        self.check(True, png=png(40, 30), jpeg=jpeg(40, 30), png_tail=png() + b"tail", jpeg_tail=jpeg() + b"tail")

    GREY, PALETTE = b"\x08\x00\x00\x00\x00", b"\x08\x03\x00\x00\x00"
    ROW, END = zlib.compress(b"\x00\x01\x02"), (b"IEND", b"")

    def test_png_chunks(self):
        row, end = self.ROW, self.END
        plte, text = (b"PLTE", b"\x00" * 9), (b"tEXt", b"a\x00b")
        self.check(True, split=png_of(self.GREY, (b"IDAT", row[:4]), (b"IDAT", row[4:]), text, end),
                   palette=png_of(self.PALETTE, plte, (b"IDAT", row), end))
        self.check(False, no_pixels=png_of(self.GREY, end),
                   apart=png_of(self.GREY, (b"IDAT", row[:4]), text, (b"IDAT", row[4:]), end),
                   no_palette=png_of(self.PALETTE, (b"IDAT", row), end),
                   late_palette=png_of(self.PALETTE, (b"IDAT", row), plte, end),
                   checksum=png_of(self.GREY, (b"IDAT", row), text, end).replace(b"a\x00b", b"a\x00c"))

    def test_png_pixel_kinds(self):
        def one(depth, colour, need, interlaced=0, **size):
            kind, plte = bytes((depth, colour, 0, 0, interlaced)), (b"PLTE", b"\x00" * 9)
            return [png_of(kind, plte, (b"IDAT", zlib.compress(bytes(n))), self.END, **size) for n in (need, need - 1)]

        kinds = {"bit": one(1, 0, 3, width=9), "rgb": one(8, 2, 7), "rgb16": one(16, 2, 13), "alpha": one(8, 6, 9),
                 "grey_alpha": one(8, 4, 5), "palette": one(2, 3, 2), "interlaced": one(8, 0, 79, 1, width=8, height=8),
                 "interlaced_dot": one(8, 0, 2, 1, width=1)}
        self.check(True, **{name: whole for name, (whole, _) in kinds.items()})
        self.check(False, **{name: short for name, (_, short) in kinds.items()})
        self.check(False, depth=one(4, 2, 99)[0], colour=one(8, 5, 99)[0])

    def test_png_pixel_stream(self):
        big = zlib.compress(bytes(3001 * 3000))  # the pixels come out in many steps
        self.check(True, big=png_of(self.GREY, (b"IDAT", big), self.END, width=3000, height=3000))
        self.check(False, broken=png_of(self.GREY, (b"IDAT", b"not zlib"), self.END),
                   cut=png_of(self.GREY, (b"IDAT", big[:-900]), self.END, width=3000, height=3000))

    def test_jpeg_segments(self):
        data = jpeg()
        sof, sos = data.index(b"\xff\xc0"), data.index(b"\xff\xda")
        scan = data[sos:-2]
        self.check(True, stuffed=data[:-2] + b"\xff\x00\xff\xd0\x01\xff\xd9", fill=data[:sos] + b"\xff" + data[sos:],
                   two_scans=data[:-2] + scan + b"\xff\xd9")
        self.check(False, no_scan=data[:sos] + b"\xff\xd9", empty_scan=data[:-3] + b"\xff\xd9",
                   scan_first=data[:sof] + scan + data[sof:sos] + b"\xff\xd9",
                   zero_size=data[:sos] + b"\xff\xe1\x00\x00" + data[sos:],
                   zero_scan=data[:sos + 2] + b"\x00\x00" + data[sos + 4:],
                   long_segment=data[:sos] + b"\xff\xe1\xff\x00" + data[sos:],
                   garbage=data[:sos] + b"x" + data[sos:])


def huffman(number, codes, symbols):
    """A jpeg table segment: how many codes there are of 1, 2, ... bits, and what they mean."""
    body = bytes((number, *codes)) + bytes(16 - len(codes)) + bytes(symbols)
    return b"\xff\xc4" + (len(body) + 2).to_bytes(2, "big") + body


def coded(scan=b"\x0f", *, tables=None, width=16, parts=((1, 0x11),), chosen=None, extra=b"", frame=None):
    """A grey (or colour) jpeg of 8 rows whose scan is really coded: bit 0 a flat block's level, bit 0 its end."""
    if tables is None:
        tables = huffman(0, (1,), (0,)) + huffman(16, (1, 1), (0, 0xF0))
    chosen = bytes((len(parts), *(byte for one, _ in parts for byte in (one, 0)))) if chosen is None else chosen
    if frame is None:
        frame = b"\x08\x00\x08" + width.to_bytes(2, "big") + bytes((len(parts), *(b for p in parts for b in (*p, 0))))
    return (b"\xff\xd8\xff\xc0" + (len(frame) + 2).to_bytes(2, "big") + frame + tables + extra
            + b"\xff\xda" + (len(chosen) + 5).to_bytes(2, "big") + chosen + b"\x00\x3f\x00" + scan + b"\xff\xd9")


class DamagedPixelTests(unittest.TestCase):
    """PK5STUDIO1: pixels that cannot be unpacked to their end are refused, not only a file that is cut off."""

    check, GREY, ROW, END = (vars(WholePictureTests)[name] for name in ("check", "GREY", "ROW", "END"))

    def test_png_with_wrong_checksum_is_refused(self):
        row = self.ROW
        self.check(False, checksum=png_of(self.GREY, (b"IDAT", row[:-1] + bytes((row[-1] ^ 1,))), self.END),
                   no_checksum=png_of(self.GREY, (b"IDAT", row[:-4]), self.END))
        self.check(True, right=png_of(self.GREY, (b"IDAT", row), self.END))

    def test_png_with_bad_filter_byte_is_refused(self):
        def one(at, value, size, kind=self.GREY, **shape):
            pixels = bytearray(size)
            pixels[at] = value
            return png_of(kind, (b"IDAT", zlib.compress(bytes(pixels))), self.END, **shape)

        laced = dict(kind=b"\x08\x00\x00\x00\x01", width=8, height=8)
        tall = dict(width=99, height=3000)  # its pixels come out in several steps
        self.check(False, first=one(0, 5, 3), last=one(3, 255, 6, height=2), laced=one(70, 5, 79, **laced),
                   tall=one(2999 * 100, 5, 300000, **tall))
        self.check(True, known=one(0, 4, 3), pixel=one(1, 5, 3), laced=one(71, 5, 79, **laced),
                   tall=one(2999 * 100 + 1, 5, 300000, **tall))

    def test_jpeg_with_damaged_scan_is_refused(self):
        self.check(True, plain=coded(), padded=coded(b"\x0f\xff\x00"), run=coded(b"\x54\x1f"))
        self.check(False, no_level=coded(b"\x8f"), no_run=coded(b"\x6f"), level_left_out=coded(b"\x93"),
                   past_the_block=coded(b"\x55\x1f"), left_over=coded(b"\x0f\x12"))

    def test_jpeg_scan_that_runs_out_is_refused(self):
        tables = huffman(0, (2,), (0, 0)) + huffman(16, (2,), (0, 0))  # every bit is a code, the padding too
        self.check(True, enough=coded(b"\x00", tables=tables, width=32))
        self.check(False, short=coded(b"\x00", tables=tables, width=40))

    def test_jpeg_restart_pieces(self):
        every = b"\xff\xdd\x00\x04\x00\x01"
        self.check(True, both=coded(b"\x3f\xff\xd0\x3f", extra=every))
        self.check(False, missing=coded(b"\x3f", extra=every), damaged=coded(b"\x3f\xff\xd0\xbf", extra=every))

    def test_jpeg_colour_scan(self):
        parts = (1, 0x21), (2, 0x11), (3, 0x11)
        alone = b"\xff\xda\x00\x08\x01%c\x00\x00\x3f\x00"
        one = [coded(scan, parts=parts, chosen=b"\x01\x01\x00")[:-2] for scan in (b"\x0f", b"\x3f")]
        rest = alone % 2 + b"\x3f" + alone % 3
        self.check(True, together=coded(b"\x00", parts=parts), apart=one[0] + rest + b"\x3f\xff\xd9")
        self.check(False, together=coded(b"\x01", parts=parts), short=one[1] + rest + b"\x3f\xff\xd9",
                   last=one[0] + rest + b"\xbf\xff\xd9")

    def test_jpeg_with_damaged_tables_is_refused(self):
        good = huffman(16, (1, 1), (0, 0xF0))
        self.check(False, crowded=coded(tables=huffman(0, (3,), (0, 0, 0)) + good),
                   few=coded(tables=huffman(0, (1,), ()) + good), cut=coded(tables=b"\xff\xc4\x00\x04\x00\x01" + good),
                   few_in_a_table_not_used=coded(extra=huffman(1, (1,), ())))
        self.check(True, not_in_the_file=coded(b"\x8f", tables=good))

    def test_jpeg_with_damaged_scan_header_is_refused(self):
        self.check(False, none=coded(chosen=b"\x00"), stranger=coded(chosen=b"\x01\x02\x00"),
                   fewer=coded(chosen=b"\x02\x01\x00"), odd=coded(chosen=b"\x01\x01\x00\x00"),
                   none_and_no_data=coded(b"\x00", chosen=b"\x00"),
                   empty=coded(b"").replace(b"\x00\x08\x01\x01\x00\x00\x3f\x00", b"\x00\x02\x0f"))

    def test_jpeg_component_is_decoded_once(self):
        """However often a file repeats a scan, the work stays that of one picture."""
        whole = coded()
        with mock.patch.object(studio_pptx, "_scan_whole", wraps=studio_pptx._scan_whole) as decoded:
            self.check(True, repeated=whole[:-2] + whole[whole.index(b"\xff\xda"):-2] * 50 + b"\xff\xd9")
        self.assertEqual(decoded.call_count, 1)

    def test_jpeg_with_damaged_frame_is_refused(self):
        head = b"\x08\x00\x08\x00\x10"
        self.check(False, sampling_0=coded(parts=((1, 0x01),)), sampling_5=coded(parts=((1, 0x15),)),
                   longer=coded(frame=head + b"\x01\x01\x11\x00\x00"), fewer=coded(frame=head + b"\x02\x01\x11\x00"))
        for body in (b"", head, head + b"\x02\x01\x11\x00", head + b"\x01\x01\x11\x00\x00",
                     b"\x08\x00\x00\x00\x10\x01\x01\x11\x00", b"\x08\x00\x08\x00\x00\x01\x01\x11\x00"):
            with self.subTest(body=body.hex()):  # the header reader refuses these before
                self.assertIsNone(studio_pptx._frame(body))


class ColumnHeightTests(unittest.TestCase):
    """PK4STUDIO1: a full column gets smaller text; one that would still leave the slide is refused."""

    def scales(self, *slides):
        """fontScale of the left and right column of every slide, None where the template's size stays."""
        made = []

        class Recorded(_Presentation):
            def add_slide(self, layout):
                made.append(super().add_slide(layout))
                return made[-1]

        with present(), fake_library(Recorded):
            self.assertIsInstance(render(deck(*slides)), bytes)
        frames = [[one.placeholders[side].text_frame._txBody.bodyPr for side in (1, 2)] for one in made[1:]]
        return [[None if not len(body) else int(body[0].get("fontScale")) for body in pair] for pair in frames]

    def test_column_bullet_stays_on_the_slide(self):
        lines = [[bul("\n".join("x" * count))] for count in (5, 12, 20)]
        self.assertEqual(self.scales(columns(lines[0], lines[1]), columns([bul()] * 12, lines[2])),
                         [[None, 80000], [70000, 50000]])
        self.assertEqual(self.scales(columns([bul("kelime " * 40)], [bul("\u4e2d" * 200, 2)])), [[70000, 80000]])

    def test_column_that_leaves_the_slide_is_refused(self):
        tall = [bul("\n".join("x" * 60))]
        for slides in ((columns(tall),), (bullets(), columns([], tall))):
            with present(), fake_library():
                self.assertEqual(render(deck(*slides)), bad(f"slide {len(slides)} column too tall"))

    def test_capital_bullets_that_fit_are_accepted(self):
        """PK5STUDIO1: a capital counts as wide as it can be, not as wide as a W."""
        self.assertEqual(self.scales(columns([bul("KAPSAM VE TAKV\u0130M KAPSAM VE TAKV\u0130M")] * 12)), [[40000, None]])
        for char in "MW":
            with present(), fake_library():
                self.assertEqual(render(deck(columns([bul(char * 33)] * 12))), bad("slide 1 column too tall"))

    def test_columns_count_as_one_page_each(self):
        with present(), fake_library():
            self.assertIsInstance(render(deck(*[columns()] * 99, table([["x"]]))), bytes)
            tall = table([["x"]] * 50)
            self.assertEqual(render(deck(*[columns()] * 99, tall)), bad("pages"))
            self.assertIsInstance(render(deck(*[columns()] * 90, tall)), bytes)


class RichRenderTests(unittest.TestCase):
    """PPTXRICH1 slides against the stand-in library."""

    def body(self, *slides):
        with present(), fake_library():
            out = render(deck(*slides))
        self.assertIsInstance(out, bytes)
        return unpack(out)[1][1:]

    def test_old_decks_unchanged(self):
        with present(), fake_library():
            body = unpack(render(SAMPLE))[1]
        self.assertEqual([sorted(one) for one in body], [["body", "layout", "tables", "title"]] * 5)

    def test_notes_and_both_columns_are_present(self):
        left, right = [bul("Sol"), bul("Alt", 1)], [bul("Sağ", 2)]
        self.assertEqual(self.body(columns(left, right, "İki", speaker_notes="Bunu\nsöyle"), columns()), [
            dict(slide(3, "İki", [("Sol", 0), ("Alt", 1)]), right=[["Sağ", 2]], notes="Bunu\nsöyle"),
            dict(slide(3, "s"), right=[["", 0]])])

    def test_empty_notes_make_no_notes_slide(self):
        self.assertEqual(self.body(dict(bullets(), speaker_notes="")), [slide(1, "s")])

    def test_notes_of_a_split_table_are_on_its_first_page_only(self):
        pages = self.body(table([["x"]] * 30, speaker_notes="bir kez"))
        self.assertGreater(len(pages), 1)
        self.assertEqual([page.get("notes") for page in pages], ["bir kez"] + [None] * (len(pages) - 1))

    def test_picture_is_centred_with_its_proportions_and_never_enlarged(self):
        for size, place in (((100, 50), [4095750, 3648075, 952500, 476250]),
                            ((4000, 1000), [457200, 2857500, 8229600, 2057400]),
                            ((1000, 4000), [3943350, 1371600, 1257300, 5029200])):
            for make in (png, jpeg):
                with self.subTest(size=size, make=make.__name__):
                    data = make(*size)
                    self.assertEqual(self.body(picture(data, "Foto", speaker_notes="n")),
                                     [dict(slide(5, "Foto"), notes="n", pictures=[[data.hex(), *place]])])

    def test_thinnest_pictures_keep_a_size(self):
        for size in ((1, 9000), (9000, 1)):
            [one] = self.body(picture(jpeg(*size)))
            self.assertGreater(min(one["pictures"][0][3:]), 0)


def no_file_writes():
    """open() in a write mode, tempfile and os.replace/os.rename all fail while active."""
    real_open = builtins.open

    def guarded(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            raise AssertionError("file write attempted: %r" % (file,))
        return real_open(file, mode, *args, **kwargs)

    boom = mock.Mock(side_effect=AssertionError("file write attempted"))
    patches = [mock.patch.object(builtins, "open", guarded), mock.patch.object(io, "open", guarded)]
    patches += [mock.patch.object(os, name, boom) for name in ("replace", "rename")]
    patches += [mock.patch.object(tempfile, name, boom) for name in (
        "mkstemp", "mkdtemp", "NamedTemporaryFile", "TemporaryFile", "SpooledTemporaryFile")]
    return patches


class NoFileWriteTests(unittest.TestCase):
    """Negative 5: render creates no file; it would get render_failed if it tried."""

    def run_guarded(self, *outer):
        patches = list(outer) + no_file_writes()
        for p in patches:
            p.start()
        try:
            return render(SAMPLE)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_fake_library_render_writes_nothing(self):
        self.assertIsInstance(self.run_guarded(present(), fake_library()), bytes)

    def test_installed_or_missing_library_render_writes_nothing(self):
        out = self.run_guarded()
        self.assertTrue(out == MISSING or isinstance(out, bytes), out)

    def test_temp_dir_stays_empty(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"TMP": tmp, "TEMP": tmp}):
            with mock.patch.object(tempfile, "tempdir", tmp), present(), fake_library():
                self.assertIsInstance(render(SAMPLE), bytes)
            self.assertEqual(os.listdir(tmp), [])


class RealLibraryTests(unittest.TestCase):
    """Negative 4: with the studio extra installed this is a real python-pptx round trip;
    without it (CI, a machine without the extra) the same call must give the studio refusal.
    In-body branch instead of skipUnless: the runner allows only listed skips."""

    def test_round_trip_or_studio_refusal(self):
        out = render(SAMPLE)
        if studio_deps.require("pptx") is not None:
            self.assertEqual(out, MISSING)
            return
        import pptx

        self.assertIsInstance(out, bytes)
        self.assertEqual(render(SAMPLE), out)
        prs = pptx.Presentation(io.BytesIO(out))
        props = prs.core_properties
        self.assertEqual((props.title, props.author), ("Sunum", "JARVIS"))
        stamp = datetime.datetime(2000, 1, 1)
        self.assertEqual(props.created.replace(tzinfo=None), stamp)
        self.assertEqual(props.modified.replace(tzinfo=None), stamp)
        slides = list(prs.slides)
        self.assertEqual([s.shapes.title.text for s in slides], ["Sunum", "Gündem", "Notlar", "Tek", "Boş"])
        self.assertEqual(slides[0].placeholders[1].text_frame.text, "Alt başlık")
        paras = [(p.text, p.level) for p in slides[1].placeholders[1].text_frame.paragraphs]
        self.assertEqual(paras, [("Bir", 0), ("İki", 1), ("Üç", 2)])
        first, second = (next(sh for sh in s.shapes if sh.has_table).table for s in slides[2:4])
        self.assertEqual([[first.cell(r, c).text for c in range(2)] for r in range(3)],
                         [["Ad", "Not"], ["Ali", ""], ["Ayşe", "90"]])
        self.assertEqual((first.first_row, second.first_row, second.cell(0, 0).text), (True, False, "x"))
        self.assertFalse(any(s.has_notes_slide for s in slides))
        with zipfile.ZipFile(io.BytesIO(out)) as z:
            for name in z.namelist():
                self.assertNotRegex(name.lower(), "vbaproject|oleobject|embeddings|/media/|notesslide")
                if name.endswith(".rels"):
                    self.assertNotIn(b'TargetMode="External"', z.read(name))


class RealRichTests(unittest.TestCase):
    """PPTXRICH1 round trip with python-pptx, or the studio refusal without it."""

    def test_notes_columns_and_pictures_round_trip_or_studio_refusal(self):
        value = deck(columns([bul("Sol")], [bul("Sağ", 1)], speaker_notes="Bunu\nsöyle"),
                     picture(png(100, 50)), picture(jpeg(40, 80), speaker_notes="foto"), bullets())
        out = render(value)
        if studio_deps.require("pptx") is not None:
            self.assertEqual(out, MISSING)
            return
        import pptx

        self.assertIsInstance(out, bytes)
        self.assertEqual(render(value), out)
        slides = list(pptx.Presentation(io.BytesIO(out)).slides)[1:]
        self.assertEqual([slides[0].placeholders[n].text_frame.text for n in (1, 2)], ["Sol", "Sağ"])
        self.assertLess(slides[0].placeholders[1].left, slides[0].placeholders[2].left)
        self.assertEqual([one.notes_slide.notes_text_frame.text if one.has_notes_slide else None for one in slides],
                         ["Bunu\nsöyle", None, "foto", None])
        shapes = [next(shape for shape in one.shapes if hasattr(shape, "image")) for one in slides[1:3]]
        self.assertEqual([shape.image.blob for shape in shapes], [png(100, 50), jpeg(40, 80)])
        self.assertEqual([(shape.width, shape.height) for shape in shapes], [(952500, 476250), (381000, 762000)])
        with zipfile.ZipFile(io.BytesIO(out)) as z:
            for name in z.namelist():
                self.assertNotRegex(name.lower(), "vbaproject|oleobject|embeddings")
                if name.endswith(".rels"):
                    self.assertNotIn(b'TargetMode="External"', z.read(name))


class SourceTests(unittest.TestCase):
    """Negative 6: no subprocess/socket/urllib/requests/http import and no open( call;
    acceptance 6: nothing in the running app imports the producer yet."""

    def test_module_source_has_no_io_escape_hatch(self):
        source = pathlib.Path(studio_pptx.__file__).read_text(encoding="utf-8")
        self.assertNotIn("open(", source)
        banned = {"subprocess", "socket", "urllib", "requests", "http"}
        for node in ast.walk(ast.parse(source)):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                self.assertNotIn(name.split(".")[0], banned)

    def test_only_the_output_folder_module_names_the_producer(self):  # PPTXWIRE1
        package = pathlib.Path(studio_pptx.__file__).parent
        users = [p.name for p in package.rglob("*.py")
                 if p.name != "studio_pptx.py" and "studio_pptx" in p.read_text(encoding="utf-8")]
        self.assertEqual(users, ["brain_out.py"])


if __name__ == "__main__":
    unittest.main()
