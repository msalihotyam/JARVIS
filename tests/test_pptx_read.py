"""PPTXREAD1: the slides, titles, bullets and tables of a loaded presentation as numbered text."""

import ast
import copy
import importlib.util
import io
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import pptx_read
from jarvis.pptx_read import Listed, Refused, list_slides

A = "http://schemas.openxmlformats.org/drawingml/2006/main"
P = "http://schemas.openxmlformats.org/presentationml/2006/main"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
STRICT = "http://purl.oclc.org/ooxml/presentationml/main"
SECTIONS = "http://schemas.microsoft.com/office/powerpoint/2010/main"
CHART = "http://schemas.openxmlformats.org/drawingml/2006/chart"
SPACES = f'xmlns:a="{A}" xmlns:p="{P}" xmlns:mc="{MC}"'
LEFT = "skipped: text in an unexpected place"
ASIDE = "skipped: date, footer or slide number"
STYLE = "{5C22544A-7EE6-4342-B048-85BDC9FD1C3A}"  # the table style of every new table
LOOK = f'<a:tblPr firstRow="1" bandRow="1"><a:tableStyleId>{STYLE}</a:tableStyleId></a:tblPr>'
# What the library joins into a .text of its own, which the XML node does not have.
JOINED = {f"{{{A}}}tc": ("txBody",), f"{{{A}}}txBody": ("p",), f"{{{A}}}p": ("r", "fld", "br")}
JOINED |= {f"{{{A}}}r": ("t",), f"{{{A}}}fld": ("t",)}


class Element(ET.Element):
    """Like the elements of the library: a paragraph, run, field, line break and cell has a .text of its own."""

    @property
    def text(self):
        if self.tag == f"{{{A}}}br":
            return "\v"
        if self.tag not in JOINED:
            return stands(self, "text")
        parts = [child for child in self if str(child.tag).rpartition("}")[2] in JOINED[self.tag]]
        return "".join(child.text or "" for child in parts)

    @text.setter
    def text(self, value):
        ET.Element.text.__set__(self, value)

    def __deepcopy__(self, memo):  # the one of the base class gives elements without this .text
        new = Element(self.tag, dict(self.attrib))
        new.text, new.tail = stands(self, "text"), self.tail
        new.extend(copy.deepcopy(child, memo) for child in self)
        return new


class Few(Element):
    """Gives only its first child when asked itself, and all of them when asked for iterchildren()."""

    def __iter__(self):
        return iter(self[:1])

    def iterchildren(self):
        return (self[at] for at in range(len(self)))


def stands(node, place):
    """The text or tail as it stands in the XML."""
    return getattr(ET.Element, place).__get__(node)


def parse(xml):
    return ET.fromstring(xml, ET.XMLParser(target=ET.TreeBuilder(element_factory=Element)))


def key(node):
    """All that the XML says, to compare two pages."""
    texts = stands(node, "text"), stands(node, "tail")
    return (str(node.tag), str(node.attrib), *texts, tuple(key(child) for child in node))


def para(text, properties=""):
    return f"<a:p>{properties}<a:r><a:rPr/><a:t>{text}</a:t></a:r><a:endParaRPr/></a:p>"


def named(kind, name="x", extra="", place=""):
    return f'<p:nv{kind}Pr><p:cNvPr id="2" name="{name}" {extra}/><p:cNv{kind}Pr/><p:nvPr>{place}</p:nvPr></p:nv{kind}Pr>'


def shape(*paragraphs, place=None, extra="", fill=""):
    mark = "" if place is None else f'<p:ph type="{place}"/>'
    head = named("Sp", "Shape", extra, mark)
    return f"<p:sp>{head}<p:spPr>{fill}</p:spPr><p:txBody><a:bodyPr/>{''.join(paragraphs)}</p:txBody></p:sp>"


def title(text):
    return shape(para(text), place="title")


def picture(name="Picture 3"):
    return f"<p:pic>{named('Pic', name)}<p:blipFill/><p:spPr/></p:pic>"


def frame(uri, inner="", name="Frame"):
    head = named("GraphicFrame", name)
    return (
        f'<p:graphicFrame>{head}<p:xfrm/><a:graphic><a:graphicData uri="{uri}">{inner}</a:graphicData></a:graphic>'
        "</p:graphicFrame>"
    )


def cell(*paragraphs, extra=""):
    return f"<a:tc {extra}><a:txBody><a:bodyPr/>{''.join(paragraphs)}</a:txBody><a:tcPr/></a:tc>"


def table(*rows):
    body = "".join(f'<a:tr h="1">{"".join(row)}</a:tr>' for row in rows)
    uri = "http://schemas.openxmlformats.org/drawingml/2006/table"
    return frame(uri, f"<a:tbl>{LOOK}<a:tblGrid/>{body}</a:tbl>")


def appear(*names):
    """The timing of a slide where shape 2 appears on a click, with the names of the changed properties."""
    names = "".join(f"<p:attrName>{name}</p:attrName>" for name in names)
    target = '<p:tgtEl><p:spTgt spid="2"/></p:tgtEl>'
    change = f'<p:cBhvr><p:cTn id="6" dur="1"/>{target}<p:attrNameLst>{names}</p:attrNameLst></p:cBhvr>'
    change = f'<p:set>{change}<p:to><p:strVal val="visible"/></p:to></p:set>'
    root = f'<p:cTn id="1" nodeType="tmRoot"><p:childTnLst>{change}</p:childTnLst></p:cTn>'
    return f"<p:timing><p:tnLst><p:par>{root}</p:par></p:tnLst></p:timing>"


def group(*shapes, extra=""):
    return f"<p:grpSp>{named('GrpSp', 'Group', extra)}<p:grpSpPr/>{''.join(shapes)}</p:grpSp>"


def page(tag, shapes, extra="", after=""):
    tree = f"<p:spTree>{named('GrpSp', '')}<p:grpSpPr/>{''.join(shapes)}</p:spTree>"
    return parse(f"<p:{tag} {SPACES} {extra}><p:cSld>{tree}</p:cSld>{after}</p:{tag}>")


ORDINARY = ["slide 1: Değerleme Özeti", "1.1 text: Birinci madde", "1.2 text: İkinci madde"]
ORDINARY += ["slide 2: Tablo", "2.1 table, 1 rows", "2.1 row 1: Yıl | Değer"]


def ordinary():
    texts = shape(para("Birinci madde"), para("İkinci madde"))
    cells = table([cell(para("Yıl")), cell(para("Değer"))])
    title = shape(para("Değerleme Özeti"), place="title"), shape(para("Tablo"), place="title")
    return Slide(title[0], texts), Slide(title[1], cells)


class Slide:
    """Like the library: asking for a notes page that is not there would make one."""

    def __init__(self, *shapes, notes=None, extra="", after=""):
        self.element = page("sld", shapes, extra, after)
        self.has_notes_slide = notes is not None
        self._notes = notes

    @property
    def notes_slide(self):
        if self._notes is None:
            raise AssertionError("a notes page would be made")
        return SimpleNamespace(element=page("notes", self._notes))


def presentation(inner):
    """The element of the presentation part."""
    return parse(f"<p:presentation {SPACES}>{inner}</p:presentation>")


def ids(number):
    return "<p:sldIdLst>" + '<p:sldId id="256"/>' * number + "</p:sldIdLst>"


def deck(*slides):
    return SimpleNamespace(element=presentation(ids(len(slides))), slides=slides)


class Base(unittest.TestCase):
    maxDiff = 2000

    def lines(self, *slides):
        got = list_slides(deck(*slides))
        self.assertIsInstance(got, Listed, str(got)[:80])
        self.assertEqual(got.slides, len(slides))
        return got.text.split("\n")

    def refused(self, presentation, reason):
        self.assertEqual(list_slides(presentation), Refused(reason))


class RefusedTests(Base):
    def test_too_many_slides_refused(self):
        slide = Slide(title("T"))
        self.refused(deck(*[slide] * (pptx_read.MAX_SLIDES + 1)), "too_many_slides")
        self.assertEqual(list_slides(deck(*[slide] * pptx_read.MAX_SLIDES)).slides, pptx_read.MAX_SLIDES)

    def test_endless_slides_refused(self):
        slide, asked = Slide(), []
        slides = iter(lambda: asked.append(1) or slide, None)
        self.refused(SimpleNamespace(element=presentation(ids(3)), slides=slides), "too_many_slides")
        self.assertEqual(len(asked), pptx_read.MAX_SLIDES + 1)

    def test_too_much_text_refused(self):
        self.refused(deck(Slide(shape(para("x" * pptx_read.MAX_TOTAL_CHARS)))), "too_many_chars")

    def test_text_cap_counts_every_line_exactly(self):
        slides = deck(Slide(title("One"), table([cell(para("a"))])), Slide(notes=[shape(para("b"))]))
        size = len(list_slides(slides).text) + 1
        with mock.patch.object(pptx_read, "MAX_TOTAL_CHARS", size):
            self.assertIsInstance(list_slides(slides), Listed)
        with mock.patch.object(pptx_read, "MAX_TOTAL_CHARS", size - 1):
            self.refused(slides, "too_many_chars")

    def test_text_cap_stops_the_reading_of_a_page(self):
        """Refused after the few pieces the cap has room for, not after the whole page was collected."""
        run, many = "<a:r><a:t>0123456789</a:t></a:r>", 60
        pages = {
            "runs": shape(f"<a:p>{run * many}</a:p>"),
            "fields": shape(f"<a:p>{run.replace('a:r>', 'a:fld>') * many}</a:p>"),
            "paragraphs": shape(f"<a:p>{run}</a:p>" * many),
            "shapes": shape(f"<a:p>{run}</a:p>") * many,
            "title": shape(f"<a:p>{run}</a:p>" * many, place="title"),
            "cells": table(*[[cell(f"<a:p>{run}</a:p>")]] * many),
            "tails": shape(para("x")),
        }
        for name, shapes in pages.items():
            for notes in (False, True):
                with self.subTest(name=name, notes=notes):
                    root = page("notes" if notes else "sld", [shapes])
                    if name == "tails":
                        for _ in range(many):
                            node = ET.Comment("c")
                            node.tail = "0123456789"
                            root.find(f".//{{{A}}}t").append(node)
                    first = page("sld", []) if notes else root
                    slide = SimpleNamespace(element=first, has_notes_slide=notes)
                    slide.notes_slide = SimpleNamespace(element=root)
                    read = mock.Mock(side_effect=pptx_read._raw)
                    with mock.patch.object(pptx_read, "MAX_TOTAL_CHARS", 100), mock.patch.object(pptx_read, "_raw", read):
                        self.refused(deck(slide), "too_many_chars")
                    self.assertLess(read.call_count, 40)

    def test_text_cap_does_not_count_white_space_that_is_not_listed(self):
        run = "<a:r><a:t>  a  \n\n   b  </a:t></a:r>"  # "a b " in the line
        slides = deck(Slide(shape(f"<a:p>{run * 100}</a:p>", para(" " * 500)), table([cell(para("\n" * 500))])))
        size = len(list_slides(slides).text) + 1
        self.assertLess(size, 500)
        with mock.patch.object(pptx_read, "MAX_TOTAL_CHARS", size):
            self.assertIsInstance(list_slides(slides), Listed)
        with mock.patch.object(pptx_read, "MAX_TOTAL_CHARS", size - 1):
            self.refused(slides, "too_many_chars")

    def test_too_many_elements_refused_over_all_pages(self):
        slides = [Slide(title("T"), notes=[shape(para("n"))]), Slide(title("T"))]
        count = sum(len(list(slide.element.iter())) for slide in slides)
        count += len(list(slides[0].notes_slide.element.iter()))
        with mock.patch.object(pptx_read, "MAX_ELEMENTS", count):
            self.assertIsInstance(list_slides(deck(*slides)), Listed)
        with mock.patch.object(pptx_read, "MAX_ELEMENTS", count - 1):
            self.refused(deck(*slides), "presentation_too_large")

    def test_deep_groups_refused(self):
        nested = shape(para("deep"))
        for _ in range(pptx_read.MAX_GROUP_DEPTH):
            nested = group(nested)
        self.assertEqual(self.lines(Slide(nested))[1:], ["1.1 text: deep"])
        self.refused(deck(Slide(group(nested))), "presentation_too_large")

    def test_no_presentation_refused(self):
        for value in (None, 1, True, "deck.pptx", b"PK", [], {}, object(), deck(None)):
            self.refused(value, "bad_input:presentation")
        self.refused(SimpleNamespace(slides=()), "bad_input:presentation")
        self.refused(SimpleNamespace(element=presentation(""), slides=None), "bad_input:presentation")

    def test_text_instead_of_slides_refused(self):
        for value in ("", b"", bytearray(), "slides", b"slides"):
            whole = SimpleNamespace(element=presentation(ids(len(value))), slides=value)
            self.refused(whole, "bad_input:presentation")

    def test_slide_ids_the_library_does_not_look_at_refused(self):
        """Always with the slides the library gives for it: those of the first p:sldIdLst right inside."""
        one, two, none = ids(1), ids(2), ids(0)
        nested = '<p:sldIdLst><p:sldId id="1"><p:sldId id="2"/></p:sldId></p:sldIdLst>'
        choice = "<mc:AlternateContent><mc:Choice>{}</mc:Choice></mc:AlternateContent>".format
        cases = {
            "empty list first": (none + two, 0),
            "empty list last": (two + none, 2),
            "two filled lists": (one + two, 1),
            "same list twice": (one + one, 1),
            "three lists": (none + none + one, 0),
            "two empty lists": (none + none, 0),
            "far apart": (f"{none}<p:sldSz/><!--c--><p:notesSz/>{one}", 0),
            "in an alternative": (choice(one), 0),
            "beside an alternative": (one + choice(one), 1),
            "in an extension": (f"{one}<p:extLst><p:ext>{one}</p:ext></p:extLst>", 1),
            "in another list": (f"<p:custShowLst>{one}</p:custShowLst>", 0),
            "list in the list": (f"<p:sldIdLst>{one}</p:sldIdLst>", 0),
            "id without a list": ('<p:sldId id="1"/>' + one, 1),
            "id in an id": (nested, 1),
            "id in an alternative": (f"<p:sldIdLst>{choice('<p:sldId/>')}</p:sldIdLst>", 0),
            "unknown thing in the list": ("<p:sldIdLst><p:sldId/><p:other/></p:sldIdLst>", 1),
        }
        for name, (inner, given) in cases.items():
            with self.subTest(name=name):
                whole = SimpleNamespace(element=presentation(inner), slides=[Slide(title("T"))] * given)
                self.refused(whole, "bad_input:presentation")

    def test_slide_ids_of_another_namespace_refused(self):
        """The library does not see them. given is what it finds beside them."""
        one = ids(1)
        for space in (STRICT, SECTIONS, "urn:x", ""):
            whole, one_id = (f'<{tag} xmlns="{space}"/>' for tag in ("sldIdLst", "sldId"))
            filled = f'<sldIdLst xmlns="{space}"><sldId id="1"/><sldId id="2"/></sldIdLst>'
            choice = f"<mc:AlternateContent><mc:Choice>{filled}</mc:Choice></mc:AlternateContent>"
            extension = "<{0}extLst{1}><p:ext>{2}</p:ext></{0}extLst>".format
            cases = {
                "the only list": (filled, 0),
                "the only list and empty": (whole, 0),
                "before the list": (filled + one, 1),
                "behind the list": (one + filled, 1),
                "empty behind the list": (one + whole, 1),
                "beside an empty list": (ids(0) + filled, 0),
                "in an alternative": (one + choice, 1),
                "among the custom shows": (f"{one}<p:custShowLst>{filled}</p:custShowLst>", 1),
                "around the list": (f'<x:sldIdLst xmlns:x="urn:y">{one}</x:sldIdLst>', 0),
                "list in the list": (f"<p:sldIdLst>{filled}</p:sldIdLst>", 0),
                "list in a slide id": (f"<p:sldIdLst><p:sldId>{filled}</p:sldId></p:sldIdLst>", 1),
                "id in the list": (f"<p:sldIdLst><p:sldId/>{one_id}</p:sldIdLst>", 1),
                "id in the list and counted as a slide": (f"<p:sldIdLst><p:sldId/>{one_id}</p:sldIdLst>", 2),
                "id in a slide id": (f"<p:sldIdLst><p:sldId>{one_id}</p:sldId></p:sldIdLst>", 1),
                "id without a list": (one + one_id, 1),
                "in an extension list of another namespace": (one + extension("", ' xmlns="urn:x"', filled), 1),
                "behind an extension list": (one + extension("p:", "", "") + filled, 1),
            }
            for name, (inner, given) in cases.items():
                with self.subTest(name=name, space=space):
                    deck = SimpleNamespace(element=presentation(inner), slides=[Slide(title("T"))] * given)
                    self.refused(deck, "bad_input:presentation")

    def test_presentation_without_a_slide_id_list_refused_before_the_slides_are_asked_for(self):
        class Whole:
            asked = 0

            @property
            def slides(self):
                self.asked += 1
                return ()

        whole = Whole()
        for inner in ("", "<!--c--><p:sldSz/>", "<p:extLst><p:ext/></p:extLst>"):
            with self.subTest(inner=inner):
                whole.element = presentation(inner)
                self.refused(whole, "bad_input:presentation")
        self.assertEqual(whole.asked, 0)

    def test_entity_anywhere_in_the_presentation_part_refused(self):
        """What an entity the parser left stands for is unknown: a slide id or a whole list may be in it. The mark
        <x/> says where it stands, given is what the library finds beside it."""

        def Entity():
            """Like the function of the XML library that is the tag of an entity."""

        cases = {
            "instead of the list": ("<x/>", 0),
            "before the list": ("<x/>" + ids(1), 1),
            "behind the list": (ids(1) + "<x/>", 1),
            "beside an empty list": (ids(0) + "<x/>", 0),
            "in the list": ("<p:sldIdLst><p:sldId/><x/></p:sldIdLst>", 1),
            "in the list and counted as a slide": ("<p:sldIdLst><p:sldId/><x/></p:sldIdLst>", 2),
            "in a slide id": ("<p:sldIdLst><p:sldId><x/></p:sldId></p:sldIdLst>", 1),
            "in the list of masters": ("<p:sldMasterIdLst><x/></p:sldMasterIdLst>" + ids(1), 1),
            "in an extension": (ids(1) + "<p:extLst><p:ext><x/></p:ext></p:extLst>", 1),
            "in an alternative": ("<mc:AlternateContent><mc:Choice><x/></mc:Choice></mc:AlternateContent>", 0),
        }
        for name, (inner, given) in cases.items():
            for odd in (Entity, None, 7, b"Comment"):
                with self.subTest(name=name, odd=odd):
                    root = presentation(inner)
                    root.find(".//x").tag = odd
                    whole = SimpleNamespace(element=root, slides=[Slide(title("T"))] * given)
                    self.refused(whole, "bad_input:presentation")

    def test_comment_anywhere_in_the_presentation_part_is_no_entity(self):
        for made in (ET.Comment, ET.ProcessingInstruction):
            root = presentation(ids(1) + "<p:extLst><p:ext/></p:extLst>")
            for node in list(root.iter()):
                node.append(made("c"))
            with self.subTest(made=made.__name__):
                listed = list_slides(SimpleNamespace(element=root, slides=[Slide(title("T"))]))
                self.assertEqual(listed, Listed(1, "slide 1: T"))

    def test_slides_that_do_not_match_the_ids_refused(self):
        for named, given in ((0, 1), (1, 0), (2, 1), (1, 2)):
            with self.subTest(named=named, given=given):
                whole = SimpleNamespace(element=presentation(ids(named)), slides=[Slide(title("T"))] * given)
                self.refused(whole, "bad_input:presentation")

    def test_presentation_part_of_another_kind_refused(self):
        slide = Slide(title("T"))
        for element in (None, "p", slide.element, parse(f"<p:x {SPACES}>{ids(1)}</p:x>"), presentation(ids(1))[0]):
            self.refused(SimpleNamespace(element=element, slides=[slide]), "bad_input:presentation")

    def test_too_many_slide_ids_refused_before_the_library_builds_the_slides(self):
        class Whole:
            element = presentation(ids(pptx_read.MAX_SLIDES + 1))
            asked = 0

            @property
            def slides(self):
                self.asked += 1
                return [Slide()] * (pptx_read.MAX_SLIDES + 1)

        whole = Whole()
        self.refused(whole, "too_many_slides")
        whole.element = presentation(ids(1) + ids(0))
        self.refused(whole, "bad_input:presentation")
        with mock.patch.object(pptx_read, "MAX_ELEMENTS", 3):
            self.refused(whole, "presentation_too_large")
        self.assertEqual(whole.asked, 0)

    def test_text_cap_counts_what_is_put_between_the_pieces_while_reading(self):
        run, many = "<a:r><a:t>{}</a:t></a:r>".format, 100
        pages = {  # each piece takes two characters or more in the line, but only one is its own
            "space after": shape(f"<a:p>{run('x ') * many}</a:p>"),
            "space before": shape(f"<a:p>{run(' x') * many}</a:p>"),
            "breaks": shape(f"<a:p>{(run('x') + '<a:br/>') * many}</a:p>"),
            "title paragraphs": shape(para("x") * many, place="title"),
            "cell paragraphs": table([cell(para("x") * many)]),
            "cells": table([cell(para("x"))] * many),
            "bars": table([cell(para("|"))] * many),
            "backslashes": table(*[[cell(para("\\"))]] * many),
        }
        for name, shapes in pages.items():
            with self.subTest(name=name):
                slide, read = Slide(shapes), mock.Mock(side_effect=pptx_read._raw)
                with mock.patch.object(pptx_read, "MAX_TOTAL_CHARS", many), mock.patch.object(pptx_read, "_raw", read):
                    self.refused(deck(slide), "too_many_chars")
                self.assertLess(read.call_count, 60)

    def test_page_of_another_kind_refused(self):
        slide = Slide(title("T"))
        slide.element = page("sldLayout", [title("T")])
        self.refused(deck(slide), "bad_input:presentation")

    def test_slide_without_shape_tree_refused(self):
        slide = Slide()
        slide.element = parse(f"<p:sld {SPACES}><p:cSld/></p:sld>")
        self.refused(deck(slide), "bad_input:presentation")

    def test_unclear_notes_flag_refused(self):
        for value in (None, 0, 1, "yes"):
            slide = Slide(title("T"), notes=[])
            slide.has_notes_slide = value
            self.refused(deck(slide), "bad_input:presentation")

    def test_bad_level_refused(self):
        for level in ("", "-1", "9", "01", "one", "\u0661"):
            self.refused(deck(Slide(shape(para("x", f'<a:pPr lvl="{level}"/>')))), "bad_input:presentation")

    def test_text_with_elements_inside_refused(self):
        self.refused(deck(Slide(shape(para("a<a:b/>lost")))), "bad_input:presentation")

    def test_one_bad_slide_closes_the_whole_listing(self):
        self.refused(deck(Slide(title("Good")), Slide(shape(para("x", '<a:pPr lvl="x"/>')))), "bad_input:presentation")


class SkippedTests(Base):
    def test_pictures_and_charts_named_as_skipped(self):
        lines = self.lines(Slide(picture(), frame(CHART, name="Chart 4")))
        self.assertEqual(lines[1:], ['1.1 skipped: picture "Picture 3"', '1.2 skipped: chart "Chart 4"'])

    def test_other_frames_named_as_skipped(self):
        cases = {
            "http://schemas.microsoft.com/office/drawing/2014/chartex": "chart",
            "http://schemas.openxmlformats.org/drawingml/2006/diagram": "diagram",
            "http://schemas.openxmlformats.org/presentationml/2006/ole": "embedded object",
            "http://schemas.openxmlformats.org/drawingml/2006/table": "object",  # but no table in it
            "urn:new": "object",
        }
        for uri, kind in cases.items():
            self.assertEqual(self.lines(Slide(frame(uri)))[1:], [f'1.1 skipped: {kind} "Frame"'])
        bare = f"<p:graphicFrame>{named('GraphicFrame', 'Frame')}</p:graphicFrame>"
        self.assertEqual(self.lines(Slide(bare))[1:], ['1.1 skipped: object "Frame"'])

    def test_unknown_shape_named_as_skipped(self):
        other = f"<mc:AlternateContent><mc:Choice>{shape(para('x'))}</mc:Choice></mc:AlternateContent>"
        lines = self.lines(Slide(other, "<p:contentPart/>"))
        self.assertEqual(lines[1:], ['1.1 skipped: object "Shape"', "1.2 skipped: object"])

    def test_hidden_shapes_named_without_their_text(self):
        lines = self.lines(
            Slide(
                shape(para("secret"), extra='hidden="1"'),
                group(shape(para("secret")), extra='hidden="true"'),
                shape(para("seen"), extra='hidden="0"'),
                shape(para("seen"), extra='hidden="false"'),
            )
        )
        hidden = ['1.1 skipped: hidden object "Shape"', '1.2 skipped: hidden object "Group"']
        self.assertEqual(lines[1:], [*hidden, "1.3 text: seen", "1.4 text: seen"])

    def test_picture_fill_named_and_text_kept(self):
        lines = self.lines(Slide(shape(para("over"), fill="<a:blipFill/>")))
        self.assertEqual(lines[1:], ['1.1 skipped: picture "Shape"', "1.2 text: over"])

    def test_picture_fill_of_a_furniture_placeholder_named(self):
        picture_line = 'skipped: picture "Shape"'
        for kind in ("dt", "ftr", "sldNum", "hdr", "sldImg"):
            left = ASIDE if kind in ("dt", "ftr", "sldNum") else LEFT
            filled = shape(para("7"), place=kind, fill="<a:blipFill/>")
            with self.subTest(kind=kind, on="slide"):
                self.assertEqual(self.lines(Slide(filled))[1:], [f"1.1 {picture_line}", f"1.2 {left} (1)"])
            with self.subTest(kind=kind, on="notes"):
                lines = self.lines(Slide(notes=[filled]))
                self.assertEqual(lines[1:], [f"1.1 notes {picture_line}", f"1.2 notes {left} (1)"])
            with self.subTest(kind=kind, on="no text"):
                bare = shape(place=kind, fill="<a:blipFill/>")
                self.assertEqual(self.lines(Slide(bare))[1:], [f"1.1 {picture_line}"])
            with self.subTest(kind=kind, on="another fill"):
                plain = shape(para("7"), place=kind, fill="<a:solidFill/>")
                self.assertEqual(self.lines(Slide(plain))[1:], [f"1.1 {left} (1)"])

    def test_picture_fills_the_docstring_leaves_out_lose_no_text(self):
        """The limit the top of the module states: these get no line, and the text beside them stays."""
        blip = "<a:blipFill/>"
        letters = f"<a:p><a:pPr><a:buBlip/></a:pPr><a:r><a:rPr>{blip}</a:rPr><a:t>a</a:t></a:r></a:p>"
        grid = table([cell(para("a"))])
        effect = f"<a:effectLst><a:fillOverlay>{blip}</a:fillOverlay></a:effectLst>"
        pages = {
            "background": Slide(shape(para("a"))),
            "letters and bullet": Slide(shape(letters)),
            "underline": Slide(shape(letters.replace(blip, f"<a:uFill>{blip}</a:uFill>"))),
            "effect": Slide(shape(para("a"), fill=effect)),
            "group": Slide(group(shape(para("a"))).replace("<p:grpSpPr/>", f"<p:grpSpPr>{blip}</p:grpSpPr>")),
            "table": Slide(grid.replace("<a:tableStyleId>", f"{blip}<a:tableStyleId>")),
            "table cell": Slide(grid.replace("<a:tcPr/>", f"<a:tcPr>{blip}</a:tcPr>")),
        }
        back = parse(f"<p:bg {SPACES}><p:bgPr>{blip}</p:bgPr></p:bg>")
        pages["background"].element.find(f"{{{P}}}cSld").insert(0, back)
        for name, slide in pages.items():
            with self.subTest(name=name):
                self.assertIsNotNone(slide.element.find(f".//{{{A}}}blipFill"))
                text = ["1.1 table, 1 rows", "1.1 row 1: a"] if "table" in name else ["1.1 text: a"]
                self.assertEqual(self.lines(slide)[1:], text)
        limit = "a bullet, in an effect or to fill letters, an underline, a table, a table cell, a group or the background"
        self.assertIn(limit, " ".join(pptx_read.__doc__.split()))

    def test_equation_in_a_text_named_as_skipped(self):
        lines = self.lines(Slide(shape("<a:p><a:r><a:t>x is </a:t></a:r><mc:AlternateContent/></a:p>")))
        self.assertEqual(lines[1:], ["1.1 skipped: object in a text", "1.2 text: x is"])

    def test_comment_in_a_text_is_no_object(self):
        slide = Slide(shape(para("x")))
        slide.element.find(f".//{{{A}}}p").append(ET.Comment("c"))
        self.assertEqual(self.lines(slide)[1:], ["1.1 text: x"])

    def test_connectors_and_furniture_not_listed(self):
        shapes = [f"<p:cxnSp>{named('CxnSp')}</p:cxnSp>", "<p:extLst/>", "<!-- c -->"]
        shapes += [shape(para("7"), place=kind) for kind in ("dt", "ftr", "hdr", "sldNum", "sldImg")]
        slide = Slide(*shapes)
        slide.element.find(f".//{{{P}}}spTree").append(ET.Comment("c"))
        self.assertEqual(self.lines(slide), ["slide 1, no title", f"1.1 {ASIDE} (3)", f"1.2 {LEFT} (2)"])


def lost(kind):
    """The XML of a child no container knows, with text in it."""
    text = para("LOST")
    if kind == "unknown":
        return f'<x:new xmlns:x="urn:x" {SPACES}>{text}</x:new>'
    choice = f"<mc:Choice>{text}</mc:Choice><mc:Fallback>{text}</mc:Fallback>"
    return f"<mc:AlternateContent {SPACES}>{choice}</mc:AlternateContent>"


class ClosedTests(Base):
    """No container loses a child without a line that says so."""

    def whole(self):
        """A slide with notes that holds every container, and the two page elements."""
        words = "<a:p><a:pPr/><a:r><a:t>keep</a:t></a:r><a:br/><a:fld><a:t>on</a:t></a:fld></a:p>"
        body = shape(words, place="body", fill="<a:blipFill/>")
        slide = Slide(body, group(shape(para("in"))), table([cell(para("a")), cell(para("b"))]))
        slide.notes = page("notes", [shape(para("said"))])
        slide.has_notes_slide = True
        return slide

    def listing(self, slide):
        slide = SimpleNamespace(
            element=slide.element, has_notes_slide=True, notes_slide=SimpleNamespace(element=slide.notes)
        )
        return self.lines(slide)

    def find(self, slide, tag):
        for root in (slide.element, slide.notes):
            for unread in [n for n in root.iter() if n.tag.endswith("}nvGrpSpPr")]:
                unread.clear()  # it has a nvPr of its own, which is never read
            for node in root.iter(tag):
                return node
        self.fail(f"no {tag[-20:]} in the test slide: add it to whole()")

    def skipped(self, lines):
        return [line.split("skipped: ")[1] for line in lines if "skipped: " in line]

    def test_unknown_child_of_every_container_is_named(self):
        before = self.skipped(self.listing(self.whole()))
        self.assertEqual(before, ['picture "Shape"'])
        for tag, part in pptx_read._PARTS.items():
            for kind in ("unknown", "alternate"):
                for first in (True, False):
                    with self.subTest(tag=tag[-20:], kind=kind, first=first):
                        slide = self.whole()
                        node = self.find(slide, tag)
                        node.insert(0 if first else len(node), parse(lost(kind)))
                        lines = self.listing(slide)
                        self.assertEqual(sorted(self.skipped(lines)), sorted([*before, part.other]))
                        self.assertIn("text: keep on", "\n".join(lines))

    def test_second_copy_of_every_single_part_is_named(self):
        for tag, part in pptx_read._PARTS.items():
            for single in part.once:
                with self.subTest(tag=tag[-20:], single=single[-20:]):
                    slide = self.whole()
                    nodes = [*slide.element.iter(tag), *slide.notes.iter(tag)]
                    parent = next((node for node in nodes if node.find(single) is not None), None)
                    self.assertIsNotNone(parent, "add it to whole()")
                    before = self.skipped(self.listing(slide))
                    parent.append(copy.deepcopy(parent.find(single)))
                    after = self.skipped(self.listing(slide))
                    self.assertEqual(len(after), len(before) + 1)
                    self.assertTrue(any(line.startswith(part.other) for line in after))

    def test_wrapped_paragraph_keeps_its_place(self):
        body = shape(para("one"), lost("alternate"), para("two"))
        want = ["1.1 text: one", "1.2 skipped: object in a text", "1.3 text: two"]
        self.assertEqual(self.lines(Slide(body))[1:], want)

    def test_wrapped_row_and_cell_are_counted(self):
        gap = lost("alternate")
        rows = table([cell(para("a")), gap, cell(para("b"))], [cell(para("c"))])
        rows = rows.replace("</a:tr><a:tr", f"</a:tr>{gap}<a:tr")
        want = ["1.1 table, 3 rows", "1.1 row 1: a |  | b", "1.1 row 2: ", "1.1 row 3: c"]
        want += ["1.2 skipped: object in a table row", "1.3 skipped: object in a table"]
        self.assertEqual(self.lines(Slide(rows))[1:], want)

    def test_unknown_child_named_where_the_text_is_not_listed(self):
        gap = lost("unknown")
        date = shape(para("7"), place="dt").replace("</p:sp>", f"{gap}</p:sp>")
        self.assertEqual(self.lines(Slide(date))[1:], ["1.1 skipped: object in a shape", f"1.2 {ASIDE} (1)"])
        merged = cell(para("x"), extra='hMerge="1"').replace("</a:tc>", f"{gap}</a:tc>")
        want = ["1.1 table, 1 rows", "1.1 row 1: ", "1.2 skipped: object in a table cell", f"1.3 {LEFT} (1)"]
        self.assertEqual(self.lines(Slide(table([merged])))[1:], want)
        heading = title("T").replace("</p:txBody>", f"{gap}</p:txBody>")
        self.assertEqual(self.lines(Slide(heading)), ["slide 1: T", "1.1 skipped: object in a text"])

    def test_frame_without_a_table_has_one_line(self):
        inner = lost("unknown")
        self.assertEqual(self.lines(Slide(frame(CHART, inner)))[1:], ['1.1 skipped: chart "Frame"'])

    def test_hidden_unknown_shape_is_named_as_hidden(self):
        ink = named("ContentPart", "Ink", 'hidden="1"')
        part = f"<p:contentPart>{ink}</p:contentPart>"
        self.assertEqual(self.lines(Slide(part))[1:], ['1.1 skipped: hidden object "Ink"'])

    def test_page_of_the_other_kind_refused(self):
        slide = self.whole()
        slide.element, slide.notes = slide.notes, slide.element
        both = SimpleNamespace(element=slide.element, has_notes_slide=False)
        self.assertEqual(pptx_read.list_slides(deck(both)), pptx_read.Refused(pptx_read.BAD_PRESENTATION))
        notes = SimpleNamespace(element=slide.notes)
        wrong = SimpleNamespace(element=slide.notes, has_notes_slide=True, notes_slide=notes)
        self.assertEqual(pptx_read.list_slides(deck(wrong)), pptx_read.Refused(pptx_read.BAD_PRESENTATION))

    def test_comments_are_ignored_in_every_container(self):
        want = self.listing(self.whole())
        for tag in pptx_read._PARTS:
            slide = self.whole()
            self.find(slide, tag).insert(0, ET.Comment("c"))
            self.assertEqual(self.listing(slide), want, tag[-20:])

    def test_processing_instructions_are_ignored_in_every_container(self):
        want = self.listing(self.whole())
        for tag in pptx_read._PARTS:
            slide = self.whole()
            self.find(slide, tag).insert(0, ET.ProcessingInstruction("p", "i"))
            self.assertEqual(self.listing(slide), want, tag[-20:])

    def test_other_node_without_a_text_tag_is_named_in_every_container(self):
        """Stand-ins for the entity node of a parser that does not resolve entities."""

        def Entity():
            """Its tag is the function that makes it, as with a comment."""

        before = self.skipped(self.listing(self.whole()))
        for tag, part in pptx_read._PARTS.items():
            for odd in (Entity, None, 7, b"Comment", "comment".encode):
                with self.subTest(tag=tag[-20:], odd=str(odd)[:40]):
                    slide = self.whole()
                    node = ET.Element("x")
                    node.tag, node.text = odd, "LOST"
                    self.find(slide, tag).append(node)
                    self.assertEqual(sorted(self.skipped(self.listing(slide))), sorted([*before, part.other]))

    def test_other_node_in_a_row_takes_the_place_of_a_cell(self):
        slide = Slide(table([cell(para("A")), cell(para("B"))]))
        node = ET.Element("x")
        node.tag = len
        slide.element.find(f".//{{{A}}}tr").insert(1, node)
        want = ["1.1 table, 1 rows", "1.1 row 1: A |  | B", "1.2 skipped: object in a table row"]
        self.assertEqual(self.lines(slide)[1:], want)


# Every on/off mark: the value as the file writes it, and what it means (None: unclear).
FLAGS = {"1": True, "true": True, " true ": True, "&#10;1&#9;": True, "0": False, "false": False, " false ": False}
FLAGS |= dict.fromkeys(("", " ", "True", "False", "TRUE", "garbage", "on", "yes", "00", "-1", "&#160;1", "&#1633;"))


class FlagTests(Base):
    """Text is left out only for a mark that is clearly on; an unclear mark is named."""

    def unclear(self, name, value):
        shown = "" if value.strip() == "" else value.replace("&#160;", "").replace("&#1633;", "\u0661")
        return f'skipped: unclear {name} value "{shown}"'

    def test_merge_marks(self):
        for name in ("hMerge", "vMerge"):
            for value, on in FLAGS.items():
                with self.subTest(name=name, value=value):
                    lines = self.lines(Slide(table([cell(para("LOST"), extra=f'{name}="{value}"')])))
                    want = ["1.1 table, 1 rows", "1.1 row 1: " + ("" if on else "LOST")]
                    want += [f"1.2 {self.unclear(name, value)}"] if on is None else []
                    want += [f"1.2 {LEFT} (1)"] if on else []
                    self.assertEqual(lines[1:], want)

    def test_two_unclear_merge_marks_are_both_named(self):
        lines = self.lines(Slide(table([cell(para("LOST"), extra='hMerge="x" vMerge="y"')])))
        self.assertEqual(lines[2], "1.1 row 1: LOST")
        self.assertEqual([line[4:] for line in lines[3:]], [self.unclear("hMerge", "x"), self.unclear("vMerge", "y")])
        lines = self.lines(Slide(table([cell(para("gone"), extra='hMerge="1" vMerge="y"')])))
        self.assertEqual(lines[2:], ["1.1 row 1: ", f"1.2 {self.unclear('vMerge', 'y')}", f"1.3 {LEFT} (1)"])

    def test_hidden_mark_of_a_shape(self):
        for value, on in FLAGS.items():
            with self.subTest(value=value):
                lines = self.lines(Slide(shape(para("LOST"), extra=f'hidden="{value}"')))
                want = ['1.1 skipped: hidden object "Shape"'] if on else ["1.1 text: LOST"]
                if on is None:
                    want = [f"1.1 {self.unclear('hidden', value)}", "1.2 text: LOST"]
                self.assertEqual(lines[1:], want)

    def test_show_mark_of_a_slide(self):
        for value, on in FLAGS.items():
            with self.subTest(value=value):
                lines = self.lines(Slide(title("T"), extra=f'show="{value}"'))
                want = ["slide 1 (hidden): T" if on is False else "slide 1: T"]
                want += [f"1.1 {self.unclear('show', value)}"] if on is None else []
                self.assertEqual(lines, want)

    def test_name_and_hidden_mark_only_from_their_known_place(self):
        def fake(extra):
            return f'<x:new xmlns:x="urn:x"><p:cNvPr id="1" name="Fake" {extra}/></x:new>'

        seen = shape(para("seen")).replace("<p:sp>", "<p:sp>" + fake('hidden="1"'))
        self.assertEqual(self.lines(Slide(seen))[1:], ["1.1 skipped: object in a shape", "1.2 text: seen"])
        secret = shape(para("secret"), extra='hidden="1"').replace("<p:sp>", "<p:sp>" + fake('hidden="0"'))
        self.assertEqual(self.lines(Slide(secret))[1:], ['1.1 skipped: hidden object "Shape"'])
        photo = picture().replace("<p:pic>", "<p:pic>" + fake(""))
        self.assertEqual(self.lines(Slide(photo))[1:], ['1.1 skipped: picture "Picture 3"'])

    def test_second_text_of_a_run_is_named_and_not_joined(self):
        for tag in ("r", "fld"):
            run = f"<a:p><a:{tag}><a:t>KEEP</a:t><a:t>LOST</a:t></a:{tag}></a:p>"
            want = ["1.1 skipped: object in a text", "1.2 text: KEEP"]
            self.assertEqual(self.lines(Slide(shape(run)))[1:], want)


class TextTests(Base):
    def test_slide_order_kept(self):
        lines = self.lines(*(Slide(title(name)) for name in ("Zeta", "Alpha", "Mid")))
        self.assertEqual(lines, ["slide 1: Zeta", "slide 2: Alpha", "slide 3: Mid"])

    def test_notes_shown_as_notes(self):
        notes = [shape(para("n"), place="sldImg"), shape(para("Say hello"), para("Then stop"), place="body")]
        notes += [title("Odd"), table([cell(para("a"))]), picture()]
        lines = self.lines(Slide(title("T"), shape(para("point")), notes=notes))
        self.assertEqual(
            lines,
            [
                "slide 1: T",
                "1.1 text: point",
                "1.2 notes: Say hello",
                "1.3 notes: Then stop",
                "1.4 notes: Odd",
                "1.5 notes table, 1 rows",
                "1.5 notes row 1: a",
                '1.6 notes skipped: picture "Picture 3"',
                f"1.7 notes {LEFT} (1)",
            ],
        )

    def test_missing_notes_page_is_not_made(self):
        self.assertEqual(self.lines(Slide(title("T"))), ["slide 1: T"])

    def test_bullets_with_levels_in_shape_order(self):
        body = shape(para("a"), para("b", '<a:pPr lvl="1"/>'), para("c", '<a:pPr lvl="0"/>'), para(" "))
        lines = self.lines(Slide(body, title("Last in file"), group(shape(para("d")))))
        self.assertEqual(
            lines, ["slide 1: Last in file", "1.1 text: a", "1.2 text, level 2: b", "1.3 text: c", "1.4 text: d"]
        )

    def test_animated_slide_has_no_skipped_line(self):
        slide = Slide(title("T"), shape(para("a")), after=appear("style.visibility"))
        self.assertEqual(self.lines(slide), ["slide 1: T", "1.1 text: a"])

    def test_titles(self):
        second = shape(para("Two"), place="ctrTitle")
        self.assertEqual(self.lines(Slide(title("One"), second)), ["slide 1: One", "1.1 text: Two"])
        self.assertEqual(self.lines(Slide(second)), ["slide 1: Two"])
        self.assertEqual(self.lines(Slide(title(" "))), ["slide 1, no title"])
        self.assertEqual(self.lines(Slide(shape(para("a"), para("b"), place="title"))), ["slide 1: a b"])

    def test_hidden_slide_is_marked(self):
        slides = [Slide(title("T"), extra=extra) for extra in ('show="0"', 'show="false"', 'show="1"', 'show="true"')]
        want = ["slide 1 (hidden): T", "slide 2 (hidden): T", "slide 3: T", "slide 4: T"]
        self.assertEqual(self.lines(*slides), want)

    def test_table_rows_and_cells(self):
        rows = table(
            [cell(para("a"), para("b")), cell(para("x|y\\"))],
            [cell(para("wide"), extra='gridSpan="2"'), cell(para("lost"), extra='hMerge="1"')],
            [cell(), cell(para("lost"), extra='vMerge="true"'), "<a:tc/>"],
            [cell("<a:p><mc:AlternateContent/></a:p>")],
        )
        lines = self.lines(Slide(rows, table(), shape(para("after"))))
        want = ["1.1 table, 4 rows", "1.1 row 1: a b | x\\|y\\\\", "1.1 row 2: wide | ", "1.1 row 3:  |  | "]
        want += ["1.1 row 4: ", "1.2 skipped: object in a text", "1.3 table, 0 rows", "1.4 text: after"]
        want += [f"1.5 {LEFT} (2)"]
        self.assertEqual(lines[1:], want)

    def test_text_never_starts_a_line(self):
        for mark in ("&#10;", "&#13;", "&#9;", "&#133;", "&#8232;", "&#8233;", "</a:t></a:r><a:br/><a:r><a:t>"):
            bad = f"a{mark}slide 9: b"
            shapes = [title(bad), shape(para(bad)), table([cell(para(bad))])]
            if "<" not in mark:
                shapes.append(picture(bad))
            for line in self.lines(Slide(*shapes))[0:]:
                self.assertRegex(line, r"^(slide 1: |1\.\d )")
                self.assertEqual(len(line.splitlines()), 1)

    def test_control_characters_become_a_space(self):
        slide = Slide(title("T"))
        slide.element.find(f".//{{{A}}}t").text = "a\x0b\x1b\x00b"
        self.assertEqual(self.lines(slide), ["slide 1: a b"])

    def test_fields_and_empty_text_elements(self):
        text = "<a:p><a:r><a:t>on </a:t></a:r><a:fld><a:t>Monday</a:t></a:fld><a:r><a:t/></a:r></a:p>"
        self.assertEqual(self.lines(Slide(shape(text)))[1:], ["1.1 text: on Monday"])

    def test_shape_without_text_and_empty_presentation(self):
        self.assertEqual(self.lines(Slide(f"<p:sp>{named('Sp')}</p:sp>")), ["slide 1, no title"])
        for inner in (ids(0), "<!--c--><p:sldIdLst><!--c--></p:sldIdLst><p:sldSz/>"):
            self.assertEqual(list_slides(SimpleNamespace(element=presentation(inner), slides=())), Listed(0, ""))

    def test_other_parts_that_name_slides_are_no_second_slide_list(self):
        """Sections and custom shows, as PowerPoint writes them, name slides that p:sldIdLst has."""
        inner = (
            '<p:sldMasterIdLst><p:sldMasterId id="1"/></p:sldMasterIdLst><!--c--><p:sldIdLst><!--c-->'
            '<p:sldId id="256"><p:extLst/></p:sldId></p:sldIdLst><p:sldSz/><p:notesSz/><p:custShowLst>'
            '<p:custShow name="S" id="0"><p:sldLst><p:sld/></p:sldLst></p:custShow></p:custShowLst>'
            f'<mc:AlternateContent/><p:extLst><p:ext><s:sectionLst xmlns:s="{SECTIONS}"><s:section name="A">'
            '<s:sldIdLst><s:sldId id="256"/></s:sldIdLst></s:section></s:sectionLst></p:ext></p:extLst>'
        )
        got = list_slides(SimpleNamespace(element=presentation(inner), slides=[Slide(title("T"))]))
        self.assertEqual(got, Listed(1, "slide 1: T"))

    def test_sections_at_any_depth_of_an_extension_list_are_no_second_slide_list(self):
        named_again = f'<s:x xmlns:s="{SECTIONS}"><s:sldIdLst><s:sldId id="256"/></s:sldIdLst><s:sldId/></s:x>'
        extension = f"<p:extLst><p:ext><p:extLst/>{named_again}</p:ext></p:extLst>"
        for inner in (
            ids(1) + extension,
            extension + ids(1),
            f"<p:sldIdLst><p:sldId>{extension}</p:sldId></p:sldIdLst>",
            f"{ids(1)}<p:extLst><p:ext><mc:AlternateContent>{extension}</mc:AlternateContent></p:ext></p:extLst>",
        ):
            with self.subTest(inner=inner):
                got = list_slides(SimpleNamespace(element=presentation(inner), slides=[Slide(title("T"))]))
                self.assertEqual(got, Listed(1, "slide 1: T"))

    def test_presentation_is_not_changed(self):
        slide = Slide(title("T"), table([cell(para("a|b"))]), picture())
        before = key(slide.element)
        self.lines(slide)
        self.assertEqual(key(slide.element), before)


class AccountingTests(Base):
    """Every piece of text of a page is listed, lies under a node with a "skipped" line, or is counted."""

    def test_text_under_a_part_that_is_passed_over_is_counted(self):
        run = "<a:r><a:t>LOST</a:t></a:r>"
        for tag in ("pPr", "endParaRPr", "rPr", "bodyPr"):
            with self.subTest(tag=tag):
                slide = Slide(shape(para("keep", "<a:pPr/>")))
                slide.element.find(f".//{{{A}}}{tag}").append(parse(f"<a:x {SPACES}>{run}</a:x>"))
                self.assertEqual(self.lines(slide)[1:], ["1.1 text: keep", f"1.2 {LEFT} (1)"])

    def test_loose_text_is_counted(self):
        for tag, place in (("t", "tail"), ("r", "text"), ("p", "text"), ("tc", "text"), ("tbl", "tail")):
            with self.subTest(tag=tag, place=place):
                slide = Slide(table([cell(para("keep"))]))
                setattr(slide.element.find(f".//{{{A}}}{tag}"), place, "LOST")
                self.assertEqual(self.lines(slide)[2:], ["1.1 row 1: keep", f"1.2 {LEFT} (1)"])

    def test_loose_text_beside_a_skipped_thing_is_counted(self):
        slide = Slide(shape(para("over"), fill="<a:blipFill>in</a:blipFill>LOST"), picture() + "LOST")
        want = ['1.1 skipped: picture "Shape"', "1.2 text: over", '1.3 skipped: picture "Picture 3"', f"1.4 {LEFT} (2)"]
        self.assertEqual(self.lines(slide)[1:], want)

    def test_white_space_and_comments_are_not_counted(self):
        slide = Slide(" \n\t", shape(para("x")), "\n")
        body = slide.element.find(f".//{{{P}}}txBody")
        body.extend([ET.Comment("c"), ET.ProcessingInstruction("p", "i")])
        self.assertEqual(self.lines(slide)[1:], ["1.1 text: x"])
        body[-1].tail = "LOST"
        self.assertEqual(self.lines(slide)[1:], ["1.1 text: x", f"1.2 {LEFT} (1)"])

    def test_comment_inside_a_text_is_passed_over_and_its_tail_kept(self):
        slide = Slide(shape(para("one ")))
        text = slide.element.find(f".//{{{A}}}t")
        for node, tail in ((ET.Comment("c"), "two "), (ET.ProcessingInstruction("p", "i"), "three")):
            node.tail = tail
            text.append(node)
        self.assertEqual(self.lines(slide)[1:], ["1.1 text: one two three"])

    def test_ordinary_slide_has_no_skipped_line(self):
        self.assertEqual(self.lines(*ordinary()), ORDINARY)

    def test_ordinary_slide_as_the_library_writes_it_has_no_skipped_line(self):
        """The XML the library writes for ORDINARY, copied by hand."""
        head = '<p:cNvPr id="2" name="Title 1"/><p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr><p:nvPr>{}</p:nvPr>'
        one = "<p:sp><p:nvSpPr>" + head + "</p:nvSpPr><p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/>{}</p:txBody></p:sp>"
        text = "<a:p><a:r><a:t>{}</a:t></a:r></a:p>".format
        cells = "".join(
            f"<a:tc><a:txBody><a:bodyPr/><a:lstStyle/>{text(name)}</a:txBody><a:tcPr/></a:tc>"
            for name in ("Yıl", "Değer")
        )
        cells = f'<a:tblGrid><a:gridCol w="50"/><a:gridCol w="50"/></a:tblGrid><a:tr h="100">{cells}</a:tr>'
        cells = frame("http://schemas.openxmlformats.org/drawingml/2006/table", f"<a:tbl>{LOOK}{cells}</a:tbl>")
        cells = cells.replace(
            "<p:cNvGraphicFramePr/>", '<p:cNvGraphicFramePr><a:graphicFrameLocks noGrp="1"/></p:cNvGraphicFramePr>'
        )
        after = "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"
        mark, points = '<p:ph type="title"/>', text("Birinci madde") + text("İkinci madde")
        first = one.format(mark, text("Değerleme Özeti")), one.format('<p:ph idx="1"/>', points)
        slides = Slide(*first, after=after), Slide(one.format(mark, text("Tablo")), cells, after=after)
        self.assertEqual(self.lines(*slides), ORDINARY)

    if importlib.util.find_spec("pptx"):  # no test at all without the library: the runner allows only listed skips

        def test_ordinary_deck_of_the_library_itself_has_no_skipped_line(self):
            self.assertEqual(list_slides(self.library_deck()), Listed(2, "\n".join(ORDINARY)))

    def library_deck(self):
        pptx = importlib.import_module("pptx")
        deck = pptx.Presentation()
        first = deck.slides.add_slide(deck.slide_layouts[1])
        first.shapes.title.text = "Değerleme Özeti"
        first.placeholders[1].text_frame.text = "Birinci madde"
        first.placeholders[1].text_frame.add_paragraph().text = "İkinci madde"
        second = deck.slides.add_slide(deck.slide_layouts[5])
        second.shapes.title.text = "Tablo"
        cells = second.shapes.add_table(1, 2, 0, 0, 100, 100).table
        cells.cell(0, 0).text, cells.cell(0, 1).text = "Yıl", "Değer"
        file = io.BytesIO()
        deck.save(file)
        file.seek(0)
        return pptx.Presentation(file)

    def known(self, tag, value):
        """The lines after the title of a slide with a table and an animation, with value as the text of tag."""
        slide = Slide(table([cell(para("a"))]), after=appear("style.visibility"))
        slide.element.find(f".//{tag}").text = value
        return self.lines(slide)[3:]

    def test_table_style_id_is_not_text(self):
        tag = f"{{{A}}}tableStyleId"
        for value in (STYLE, STYLE.lower(), f"\n  {STYLE}\n", "{00000000-0000-0000-0000-000000000000}", "", None):
            with self.subTest(value=value):
                self.assertEqual(self.known(tag, value), [])
        others = [f"{STYLE} LOST", f"LOST {STYLE}", f"LOST{STYLE}", STYLE + STYLE, f"{STYLE} {STYLE}", STYLE[1:-1]]
        others += [STYLE[:-1], STYLE.replace("-", ""), STYLE.replace("5C", "5G"), STYLE.replace("5C", "５C"), "LOST"]
        for value in (*others, "{LOST}", "style.visibility"):
            with self.subTest(value=value):
                self.assertEqual(self.known(tag, value), [f"1.2 {LEFT} (1)"])

    def test_animation_property_name_is_not_text(self):
        tag = f"{{{P}}}attrName"
        names = "style.visibility ppt_x ppt_y ppt_w ppt_c r image fillcolor xshear fill.type stroke.on ScaleX"
        names += " style.fontSize style.textDecorationUnderline fill.color2 imageData.cropTop shadow.offset.x"
        for value in (*names.split(), "3d.view.rotation.x", " ppt_x\n", "", None):
            with self.subTest(value=value):
                self.assertEqual(self.known(tag, value), [])
        others = ["LOST text", "ppt_x LOST", "ppt_x, ppt_y", "ppt_x\nppt_y", "LOST.", ".x", "a..b", "a-b", "2026"]
        others += ["3.5", "LOST", "Satislar.yilda.artti", "Satislar.2026", "sifre_1234", "ppt_xy"]
        others += ["style", "style.a.b.c.d", "style." + "a" * 31]
        for value in (*others, "Değer", "x:y", STYLE):
            with self.subTest(value=value):
                self.assertEqual(self.known(tag, value), [f"1.2 {LEFT} (1)"])

    def test_id_beside_its_place_is_text(self):
        """The same id, counted once any step of the way from the page down to it is another one."""
        look, name = f"<a:tableStyleId>{STYLE}</a:tableStyleId>", "<p:attrName>style.Do.Not.Share</p:attrName>"
        for put in (look, name):
            for tag in ("bodyPr", "pPr", "rPr", "tcPr", "tblGrid"):
                with self.subTest(put=put, tag=tag):
                    slide = Slide(table([cell(para("a", "<a:pPr/>"))]))
                    slide.element.find(f".//{{{A}}}{tag}").append(parse(put.replace(">", f" {SPACES}>", 1)))
                    self.assertEqual(self.lines(slide)[3:], [f"1.2 {LEFT} (1)"])
        for tag in (f"{{{A}}}tableStyleId", f"{{{P}}}attrName"):
            for step in range(1, 20):
                slide = Slide(table([cell(para("a"))]), after=appear("ppt_x"))
                self.assertNotIn("skipped", "".join(self.lines(slide)))
                above = {child: node for node in slide.element.iter() for child in node}
                node = slide.element.find(f".//{tag}")
                for _ in range(step - 1):
                    node = above[node]
                if node not in above:
                    break
                between = parse(f"<p:extLst {SPACES}/>")
                between.append(node)
                above[node][list(above[node]).index(node)] = between
                with self.subTest(tag=tag, step=step):
                    got = list_slides(deck(slide))
                    self.assertTrue(got == Refused("bad_input:presentation") or "skipped: " in got.text, got)
            self.assertIn(step, (9, 10))  # so many elements stand on the way

    def test_property_name_is_no_text_wherever_a_time_node_may_stand(self):
        """Each way the file format allows from the timing down to a property name, and the same way cut short."""
        change = "<p:set><p:cBhvr>{}<p:attrNameLst><p:attrName>{}</p:attrName></p:attrNameLst></p:cBhvr></p:set>"
        for way in (
            "tnLst par cTn childTnLst",
            "tnLst seq cTn subTnLst",
            "tnLst excl cTn childTnLst",
            "bldLst bldP tmplLst tmpl tnLst",
            "bldLst bldP tmplLst tmpl tnLst par cTn childTnLst",
            "tnLst video cMediaNode cTn childTnLst",
            "tnLst audio cMediaNode cTn subTnLst",
            "tnLst set cBhvr cTn childTnLst",
        ):
            for tags, lines in ((way.split(), []), (way.split()[1:], [f"1.1 {LEFT} (1)"])):
                inner = change.format("<p:cTn/>", "style.visibility")
                for tag in reversed(tags):
                    inner = f"<p:{tag}>{inner}</p:{tag}>"
                with self.subTest(tags=tags):
                    slide = Slide(after=f"<p:timing>{inner}</p:timing>")
                    self.assertEqual(self.lines(slide)[1:], lines)

    def test_several_property_names_are_each_looked_at(self):
        slide = Slide(after=appear("ppt_x", "ppt_y", "LOST text", "ppt_w", "LOST too"))
        self.assertEqual(self.lines(slide)[1:], [f"1.1 {LEFT} (2)"])

    def test_only_the_own_text_of_an_id_is_passed_over(self):
        for tag, value in ((f"{{{A}}}tableStyleId", STYLE), (f"{{{P}}}attrName", "ppt_x")):
            for put in ("tail", "parent", "child", "child tail"):
                with self.subTest(tag=tag, put=put):
                    slide = Slide(table([cell(para("a"))]), after=appear("style.visibility"))
                    node = slide.element.find(f".//{tag}")
                    if put == "tail":
                        node.tail = value
                    elif put == "parent":
                        slide.element.find(f".//{tag}/..").text = value
                    else:
                        node.append(parse(f"<a:x {SPACES}/>"))
                        setattr(node[0], put.split()[-1].replace("child", "text"), value)
                    self.assertEqual(self.lines(slide)[3:], [f"1.2 {LEFT} (1)"])

    def test_text_is_read_as_the_xml_has_it(self):
        slide = Slide(shape("<a:p>LOST<a:r>LOST<a:t>x</a:t></a:r><a:br>LOST</a:br></a:p>"))
        self.assertEqual(slide.element.find(f".//{{{A}}}p").text, "x\v")  # what the library says
        self.assertEqual(self.lines(slide)[1:], ["1.1 text: x", f"1.2 {LEFT} (3)"])

    def test_entity_the_parser_left_is_counted(self):
        class Entity(ET.Element):  # as in the library: only the class of the entity knows its text
            text = property(lambda self: "&x;")

        for place, line in (("ftr", ASIDE), ("hdr", LEFT)):
            slide = Slide(shape(para(""), place=place))
            slide.element.find(f".//{{{A}}}bodyPr").append(Entity(lambda: None))
            self.assertEqual(self.lines(slide)[1:], [f"1.1 {line} (1)"])

    def test_class_that_gives_only_some_children_loses_no_text(self):
        inner = '<p:ext uri="x"/><p:sldIdLst><p:sldId id="1"/><p:sldId id="2">LOST</p:sldId></p:sldIdLst>'
        shapes = title("T"), shape(para("one"), para("two")), table([cell(para("a")), cell(para("b"), para("c"))])
        shapes += picture(), group(shape(para("in")), shape(para("side"))), shape(para("24"), para("Dec"), place="dt")
        slide = Slide(*shapes, after=f"<p:extLst>{inner}</p:extLst>")
        for at, tail in enumerate((" more", " and more")):
            slide.element.findall(f".//{{{A}}}t")[1].append(ET.Comment("c"))
            slide.element.findall(f".//{{{A}}}t")[1][at].tail = tail
        want = self.lines(slide)
        self.assertEqual([want[1], *want[-2:]], ["1.1 text: one more and more", f"1.7 {ASIDE} (2)", f"1.8 {LEFT} (1)"])
        nodes = [node for node in slide.element.iter() if type(node) is Element]
        for tag in (*sorted({node.tag for node in nodes}), None):
            with self.subTest(tag=tag):
                some = [node for node in nodes if tag in (node.tag, None)]
                for node in some:
                    node.__class__ = Few
                self.assertEqual(self.lines(slide), want)
                for node in some:
                    node.__class__ = Element

    def test_element_in_a_text_that_its_class_does_not_give_is_refused(self):
        slide = Slide(shape(para("x")))
        text = slide.element.find(f".//{{{A}}}t")
        text.extend([ET.Comment("c"), parse(f"<a:x {SPACES}>LOST</a:x>")])
        text.__class__ = Few
        self.refused(deck(slide), "bad_input:presentation")

    def test_date_footer_and_slide_number_have_one_line_of_their_own(self):
        number = '<a:p><a:fld id="{1}" type="slidenum"><a:t>7</a:t></a:fld></a:p>'
        shapes = shape(para("24 Dec"), place="dt"), shape(para("ACME"), place="ftr"), shape(number, place="sldNum")
        for some in range(1, 4):
            slide = Slide(*shapes[:some], shape(para("x")))
            self.assertEqual(self.lines(slide)[1:], ["1.1 text: x", f"1.2 {ASIDE} ({some})"])
        notes = [shape(para("say")), shapes[2]]
        self.assertEqual(self.lines(Slide(notes=notes))[1:], ["1.1 notes: say", f"1.2 notes {ASIDE} (1)"])

    def test_date_footer_and_slide_number_without_text_have_no_line(self):
        for kind in ("dt", "ftr", "sldNum"):
            with self.subTest(kind=kind):
                empty = [shape(para(" "), place=kind), shape(place=kind)]
                empty.append(empty[1].replace("<p:txBody><a:bodyPr/></p:txBody>", ""))  # no text body at all
                self.assertEqual(self.lines(Slide(*empty)), ["slide 1, no title"])

    def test_loose_text_beside_a_footer_text_is_still_unexpected(self):
        slide = Slide(shape(para("ACME"), place="ftr").replace("</p:sp>", "LOST</p:sp>"))
        self.assertEqual(self.lines(slide)[1:], [f"1.1 {ASIDE} (1)", f"1.2 {LEFT} (1)"])

    def fixtures(self):
        """Every different page that the other tests of this module hand in, taken while they run."""
        pages, real = {}, pptx_read._page

        def record(element, tag, titles, count):
            answer = real(element, tag, titles, count)  # a refused page shows nothing, so nothing can vanish
            pages.setdefault(key(element), (copy.deepcopy(element), titles))
            return answer

        suite = unittest.TestSuite()
        for tests in (RefusedTests, SkippedTests, ClosedTests, FlagTests, TextTests):
            suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(tests))
        with mock.patch.object(pptx_read, "_page", record):
            suite.run(unittest.TestResult())
        return list(pages.values())

    def read(self, root, titles):
        """The listed text, the number of pieces left over and the outermost named nodes."""
        page = pptx_read._Page(root, titles)
        skipped = [text for label, text in page.items if label == "skipped" and not text.startswith("unclear ")]
        left = [text for text in skipped if text.startswith((LEFT[9:], ASIDE[9:]))]
        self.assertEqual(len(left), len({text.split("(")[0] for text in left}))  # each line once
        named, nodes = [], [root]
        while nodes:
            node = nodes.pop()
            if node in page._skipped:
                named.append(node)
            else:
                nodes.extend(node)
        self.assertEqual(len(named), len(skipped) - len(left))  # one line for each named node
        text = "\n".join([page.title or "", *(text for _, text in page.items)])
        return text, sum(int(line.split("(")[1][:-1]) for line in left), named

    def sweep(self, pages):
        """LOST at the text and the tail of every element of the pages: how often it was listed, counted, named."""
        ways = dict.fromkeys(("listed", "counted", "named"), 0)
        for root, titles in pages:
            _, left, named = self.read(root, titles)
            inside = {inner for node in named for inner in node.iter()}
            for node in root.iter():
                self.assertIs(type(node), Element if type(node.tag) is str else ET.Element)
                for place in ("text", "tail"):
                    if place == "text" and node.tag in (ET.Comment, ET.ProcessingInstruction):
                        continue
                    old, empty = stands(node, place), left
                    if (old or "").strip():  # how many are left over without this piece
                        setattr(node, place, None)
                        empty = self.read(root, titles)[1]
                    setattr(node, place, (old or "") + " LOST-HERE")
                    text, now, _ = self.read(root, titles)
                    setattr(node, place, old)
                    whole = "".join(" " if ord(sign) < 32 or 127 <= ord(sign) < 160 else sign for sign in old or "")
                    whole = " ".join(f"{whole} LOST-HERE".split())
                    if whole in text or whole.replace("\\", "\\\\").replace("|", "\\|") in text:
                        way = "listed"
                    elif node in inside and not (place == "tail" and node in named):
                        way = "named"
                    else:
                        way = "counted"
                    what, more = f"{way}: {place} of {str(node.tag)[-20:]}: {str(old)[:40]!r}", int(way == "counted")
                    self.assertEqual(now, empty + more, what)
                    known = place == "text" and old in (STYLE, "style.visibility")  # not counted without LOST
                    if (old or "").strip() and not known:
                        self.assertEqual(left, empty + more, f"before, {what}")
                    ways[way] += 1
        return ways

    def test_no_text_vanishes_wherever_it_stands(self):
        """The acceptance test of the series: every piece of every page is listed, counted or named."""
        pages = self.fixtures()
        with mock.patch.object(pptx_read, "MAX_TOTAL_CHARS", 2 * pptx_read.MAX_TOTAL_CHARS):  # one page is just full
            ways = self.sweep(pages)
        self.assertGreater(min(ways.values()), 100, ways)

    def test_the_sweep_sees_a_reader_that_loses_listed_text(self):
        """Readers that lose a part of an a:t or of a tail in it only when there was text before."""
        real, mark = pptx_read._raw, " LOST-HERE"
        root = page("sld", [title("ab"), shape(para("abc"), para("abcd")), table([cell(para("a|b")), cell(para("ef"))])])
        root.find(f".//{{{A}}}t").append(ET.Comment("c"))
        root.find(f".//{{{A}}}t")[0].tail = "tail"

        def losing(lose, name):
            def raw(node, place="text"):
                text = real(node, place)
                old = text.removesuffix(mark)
                listed = node.tag == f"{{{A}}}t" if name == "text" else node.tag is ET.Comment
                return lose(text, old) if place == name and listed and text != old and old else text

            return raw

        losers = {
            "marker": lambda text, old: old,
            "marker of even length": lambda text, old: text if len(old) % 2 else old,
            "marker of odd length": lambda text, old: old if len(old) % 2 else text,
            "all": lambda text, old: "",
            "text before the marker": lambda text, old: mark,
        }
        self.sweep([(root, ("title",))])
        for name, lose in losers.items():
            for place in ("text", "tail"):
                if (name, place) == ("marker of odd length", "tail"):
                    continue  # the one tail here has four letters
                with self.subTest(name=name, place=place), mock.patch.object(pptx_read, "_raw", losing(lose, place)):
                    with self.assertRaises(AssertionError):
                        self.sweep([(root, ("title",))])


class StaticTests(unittest.TestCase):
    def test_docstring_says_what_reading_may_change(self):
        text = " ".join(pptx_read.__doc__.split())
        self.assertNotIn("The presentation is not changed", text)
        self.assertIn("presentation.slides may rename slide parts in memory", text)

    def test_only_pure_imports(self):
        tree = ast.parse(Path(pptx_read.__file__).read_text(encoding="utf-8"))
        names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        names |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        self.assertEqual(names, {"re", "dataclasses", "itertools"})

    def test_no_container_is_read_by_the_wanted_tag(self):
        source = Path(pptx_read.__file__).read_text(encoding="utf-8")
        self.assertNotIn(".findall(", source)
        self.assertEqual(source.count(".find("), 1)  # the hidden mark, never text
        self.assertEqual(source.count(".iter("), 2)  # the element count and the name of a skipped thing


if __name__ == "__main__":
    unittest.main()
