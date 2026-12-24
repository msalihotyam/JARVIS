"""PPTXREAD1: the slides, titles, bullets and tables of a loaded presentation as numbered text."""

import ast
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
CHART = "http://schemas.openxmlformats.org/drawingml/2006/chart"
SPACES = f'xmlns:a="{A}" xmlns:p="{P}" xmlns:mc="{MC}"'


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
    return frame("http://schemas.openxmlformats.org/drawingml/2006/table", f"<a:tbl><a:tblGrid/>{body}</a:tbl>")


def group(*shapes, extra=""):
    return f"<p:grpSp>{named('GrpSp', 'Group', extra)}<p:grpSpPr/>{''.join(shapes)}</p:grpSp>"


def page(tag, shapes, extra=""):
    tree = f"<p:spTree>{named('GrpSp', '')}<p:grpSpPr/>{''.join(shapes)}</p:spTree>"
    return ET.fromstring(f"<p:{tag} {SPACES} {extra}><p:cSld>{tree}</p:cSld></p:{tag}>")


class Slide:
    """Like the library: asking for a notes page that is not there would make one."""

    def __init__(self, *shapes, notes=None, extra=""):
        self.element = page("sld", shapes, extra)
        self.has_notes_slide = notes is not None
        self._notes = notes

    @property
    def notes_slide(self):
        if self._notes is None:
            raise AssertionError("a notes page would be made")
        return SimpleNamespace(element=page("notes", self._notes))


def deck(*slides):
    return SimpleNamespace(slides=slides)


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
        self.refused(SimpleNamespace(slides=slides), "too_many_slides")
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
        for value in (None, 1, True, "deck.pptx", b"PK", [], {}, object(), deck(None), SimpleNamespace(slides=None)):
            self.refused(value, "bad_input:presentation")

    def test_page_of_another_kind_refused(self):
        slide = Slide(title("T"))
        slide.element = page("sldLayout", [title("T")])
        self.refused(deck(slide), "bad_input:presentation")

    def test_slide_without_shape_tree_refused(self):
        slide = Slide()
        slide.element = ET.fromstring(f"<p:sld {SPACES}><p:cSld/></p:sld>")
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
        self.assertEqual(self.lines(slide), ["slide 1, no title"])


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
        self.assertEqual(list_slides(deck()), Listed(0, ""))

    def test_presentation_is_not_changed(self):
        slide = Slide(title("T"), table([cell(para("a|b"))]), picture())
        before = ET.tostring(slide.element)
        self.lines(slide)
        self.assertEqual(ET.tostring(slide.element), before)


class StaticTests(unittest.TestCase):
    def test_only_pure_imports(self):
        tree = ast.parse(Path(pptx_read.__file__).read_text(encoding="utf-8"))
        names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        names |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        self.assertEqual(names, {"re", "dataclasses", "itertools"})


if __name__ == "__main__":
    unittest.main()
