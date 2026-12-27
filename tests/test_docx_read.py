"""DOCXREAD1: numbered text of a loaded Word document (jarvis/docx_read.py).

The documents are real WordprocessingML parsed with the standard library; python-docx is not needed, the
reader uses only what both element types share.
"""

import ast
import json
import pathlib
import sys
import types
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from jarvis import docx_read
from jarvis.docx_read import (
    BAD_DOCUMENT, LEGEND, READ_FAILED, TOO_COMPLEX, TOO_MUCH_TEXT, Listing, Refused, list_docx)

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
SPACES = (
    f'xmlns:w="{W}" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture" '
    'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
    'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" xmlns:v="urn:schemas-microsoft-com:vml" '
    'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" xmlns:x="urn:x"'
)
STYLES = """
<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>
<w:style w:type="paragraph" w:styleId="KonuBal"><w:name w:val="Title"/><w:basedOn w:val="Normal"/></w:style>
<w:style w:type="paragraph" w:styleId="Balk1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/></w:style>
<w:style w:type="paragraph" w:styleId="Own"><w:name w:val="Own"/><w:pPr><w:outlineLvl w:val="2"/></w:pPr></w:style>
<w:style w:type="paragraph" w:styleId="Child"><w:name w:val="Child"/><w:basedOn w:val="Balk1"/></w:style>
<w:style w:type="paragraph" w:styleId="Item"><w:name w:val="List Bullet"/>
  <w:pPr><w:numPr><w:numId w:val="4"/></w:numPr></w:pPr></w:style>
<w:style w:type="paragraph" w:styleId="A"><w:name w:val="A"/><w:basedOn w:val="B"/></w:style>
<w:style w:type="paragraph" w:styleId="B"><w:name w:val="B"/><w:basedOn w:val="A"/></w:style>
"""
PICTURE = "<w:r><w:drawing><pic:pic/></w:drawing></w:r>"


def xml(tag, inner):
    keep = ET.TreeBuilder(insert_comments=True, insert_pis=True)
    return ET.fromstring(f"<w:{tag} {SPACES}>{inner}</w:{tag}>", ET.XMLParser(target=keep))


def document(inner, styles=STYLES):
    return types.SimpleNamespace(element=types.SimpleNamespace(body=xml("body", inner)),
                                 styles=types.SimpleNamespace(element=xml("styles", styles)))


def run(text):
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def para(text="", style=None, props=""):
    style = f'<w:pStyle w:val="{style}"/>' if style else ""
    return f"<w:p><w:pPr>{style}{props}</w:pPr>{run(text) if text else ''}</w:p>"


def cell(inner, props=""):
    return f"<w:tc><w:tcPr>{props}</w:tcPr>{inner}</w:tc>"


def table(*rows):
    return "<w:tbl><w:tblPr/><w:tblGrid/>" + "".join(f"<w:tr>{''.join(row)}</w:tr>" for row in rows) + "</w:tbl>"


def forms(choice, fallback, ahead=""):
    return (f"<mc:AlternateContent>{ahead}<mc:Choice>{choice}</mc:Choice>"
            f"<mc:Fallback>{fallback}</mc:Fallback></mc:AlternateContent>")


class Base(unittest.TestCase):
    def read(self, inner):
        result = list_docx(document(inner))
        self.assertIs(type(result), Listing, result)
        return result

    def lines(self, inner):
        legend, *lines = self.read(inner).text.split("\n")
        self.assertEqual(legend, LEGEND)
        return lines


class RefusalTests(Base):
    def test_too_much_text_refused(self):
        for inner in ("", para("abc") + para("def"), f"<w:p><w:ins>{run('a')}</w:ins>{PICTURE}</w:p>"):
            size = len(self.read(inner).text)
            with mock.patch.object(docx_read, "MAX_CHARS", size):
                self.assertIs(type(list_docx(document(inner))), Listing)
            with mock.patch.object(docx_read, "MAX_CHARS", size - 1):
                self.assertEqual(list_docx(document(inner)), Refused(TOO_MUCH_TEXT))

    def test_too_much_text_refused_at_the_real_cap(self):
        room = docx_read.MAX_CHARS - len(LEGEND + "\n[1] paragraph: ")
        self.assertEqual(len(self.read(para("x" * room)).text), docx_read.MAX_CHARS)
        self.assertEqual(list_docx(document(para("x" * (room + 1)))), Refused(TOO_MUCH_TEXT))
        big = table(*[[cell(para("y" * 1000))]] * 501)
        with mock.patch.object(docx_read, "_survey") as survey:  # refused while reading, not after all is read
            self.assertEqual(list_docx(document(big)), Refused(TOO_MUCH_TEXT))
        survey.assert_not_called()

    def test_too_many_looks_refused_wherever_they_go(self):
        many = "<w:bookmarkEnd/>" * 300
        for inner in (many, f"<w:p>{many}</w:p>", f"<w:p><w:r>{forms(many, run('a'))}</w:r></w:p>",
                      f"<w:p><w:r><w:drawing>{many}</w:drawing></w:r></w:p>", f"<w:p><w:r><w:t>a{many}</w:t></w:r></w:p>",
                      f"<w:p><w:pPr>{many}</w:pPr></w:p>", f"<w:sectPr>{many}</w:sectPr>", table([cell(many)])):
            with mock.patch.object(docx_read, "MAX_VISITS", 299):
                self.assertEqual(list_docx(document(inner)), Refused(TOO_COMPLEX), inner[:80])
            with mock.patch.object(docx_read, "MAX_VISITS", 300 * 6):
                self.assertIs(type(list_docx(document(inner))), Listing, inner[:80])

    def test_looks_are_counted_for_one_call(self):
        walks = []
        make = docx_read._Walk
        with mock.patch.object(docx_read, "_Walk", side_effect=lambda: walks.append(make()) or walks[-1]):
            self.read(table([cell(para("a"))]) + f"<w:p>{forms(run('b'), run('c'))}</w:p>")
        needed = walks[0].visits
        inner = table([cell(para("a"))]) + f"<w:p>{forms(run('b'), run('c'))}</w:p>"
        with mock.patch.object(docx_read, "MAX_VISITS", needed):
            for _ in range(2):  # the second call starts at nothing again
                self.assertIs(type(list_docx(document(inner))), Listing)
        with mock.patch.object(docx_read, "MAX_VISITS", needed - 1):
            self.assertEqual(list_docx(document(inner)), Refused(TOO_COMPLEX))

    def test_too_many_looks_refused_at_the_real_cap(self):
        self.assertEqual(docx_read.MAX_VISITS, 400_000)
        body = xml("body", "<w:p/>")
        body.extend([body[0]] * 400_000)
        doc = types.SimpleNamespace(element=types.SimpleNamespace(body=body), styles=document("").styles)
        self.assertEqual(list_docx(doc), Refused(TOO_COMPLEX))

    def test_not_a_document_refused(self):
        strict = types.SimpleNamespace(element=types.SimpleNamespace(
            body=ET.fromstring('<w:body xmlns:w="http://purl.oclc.org/ooxml/wordprocessingml/main"/>')))
        for value in (None, 7, "C:/a.docx", b"PK", {}, [], types.SimpleNamespace(element=None), strict):
            self.assertEqual(list_docx(value), Refused(BAD_DOCUMENT), repr(value)[:80])

    def test_broken_object_refused_not_raised(self):
        class Hostile:
            @property
            def element(self):
                raise ValueError("x")

        no_styles = document(para("a"))
        del no_styles.styles
        for value in (Hostile(), no_styles):
            self.assertEqual(list_docx(value), Refused(READ_FAILED))

    def test_too_deep_refused_not_raised(self):
        body = xml("body", "")
        inner = body
        for _ in range(5000):
            inner = ET.SubElement(inner, f"{{{W}}}sdt")
        doc = types.SimpleNamespace(element=types.SimpleNamespace(body=body), styles=document("").styles)
        self.assertEqual(list_docx(doc), Refused(READ_FAILED))

    def test_nesting_refused_one_step_over_the_cap(self):
        def nested(depth):
            return document("<w:sdt>" * depth + para("K") + "</w:sdt>" * depth)

        with mock.patch.object(docx_read, "MAX_NESTING", 20):  # the body is the first of them
            self.assertEqual(list_docx(nested(19)).text, LEGEND + "\n[1] paragraph: K")
            self.assertEqual(list_docx(nested(20)), Refused(READ_FAILED))

    def test_deep_nesting_ends_in_bounded_time(self):
        """Counted in Python calls, not in seconds: a child costs the same however deep it stands."""
        def calls(opening, closing, depth, children):
            parent = xml("p", opening * depth + "<w:bookmarkEnd/>" * children + closing * depth)
            walk = docx_read._Walk()
            walk.decide(parent)
            count = 0

            def count_calls(_frame, event, _arg):
                nonlocal count
                count += event == "call"  # a generator that is resumed is one too

            outer = sys.getprofile()
            sys.setprofile(count_calls)
            try:
                found = sum(1 for _ in walk.children(parent, loose=True))
            finally:
                sys.setprofile(outer)
            self.assertEqual(found, children)
            return count

        for opening, closing in (("<w:sdt>", "</w:sdt>"),
                                 ("<mc:AlternateContent><mc:Choice>", "</mc:Choice></mc:AlternateContent>")):
            each = [calls(opening, closing, depth, 600) - calls(opening, closing, depth, 100) for depth in (1, 100)]
            self.assertLessEqual(each[1], each[0] + 50, opening)


class NamedTests(Base):
    def test_tracked_changes_named_and_marked(self):
        result = self.read("<w:p>" + run("a ") + f'<w:ins w:id="1">{run("new")}</w:ins>'
                           '<w:del w:id="2"><w:r><w:delText>old</w:delText></w:r></w:del></w:p>')
        self.assertEqual(result.text.split("\n"), [
            LEGEND, "! tracked changes: 2 (inserted and deleted text is marked in place)",
            "[1] paragraph: a [inserted: new][deleted: old]"])
        self.assertEqual(result.notes, (("tracked changes", 2),))

    def test_moved_text_marked(self):
        self.assertEqual(self.lines(f"<w:p><w:moveFrom>{run('x')}</w:moveFrom><w:moveTo>{run('x')}</w:moveTo></w:p>")[1:],
                         ["[1] paragraph: [deleted: x][inserted: x]"])

    def test_conflicting_changes_named_and_marked(self):
        inner = (f"<w:p><w14:conflictIns>{run('new')}</w14:conflictIns><w14:conflictDel><w:r><w:delText>old</w:delText>"
                 "</w:r></w14:conflictDel></w:p>")
        self.assertEqual(self.lines(inner)[1:], ["[1] paragraph: [inserted: new][deleted: old]"])
        self.assertEqual(self.read(inner).notes, (("tracked changes", 2),))
        for name, word in (("Ins", "inserted"), ("Del", "deleted")):
            row = f"<w:tbl><w:tr><w:trPr><w14:conflict{name}/></w:trPr>{cell(para('a'))}</w:tr></w:tbl>"
            self.assertEqual(self.lines(row)[-1], f'  row 1 ({word}): ["a"]')

    def test_tracked_format_mark_and_row_named(self):
        for inner in (para("a", props="<w:pPrChange/>"), para("a", props="<w:rPr><w:del/></w:rPr>"),
                      "<w:p><w:r><w:rPr><w:rPrChange/></w:rPr><w:t>a</w:t></w:r></w:p>"):
            self.assertEqual(self.read(inner).notes, (("tracked changes", 1),), inner)
        row = "<w:tbl><w:tr><w:trPr><w:{}/></w:trPr>" + cell(para("a")) + "</w:tr></w:tbl>"
        self.assertEqual(self.lines(row.format("ins"))[-1], '  row 1 (inserted): ["a"]')
        self.assertEqual(self.lines(row.format("del"))[-1], '  row 1 (deleted): ["a"]')

    def test_comments_named_once_per_comment(self):
        inner = ('<w:p><w:commentRangeStart w:id="0"/>' + run("a") + '<w:commentRangeEnd w:id="0"/><w:r>'
                 '<w:commentReference w:id="0"/></w:r><w:r><w:commentReference w:id="1"/></w:r></w:p>')
        self.assertEqual(self.lines(inner), ["! comments: 2 (their text is not listed)", "[1] paragraph: a"])

    def test_pictures_named_as_skipped(self):
        vml = "<w:r><w:pict><v:shape><v:imagedata/></v:shape></w:pict></w:r>"
        self.assertEqual(self.lines(f"<w:p>{run('see ')}{PICTURE}</w:p><w:p>{vml}</w:p>"), [
            "! skipped: picture 2", "[1] paragraph: see [picture skipped]", "[2] paragraph: [picture skipped]"])

    def test_every_picture_and_text_box_counted(self):
        box = "<w:txbxContent>{}</w:txbxContent>".format
        for inner, notes in (
            ("<w:drawing><x:g><pic:pic/><pic:pic/></x:g></w:drawing>", (("picture", 2),)),
            ("<w:pict><v:imagedata/><v:imagedata/><v:imagedata/></w:pict>", (("picture", 3),)),
            ("<w:drawing><c:chart/><c:chart/></w:drawing>", (("chart", 2),)),
            (f"<w:drawing>{box('')}{box('')}<pic:pic/></w:drawing>", (("picture", 1), ("text box", 2))),
            (f"<w:drawing>{box(para() + f'<w:p>{PICTURE}</w:p>')}</w:drawing>", (("picture", 1), ("text box", 1))),
            ("<w:drawing>" + forms("<x:g><pic:pic/><pic:pic/></x:g>", "<pic:pic/>") + "</w:drawing>", (("picture", 2),)),
        ):
            self.assertEqual(self.read(f"<w:p><w:r>{inner}</w:r></w:p>").notes, notes, inner)
        drawing = "<w:p><w:r><w:drawing>" + forms("<pic:pic/>", "<w:t>a</w:t>") + "</w:drawing></w:r></w:p>"
        self.assertEqual(self.read(drawing).notes, (("picture", 1),))

    def test_survey_counts_only_the_form_that_is_read(self):
        text = f'<w:p><w:ins>{run("a")}</w:ins><w:r><w:commentReference w:id="{{}}"/></w:r></w:p>'.format
        box = "<w:{0}><w:txbxContent>{1}</w:txbxContent></w:{0}>".format
        for inner in (f"<w:p><w:r>{forms(box('drawing', text(1)), box('pict', text(2)))}</w:r></w:p>",
                      f"<w:p><w:r><w:drawing>{forms(box('x', text(1)), box('x', text(2)))}</w:drawing></w:r></w:p>"):
            self.assertEqual(self.read(inner).notes, (("tracked changes", 1), ("comments", 2), ("text box", 1)), inner)
        self.assertEqual(self.read(forms(text(1), text(2) * 2)).notes, (("tracked changes", 1), ("comments", 2)))
        self.assertEqual(self.read(forms("<x:new/>", text(2) * 2)).notes, (("tracked changes", 2), ("comments", 1)))

    def test_form_with_known_content_is_read(self):
        for inner in (
            f"<w:p>{forms(run('a'), run('b'))}</w:p>",
            f"<w:p>{forms(run('a'), run('b'), ahead='<!-- c --><x:new>' + run('c') + '</x:new>')}</w:p>",
            f"<w:p>{forms('<w:hyperlink>' + run('a') + '</w:hyperlink>', run('b'))}</w:p>",
            f"<w:p>{forms(forms(run('a'), run('b')), run('c'))}</w:p>",
            f"<w:p>{forms('<x:new/>', run('a'))}</w:p>",
            f"<w:p>{forms('<x:new>' + run('b') + '</x:new>', run('a'))}</w:p>",
            f"<w:p><w:r>{forms('<!-- c --><w:rPr/>', '<w:t>a</w:t>')}</w:r></w:p>",
            forms("", para("a")),
            f"<w:p>{forms('<x:new/></mc:Choice><mc:Choice>' + run('a'), run('b'))}</w:p>",
        ):
            self.assertEqual(self.lines(inner), ["[1] paragraph: a"], inner)
        for inner in (forms("", ""), forms("<x:new/>", "<x:old/>"), "<mc:AlternateContent/>"):
            self.assertEqual(self.lines(f"<w:p>{inner}</w:p>"),
                             ["! skipped: other content 1", "[1] paragraph: [other content skipped]"], inner)

    def test_form_with_only_marks_is_counted_and_hides_no_text(self):
        reference = '<w:commentReference w:id="1"/>'
        for inner, notes in (
            (para("a", props=forms("<w:pPrChange/>", "")), (("tracked changes", 1),)),
            (f"<w:p><w:r><w:rPr>{forms('<w:rPrChange/>', '')}</w:rPr><w:t>a</w:t></w:r></w:p>", (("tracked changes", 1),)),
            (f"<w:p><w:r>{forms(reference, reference)}<w:t>a</w:t></w:r></w:p>", (("comments", 1),)),
            (f"<w:p>{forms('<w:bookmarkStart/>', '')}{run('a')}</w:p>", ()),
            (para("a") + f"<w:sectPr>{forms('<w:headerReference/>', '')}</w:sectPr>", (("headers and footers", 1),)),
            (f"<w:p><w:r>{forms(reference, '<w:t>a</w:t>')}</w:r></w:p>", (("comments", 1),)),
        ):
            result = self.read(inner)
            self.assertEqual((result.text.split("\n")[-1], result.notes), ("[1] paragraph: a", notes), inner)
        merged = table([cell(para("a"), forms("<w:gridSpan/>", ""))])
        self.assertEqual(self.read(merged).notes, (("merged cell marks", 1),))

    def test_comment_counted_in_the_form_that_is_not_read(self):
        mark = '<w:r><w:rPr><w:rStyle/></w:rPr><w:commentReference w:id="1"/></w:r>'
        start = '<w:commentRangeStart w:id="1"/>'
        for inner in (
            f"<w:p>{forms(start, run('a'))}</w:p>",
            f"<w:p>{forms(mark, run('a'))}</w:p>",  # the form Word gives a comment mark: in a run of its own
            f"<w:p>{forms(run('a'), run('b') + mark)}</w:p>",
            f"<w:p>{forms(run('a'), forms(mark, '<x:new/>'))}</w:p>",
            f"<w:p>{forms('<w:ins>' + mark + '</w:ins>', run('a'))}</w:p>",
            forms(f"<w:p>{start}{mark}</w:p>", para("a")),
            forms(f'<w:p><w:pPr><w:tabs><w:tab w:val="left"/></w:tabs></w:pPr>{mark}</w:p>', para("a")),  # no tab character
            f"<w:p>{start}{forms('<w:r/>' + mark, run('a'))}</w:p>",
        ):
            self.assertEqual(self.lines(inner), ["! comments: 1 (their text is not listed)", "[1] paragraph: a"], inner)
        self.assertEqual(self.lines(f"<w:p>{forms('<w:r><w:commentRangeEnd/></w:r>', run('a'))}</w:p>"),
                         ["[1] paragraph: a"])
        self.assertEqual(self.lines(f"<w:p>{forms('<w:r/>', run('a'))}</w:p>"), ["[1] empty paragraph"])  # no comment mark
        for inner, line in (  # beside anything to show, or with nothing to show in the other form, Choice stays
            (f"<w:p>{forms(mark + run('a'), run('b'))}</w:p>", "[1] paragraph: a"),
            (f"<w:p>{forms(mark + PICTURE, run('b'))}</w:p>", "[1] paragraph: [picture skipped]"),
            (forms(f"<w:tbl><w:tr>{cell('<w:p>' + mark + '</w:p>')}</w:tr></w:tbl>", para("b")), '  row 1: [""]'),
            (f"<w:p>{forms(mark, '<w:r/>')}</w:p>", "[1] empty paragraph"),
        ):
            result = self.read(inner)
            self.assertEqual((result.text.split("\n")[-1], result.notes[0]), (line, ("comments", 1)), inner)

    def test_deleted_text_outside_a_deletion_marked(self):
        text = "<w:r><w:delText>{}</w:delText></w:r>".format
        for inner, listed in (
            (text("APPROVED"), "[deleted: APPROVED]"),
            (f"<w:ins>{text('x')}</w:ins>", "[inserted: [deleted: x]]"),
            (f"<w:del>{text('x')}</w:del>{text('y')}", "[deleted: x][deleted: y]"),
            (f"<w:del><w:ins>{text('x')}</w:ins>{text('y')}</w:del>", "[deleted: [inserted: x]y]"),
            (f"<w:moveFrom>{text('x')}</w:moveFrom>", "[deleted: x]"),
            (run("a") + text("") + text("]"), r"a[deleted: \]]"),
        ):
            self.assertEqual(self.lines(f"<w:p>{inner}</w:p>")[-1], f"[1] paragraph: {listed}", inner)
        self.assertEqual(self.lines(table([cell(f"<w:p>{text('x')}</w:p>")]))[-1], '  row 1: ["[deleted: x]"]')

    def test_properties_read_through_the_form_choice(self):
        row = "<w:tbl><w:tr>{}" + cell(para("a")) + "</w:tr></w:tbl>"
        gone = "<w:trPr><w:del/></w:trPr>"
        for props in (forms(gone, ""), forms("<x:new/>", gone), forms(forms(gone, ""), "<w:trPr/>")):
            result = self.read(row.format(props))
            self.assertEqual(result.text.split("\n")[-1], '  row 1 (deleted): ["a"]', props)
            self.assertEqual(result.notes, (("tracked changes", 1),), props)
        self.assertEqual(self.lines(row.format(forms(gone.replace("del", "ins"), gone)))[-1], '  row 1 (inserted): ["a"]')
        level, number = '<w:ilvl w:val="1"/>', '<w:numId w:val="3"/>'
        numbering = f"<w:numPr>{level}{number}</w:numPr>"
        for inner, kind in (
            (para("a", props=forms(numbering, "")), "list item 2"),
            (para("a", props=forms("<x:new/>", numbering)), "list item 2"),
            (para("a", props=f"<w:numPr>{forms(level, '')}{forms(number, '')}</w:numPr>"), "list item 2"),
            (f"<w:p>{forms(f'<w:pPr>{numbering}</w:pPr>', '')}{run('a')}</w:p>", "list item 2"),
            (para("a", "Item", forms('<w:numPr><w:numId w:val="0"/></w:numPr>', numbering)), "paragraph"),
            (para("a", props=forms('<w:pStyle w:val="Balk1"/>', "")), "heading 1"),
            (para("a", props=forms('<w:outlineLvl w:val="1"/>', "")), "heading 2"),
            (para("a", props=f"<w:pPrChange><w:pPr>{numbering}</w:pPr></w:pPrChange>"), "paragraph"),
        ):
            self.assertEqual(self.lines(inner)[-1], f"[1] {kind}: a", inner)
        style = '<w:style w:type="paragraph" w:styleId="Own">' + forms(f"<w:pPr>{numbering}</w:pPr>", "") + "</w:style>"
        self.assertEqual(list_docx(document(para("a", "Own"), style)).text.split("\n")[-1], "[1] list item 2: a")

    def test_form_order_and_nested_forms(self):
        behind = f"<mc:Fallback>{run('b')}</mc:Fallback><mc:Choice>{run('a')}</mc:Choice>"
        nested = "<x:new/>"
        for _ in range(12):
            nested = forms(nested, "<x:old/>")
        for inner in (f"<mc:AlternateContent>{behind}</mc:AlternateContent>", forms(nested, run("a"))):
            self.assertEqual(self.lines(f"<w:p>{inner}</w:p>"), ["[1] paragraph: a"], inner)

    def test_nested_forms_are_decided_by_what_they_list(self):
        mark = "[other content skipped]"
        for depth in (1, 4, 5, 6, 12):
            for core, listed in (("<x:new/>", "K"), ("<w:r/>", ""), ("<x:new/><w:r/>", "K"), (run("a"), "a"),
                                 ("<w:r><w:ruby><w:rt/></w:ruby></w:r>", "K"), (f"<w:ins>{run('a')}</w:ins>", "[inserted: a]")):
                nested = core
                for _ in range(depth):
                    nested = forms(nested, "")
                lines = self.lines(f"<w:p>{run('z')}{forms(nested, run('K'))}</w:p>")
                self.assertEqual(lines[-1], f"[1] paragraph: z{listed}", (depth, core))
                lines = self.lines(f"<w:p>{run('z')}{forms(nested, '')}</w:p>")
                self.assertEqual(lines[-1], f"[1] paragraph: z{listed.replace('K', mark)}", (depth, core))

    def test_row_with_several_marks_names_each_once(self):
        row = "<w:tbl><w:tr><w:trPr>{}</w:trPr>" + cell(para("a")) + "</w:tr></w:tbl>"
        for marks, words in (("<w:del/><w:ins/><w14:conflictIns/>", "(inserted) (deleted)"),
                             (forms("<w:del/>", ""), "(deleted)")):
            self.assertEqual(self.lines(row.format(marks))[-1], f'  row 1 {words}: ["a"]')

    def test_middle_reading_pass_needed(self):
        for mark in ("<w:proofErr/>", "<w:bookmarkStart/>"):  # known but passed over; the text sits in an unknown element
            inner = f"<w:p>{forms(mark, '<w:foo>' + run('TXT') + '</w:foo>')}</w:p>"
            self.assertEqual(self.lines(inner), ["! skipped: other content 1", "[1] paragraph: [other content skipped]"])

    def test_emoji_read_from_its_fallback(self):
        emoji = forms('<x:symEx x:font="Segoe UI Emoji" x:char="1F60A"/>', "<w:t>\U0001f60a</w:t>")
        self.assertEqual(self.lines(f"<w:p>{run('a ')}<w:r>{emoji}</w:r></w:p>"), ["[1] paragraph: a \U0001f60a"])

    def test_ruby_base_text_kept(self):
        ruby = "<w:ruby><w:rubyPr/><w:rt>{}</w:rt>{}</w:ruby>".format
        base = "<w:rubyBase>{}</w:rubyBase>".format
        gone = "<w:r><w:delText>old</w:delText></w:r>"
        for inner, listed in (
            (ruby(run("kan"), base(run("[K]"))), r"\[K\][other content skipped]"),
            (ruby(run("kan"), base(run("K") + f"<w:del>{gone}</w:del>")), "K[deleted: old][other content skipped]"),
            (ruby(run("kan"), forms(base(run("K")), "")), "K[other content skipped]"),
            (forms(ruby(run("kan"), base(run("K"))), "<w:t>b</w:t>"), "K[other content skipped]"),
            (ruby(run("kan"), ""), "[other content skipped]"),
        ):
            result = self.read(f"<w:p>{run('a')}<w:r>{inner}</w:r>{run('z')}</w:p>")
            self.assertEqual(result.text.split("\n")[-1], f"[1] paragraph: a{listed}z", inner)
            self.assertEqual(result.notes[-1], ("other content", 1), inner)

    def test_ruby_marked_only_when_something_is_left_out(self):
        base = "<w:rubyBase>{}</w:rubyBase>".format
        reading, mark = f"<w:rt>{run('kan')}</w:rt>", "[other content skipped]"
        for inner, listed in (
            (base(run("K")), "K"),
            ("<w:rubyPr/><w:bookmarkStart/>" + base(run("K")), "K"),
            (base(run("K")) + base(run("L")), "KL"),
            (reading + base(run("K")) + base(run("L")), "KL" + mark),
            (reading + forms(base(run("K")), "") + base(run("L")), "KL" + mark),
            (base(run("K")) + "<w:new/>", "K" + mark),
            (forms(reading, "") + base(run("K")), "K" + mark),
            (base(""), ""),
        ):
            result = self.read(f"<w:p>{run('a')}<w:r><w:ruby>{inner}</w:ruby></w:r>{run('z')}</w:p>")
            self.assertEqual(result.text.split("\n")[-1], f"[1] paragraph: a{listed}z", inner)
            self.assertEqual(result.notes, (("other content", 1),) if mark in listed else (), inner)

    def test_ruby_without_base_text_hides_no_other_form(self):
        ruby = ("<w:ruby><w:rt>" + run("kan") + "</w:rt>{}</w:ruby>").format
        base = "<w:rubyBase>{}</w:rubyBase>".format
        mark = "[other content skipped]"
        for choice, fallback, listed in (
            (ruby(""), "<w:t>K</w:t>", "K"),
            ("<w:ruby/>", "<w:t>K</w:t>", "K"),
            (ruby(base("")), "<w:t>K</w:t>", "K"),
            (ruby(base("<w:r/>")), "<w:t>K</w:t>", "K"),
            (ruby(base("<x:new>" + run("L") + "</x:new>")), "<w:t>K</w:t>", "K"),
            (f"<w:smartTag>{ruby('')}</w:smartTag>", "<w:t>K</w:t>", "K"),
            (forms(ruby(""), ""), "<w:t>K</w:t>", "K"),
            (f"<w:ruby><w:rt>{PICTURE}</w:rt></w:ruby>", "<w:t>K</w:t>", "K"),
            (ruby(""), ruby(base(run("K"))), "K" + mark),
            (ruby(""), "", mark),  # nothing better: named, not silent
            (ruby(base(run("L"))), "<w:t>K</w:t>", "L" + mark),
            (ruby(base(f"<w:ins>{run('L')}</w:ins>")), "<w:t>K</w:t>", f"[inserted: L]{mark}"),
            (ruby(base("<w:r><w:br/></w:r>")), "<w:t>K</w:t>", None),
        ):
            result = self.read(f"<w:p>{run('a')}<w:r>{forms(choice, fallback)}</w:r>{run('z')}</w:p>")
            lines = result.text.split("\n")
            if listed is None:  # a line break is content too
                self.assertEqual(lines[-2:], ["[1] paragraph: a", f"  | {mark}z"])
                continue
            self.assertEqual(lines[-1], f"[1] paragraph: a{listed}z", choice)
            self.assertEqual(dict(result.notes).get("other content", 0), listed.count(mark), choice)

    def test_form_shows_what_the_reader_lists(self):
        """The choice of a form asks the reader itself: content exactly when the form alone has something listed."""
        ruby = ("<w:ruby><w:rt>" + run("kan") + "</w:rt>{}</w:ruby>").format
        base = "<w:rubyBase>{}</w:rubyBase>".format
        mark = "[other content skipped]"
        for choice, content in (
            (ruby("<w:t>x</w:t>"), False),
            (ruby(run("x")), False),
            (ruby("<w:br/>"), False),
            (ruby("<w:r><w:br/></w:r>"), False),
            (ruby(f"<w:ins>{run('x')}</w:ins>"), False),
            (ruby(f"<w:hyperlink>{run('x')}</w:hyperlink>"), False),
            (ruby(base("") + run("x")), False),
            (ruby(f"<w:r>{base(run('x'))}</w:r>"), False),
            (ruby(base(base(run("x")))), False),
            (ruby(base(f"<w:r>{ruby(run('x'))}</w:r>")), False),
            # not named by the finding
            (ruby(f"<w:fldSimple>{run('x')}</w:fldSimple>"), False),
            (ruby("<w:r><w:delText>x</w:delText></w:r>"), False),
            (ruby("<w:r><w:tab/></w:r>"), False),
            (ruby(PICTURE), False),
            (ruby(table([cell(para("x"))])), False),
            (ruby(forms(run("x"), "")), False),
            (ruby(base("<w:r><w:t/></w:r>")), False),
            (f"<x:new>{ruby(base(run('x')))}</x:new>", False),
            (f"<x:new>{ruby(PICTURE)}</x:new>", False),
            (f"<w:ins><w:r>{ruby(run('x'))}</w:r></w:ins>", False),
            (f"<w:ruby>{base('')}</w:ruby>", False),  # no reading either: not even a mark
            (f"<w:ins><w:r><w:ruby>{base('<w:r/>')}</w:ruby></w:r></w:ins>", False),
            # with a base that is listed
            (ruby(base(run("x"))), True),
            (ruby(run("y") + base(run("x"))), True),
            (ruby(base("<w:r><w:br/></w:r>")), True),
            (ruby(base(f"<w:hyperlink>{run('x')}</w:hyperlink>")), True),
            (ruby(base(f"<w:r>{ruby(base(run('x')))}</w:r>")), True),
            (ruby(base(PICTURE)), True),
            (ruby(f"<w:smartTag>{base(run('x'))}</w:smartTag>"), True),
            (ruby(base('<w:r><w:footnoteReference w:id="2"/></w:r>')), True),
            ("<w:r><w:delText>x</w:delText></w:r>", True),
            ("<w:r><w:t><!--c-->x</w:t></w:r>", True),  # text after an XML comment
            ("<w:del><w:r><w:delText>x</w:delText></w:r></w:del>", True),
        ):
            form = xml("r", choice)
            walk = docx_read._Walk()
            walk.decide(form)
            alone = docx_read._Reader(walk, None).inline(form).replace(mark, "").replace("[inserted: ]", "")
            self.assertEqual((walk.ask(form, "inline") == 2, alone != ""), (content, content), choice)
            result = self.read(f"<w:p>{run('a')}{forms(choice, run('K'))}{run('z')}</w:p>")
            self.assertEqual("[1] paragraph: aKz" in result.text, not content, choice)

    def test_other_content_steps_back_for_a_run_and_hides_comment_marks(self):
        ruby = "<w:r><w:ruby><w:rt/></w:ruby></w:r>"
        comment = '<w:r><w:commentReference w:id="1"/></w:r>'
        for choice, fallback, listed in (
            (ruby, run("K"), "aK"),
            ('<w:r><x:symEx x:char="1F60A"/></w:r>', run("K"), "aK"),
            (comment, ruby, "a[other content skipped]"),
            (ruby, comment, "a[other content skipped]"),
            ("<w:r/>", run("K"), "a"),  # an empty run is the form to read: Word says there is nothing here
            ("<w:r><w:t/></w:r>", run("K"), "a"),
        ):
            lines = self.lines(f"<w:p>{run('a')}{forms(choice, fallback)}</w:p>")
            self.assertEqual(lines[-1], f"[1] paragraph: {listed}", choice)

    def test_forms_nested_far_do_not_multiply_the_work(self):
        """Counted in readers made: one for each form (and w:ruby) asked, however the forms are nested."""
        for wrap in ("{}", "<w:r>{}</w:r>", "<w:r><w:ruby><w:rubyBase>{}</w:rubyBase></w:ruby></w:r>",
                     "<w:r><w:ruby><w:rt>{}</w:rt></w:ruby></w:r>", "<w:tabs>{}</w:tabs>", "<w:pPr>{}</w:pPr>",
                     "<w:rPr>{}</w:rPr>", "<w:t>{}</w:t>", "<w:ins>{}</w:ins>", "<w:sdt><w:sdtContent>{}</w:sdtContent></w:sdt>",
                     "<w:r><w:drawing>{}</w:drawing></w:r>", "<w:r><w:pict><w:txbxContent>{}</w:txbxContent></w:pict></w:r>",
                     "<x:new>{}</x:new>", "<w:tbl><w:tr><w:tc>{}</w:tc></w:tr></w:tbl>", "<w:p>{}</w:p>",
                     "<w:rubyBase><w:r><w:ruby>{}</w:ruby></w:r></w:rubyBase>"):
            made, visits = [], []
            for depth in (10, 30):
                inner = run("K") + f"<w:rubyBase>{run('K')}</w:rubyBase>"
                for _ in range(depth):
                    inner = forms(wrap.format(inner), "<w:r/>")
                with mock.patch.object(docx_read, "_Reader", side_effect=docx_read._Reader) as readers:
                    self.read(f"<w:p>{inner}</w:p>")
                made.append(readers.call_count)
                walk = docx_read._Walk()
                walk.decide(xml("p", inner))
                visits.append(walk.visits)
            self.assertLess(made[1], 4 * made[0], wrap)  # three times as deep: about three times the work
            self.assertLess(visits[1], 4 * visits[0], wrap)

    def test_form_in_a_ruby_is_read_as_the_ruby_reads_it(self):
        base = "<w:rubyBase>{}</w:rubyBase>".format
        for choice, listed in (
            ("<x:new/>", "K"),
            ("<w:new/>", "K"),
            (run("x"), "K"),  # text beside the base is only marked
            ("<w:t>x</w:t>", "K"),
            (base("<x:new/>"), "K"),
            (base("<w:ruby/>"), "K"),
            (f"<w:smartTag>{run('x')}</w:smartTag>", "K"),
            (forms("<x:new/>", ""), "K"),
            ("<w:drawing><pic:pic/></w:drawing>", "K"),  # the ruby names it only as other content
            (base(run("L")), "L"),
            (f"<w:smartTag>{base(run('L'))}</w:smartTag>", "L"),
            (forms(base(run("L")), ""), "L"),
        ):
            for ruby in (forms(choice, base(run("K"))), f"<w:sdt>{forms(choice, base(run('K')))}</w:sdt>"):
                lines = self.lines(f"<w:p>{run('a')}<w:r><w:ruby>{ruby}</w:ruby></w:r>{run('z')}</w:p>")
                self.assertEqual(lines, [f"[1] paragraph: a{listed}z"], ruby)

    def test_form_is_read_as_the_place_it_stands_in(self):
        paragraph, row = "<w:p>{}</w:p>".format, "<w:tr>{}</w:tr>".format
        tbl = "<w:tbl>{}</w:tbl>".format
        k, x, grid = run("K"), run("x"), table([cell(para("x"))])
        for place, bad, good, listed in (
            (paragraph, (para("x"), grid, "<pic:pic/>", cell(para("x")), f"<w:rubyBase>{x}</w:rubyBase>",
                         "<w:txbxContent/>", forms(para("x"), "")), k, ["[1] paragraph: K"]),
            (lambda form: paragraph(f"<w:r>{form}</w:r>"), (para("x"), grid, "<c:chart/>"), "<w:t>K</w:t>", ["[1] paragraph: K"]),
            (lambda form: paragraph(f"<w:ins>{form}</w:ins>"), (para("x"),), k, ["[1] paragraph: [inserted: K]"]),
            (str, (x, "<w:t>x</w:t>", PICTURE, f"<w:ins>{x}</w:ins>", cell(para("x")), forms(x, "")), para("K"),
             ["[1] paragraph: K"]),
            (lambda form: tbl(row(f"<w:tc>{form}</w:tc>")), (x, "<w:tr/>", "<w:br/>"), para("K"), ['  row 1: ["K"]']),
            (lambda form: tbl(row(form)), (para("x"), x, grid), cell(para("K")), ['  row 1: ["K"]']),
            (tbl, (para("x"), cell(para("x")), x), row(cell(para("K"))), ['  row 1: ["K"]']),
            (lambda form: paragraph(f"<w:r><w:drawing>{form}</w:drawing></w:r>"), (x, para("x"), grid, "<w:t>x</w:t>"),
             "<pic:pic/>", ["[1] paragraph: [picture skipped]"]),
        ):
            for choice in bad:
                lines = self.lines(place(forms(choice, good)))
                self.assertEqual(lines[-1:], listed, choice)
                self.assertNotIn("other content", "".join(lines), choice)

    def test_text_directly_in_a_ruby_marked(self):
        base = f"<w:rubyBase>{run('K')}</w:rubyBase>"
        mark = "[other content skipped]"
        for inner, listed in (
            ("TXT", mark),
            ("TXT" + base, "K" + mark),
            (base + "TXT", "K" + mark),
            (f"<w:rubyPr/>TXT{base}", "K" + mark),
            (f"<!--c-->TXT{base}", "K" + mark),
            (f"<w:smartTag>TXT{base}</w:smartTag>", "K" + mark),
            (f"<w:smartTag>{base}</w:smartTag>TXT", "K" + mark),
            (forms("TXT" + base, ""), "K" + mark),
            (forms(base, "") + "TXT", "K" + mark),
            (f"A{base}B<w:rt>{run('kan')}</w:rt>C", "K" + mark),  # one mark for all of it
            (f" \n<w:rubyPr/>\t{base}\n ", "K"),
        ):
            result = self.read(f"<w:p>{run('a')}<w:r><w:ruby>{inner}</w:ruby></w:r>{run('z')}</w:p>")
            self.assertEqual(result.text.split("\n")[-1], f"[1] paragraph: a{listed}z", inner)
            self.assertEqual(result.notes, (("other content", 1),) if mark in listed else (), inner)

    def test_comment_mark_in_a_ruby_reading_steps_back(self):
        for reading in ("", run("kan")):
            choice = f'<w:r><w:ruby><w:rt>{reading}<w:r><w:commentReference w:id="1"/></w:r></w:rt></w:ruby></w:r>'
            self.assertEqual(self.lines(f"<w:p>{forms(choice, run('a'))}</w:p>"),
                             ["! comments: 1 (their text is not listed)", "[1] paragraph: a"], reading)

    def test_ruby_as_the_only_form_is_the_one_read(self):
        inner = f"<w:p><w:r>{forms('<w:ruby><w:rt><w:ins/></w:rt></w:ruby>', '')}</w:r></w:p>"
        self.assertEqual(self.read(inner).notes, (("tracked changes", 1), ("other content", 1)))

    def test_picture_with_fallback_counted_once(self):
        inner = ("<w:p><w:r><mc:AlternateContent><mc:Choice><w:drawing><pic:pic/></w:drawing></mc:Choice>"
                 "<mc:Fallback><w:pict><v:imagedata/></w:pict></mc:Fallback></mc:AlternateContent></w:r></w:p>")
        self.assertEqual(self.read(inner).notes, (("picture", 1),))

    def test_other_skipped_content_named(self):
        for inner, what in (
            ("<w:drawing><c:chart/></w:drawing>", "chart"),
            (f"<w:drawing><w:txbxContent>{para('t')}</w:txbxContent></w:drawing>", "text box"),
            ("<w:drawing/>", "drawing"),
            ("<w:object/>", "embedded object"),
            ('<w:footnoteReference w:id="2"/>', "footnote"),
            ('<w:endnoteReference w:id="2"/>', "endnote"),
            ("<m:oMath/>", "formula"),
            ("<w:ruby/>", "other content"),
        ):
            self.assertEqual(self.lines(f"<w:p><w:r>{inner}</w:r></w:p>"),
                             [f"! skipped: {what} 1", f"[1] paragraph: [{what} skipped]"])

    def test_unknown_parts_outside_paragraphs_named(self):
        self.assertEqual(self.lines("<w:altChunk/>"), ["! skipped: other content 1", "[other content skipped]"])
        for inner in ("<w:tbl><w:new/></w:tbl>", "<w:tbl><w:tr><w:new/></w:tr></w:tbl>",
                      table([cell("<w:altChunk/>")])):
            self.assertEqual(self.read(inner).notes, (("other content", 1),), inner)

    def test_unknown_element_between_rows_marked(self):
        row = "<w:tr>{}</w:tr>".format
        a, b = row(cell(para("a"))), row(cell(para("b")))
        mark = "  [other content skipped]"
        for rows, listed in (
            (a + "<w:new/>" + b, ['  row 1: ["a"]', mark, '  row 2: ["b"]']),
            ("<w:new/>" + a + b + "<w:new/>", [mark, '  row 1: ["a"]', '  row 2: ["b"]', mark]),
            (a + forms("<x:new/>", "") + b, ['  row 1: ["a"]', mark, '  row 2: ["b"]']),
            (a + "<w:bookmarkStart/><!-- c -->" + b, ['  row 1: ["a"]', '  row 2: ["b"]']),
        ):
            result = self.read(f"<w:tbl><w:tblPr/><w:tblGrid/>{rows}</w:tbl>")
            lines = result.text.split("\n")
            self.assertEqual(lines[lines.index("[1] table, 2 rows") + 1:], listed, rows)
            self.assertEqual(result.notes, (("other content", listed.count(mark)),) if mark in listed else (), rows)

    def test_unknown_element_between_cells_marked(self):
        cells = [cell(para("a")), "<w:new/>", "<w:bookmarkEnd/>", cell(para("b"))]
        self.assertEqual(self.lines(table(cells)), [
            "! skipped: other content 1", "[1] table, 1 rows", '  row 1: ["a", "[other content skipped]", "b"]'])

    def test_skipped_picture_is_counted(self):
        """A drawing that stands outside a run is named by its kind, as one in a run is."""
        row = f"<w:tr>{cell(para('a'))}</w:tr>"
        for drawing, what in (("<w:drawing><pic:pic/></w:drawing>", "picture"),
                              ("<w:pict><v:shape><v:imagedata/></v:shape></w:pict>", "picture"),
                              ("<w:drawing><c:chart/></w:drawing>", "chart"),
                              ("<w:drawing/>", "drawing")):
            mark = f"[{what} skipped]"
            for inner, listed in (
                (drawing, [mark]),
                (f"<w:sdt><w:sdtContent>{drawing}</w:sdtContent></w:sdt>", [mark]),
                (f"<w:p>{drawing}</w:p>", [f"[1] paragraph: {mark}"]),
                (f"<w:tbl>{row}{drawing}</w:tbl>", ["[1] table, 1 rows", '  row 1: ["a"]', "  " + mark]),
                (table([cell(para("a")), drawing]), ["[1] table, 1 rows", f'  row 1: ["a", "{mark}"]']),
                (table([cell(para("a") + drawing)]), ["[1] table, 1 rows", f'  row 1: ["a\\n{mark}"]']),
            ):
                with self.subTest(inner=inner):
                    self.assertEqual(self.lines(inner), [f"! skipped: {what} 1", *listed])
                    twice = self.read(inner.replace(drawing, drawing * 2))
                    self.assertEqual(twice.notes, ((what, 2),))

    def test_form_with_a_picture_outside_a_run_is_chosen(self):
        """The form is asked as the reader reads it there: a drawing is content, not a mark of other content."""
        drawing = "<w:drawing><pic:pic/></w:drawing>"
        for place in ("{}", "<w:tbl>{}</w:tbl>", "<w:tbl><w:tr>{}</w:tr></w:tbl>", "<w:tbl><w:tr><w:tc>{}</w:tc></w:tr></w:tbl>"):
            for choice, fallback in ((drawing, "<w:altChunk/>"), ("<w:altChunk/>", drawing), (run("x"), drawing)):
                self.assertEqual(self.read(place.format(forms(choice, fallback))).notes, (("picture", 1),), place)

    def test_text_outside_the_elements_that_hold_text_is_marked(self):
        a, mark = para("a"), "[other content skipped]"
        row = f"<w:tr>{cell(a)}</w:tr>"
        for inner, listed in (
            ("TXT" + a, [mark, "[1] paragraph: a"]),
            (a + "TXT", ["[1] paragraph: a", mark]),
            (a + "<!--c-->TXT", ["[1] paragraph: a", mark]),
            (f"<w:sdt>TXT{a}</w:sdt>", [mark, "[1] paragraph: a"]),
            (f"<w:sdt>{a}</w:sdt>TXT", ["[1] paragraph: a", mark]),
            (forms("TXT" + a, ""), [mark, "[1] paragraph: a"]),
            (f"<w:p>TXT{run('a')}</w:p>", [f"[1] paragraph: {mark}a"]),
            (f"<w:p>{run('a')}TXT{run('b')}</w:p>", [f"[1] paragraph: a{mark}b"]),
            ("<w:p><w:r>TXT<w:t>a</w:t></w:r></w:p>", [f"[1] paragraph: {mark}a"]),
            (f"<w:tbl>TXT{row}</w:tbl>", ["[1] table, 1 rows", "  " + mark, '  row 1: ["a"]']),
            (f"<w:tbl><w:tr>{cell(a)}TXT</w:tr></w:tbl>", ["[1] table, 1 rows", f'  row 1: ["a", "{mark}"]']),
            (table([cell(a + "TXT")]), ["[1] table, 1 rows", f'  row 1: ["a\\n{mark}"]']),
        ):
            with self.subTest(inner=inner):
                self.assertEqual(self.lines(inner), ["! skipped: other content 1", *listed])
                self.assertEqual(self.read(inner.replace("TXT", " \n\t")).notes, ())

    def test_form_with_loose_text_only_is_no_empty_form(self):
        for place in ("{}", "<w:tbl>{}</w:tbl>", "<w:tbl><w:tr>{}</w:tr></w:tbl>"):
            walk = docx_read._Walk()
            root = xml("body", place.format(forms("TXT", "")))
            walk.decide(root)
            self.assertEqual([walk.shown[form] for form in root.iter() if form.tag.endswith("}Choice")], [1], place)

    def test_text_attribute_of_the_library_is_not_loose_text(self):
        """python-docx gives .text of a paragraph, a run and a link another meaning: all the text in it."""
        class Shown(ET.Element):
            text = property(lambda self: "all the text in it")

        doc = document("")
        builder = ET.TreeBuilder(element_factory=Shown)
        doc.element.body.append(ET.fromstring(
            f"<w:p {SPACES}><w:hyperlink><w:r><w:br/></w:r></w:hyperlink></w:p>", ET.XMLParser(target=builder)))
        self.assertEqual(list_docx(doc).notes, ())

    def test_tracked_cell_change_not_counted_as_merge(self):
        span = '<w:gridSpan w:val="2"/><w:vMerge/>'
        old = f"<w:tcPrChange><w:tcPr>{span}</w:tcPr></w:tcPrChange>"
        for props, notes in (
            (old, (("tracked changes", 1),)),
            (forms(old, ""), (("tracked changes", 1),)),
            (span + old, (("tracked changes", 1), ("merged cell marks", 2))),
            (old + span, (("tracked changes", 1), ("merged cell marks", 2))),
        ):
            self.assertEqual(self.read(table([cell(para("a"), props)])).notes, notes, props)

    def test_headers_and_merged_cells_named(self):
        inner = (table([cell(para("a"), '<w:gridSpan w:val="2"/>'), cell(para("b"), "<w:vMerge/>")])
                 + "<w:sectPr><w:headerReference/><w:footerReference/></w:sectPr>")
        self.assertEqual(self.read(inner).notes, (("headers and footers", 2), ("merged cell marks", 2)))


class OrderTests(Base):
    def test_order_and_numbering_kept(self):
        inner = (para("Rapor", "KonuBal") + para("Giriş", "Balk1") + para("ilk") + para()
                 + table([cell(para("Ad")), cell(para("Not"))], [cell(para("Ayşe")), cell(para())])
                 + f"<w:sdt><w:sdtPr/><w:sdtContent>{para('kutu')}</w:sdtContent></w:sdt>" + para("son", "Item"))
        result = self.read(inner)
        self.assertEqual(result.text.split("\n"), [
            LEGEND, "[1] title: Rapor", "[2] heading 1: Giriş", "[3] paragraph: ilk", "[4] empty paragraph",
            "[5] table, 2 rows", '  row 1: ["Ad", "Not"]', '  row 2: ["Ayşe", ""]',
            "[6] paragraph: kutu", "[7] list item 1: son"])
        self.assertEqual((result.blocks, result.notes), (7, ()))

    def test_empty_document(self):
        self.assertEqual(self.read("<w:sectPr/>"), Listing(LEGEND, 0, ()))

    def test_heading_level_from_style_chain_and_paragraph(self):
        for inner, kind in (
            (para("a", "Own"), "heading 3"),
            (para("a", "Child"), "heading 1"),
            (para("a", "missing"), "paragraph"),
            (para("a", props='<w:outlineLvl w:val="1"/>'), "heading 2"),
            (para("a", "Balk1", '<w:outlineLvl w:val="9"/>'), "paragraph"),
            (para("a", props='<w:outlineLvl w:val="x"/>'), "paragraph"),
        ):
            self.assertEqual(self.lines(inner), [f"[1] {kind}: a"], inner)

    def test_style_without_id_is_no_parent(self):
        numbered = "<w:pPr><w:numPr><w:numId w:val='4'/></w:numPr></w:pPr>"
        body = '<w:style w:type="paragraph" w:styleId="Body"><w:name w:val="Body Text"/></w:style>'
        based = '<w:basedOn w:val=""/></w:style>'
        for nameless in ('<w:style w:type="paragraph"><w:name w:val="heading 1"/></w:style>',
                         f'<w:style w:type="table"><w:name w:val="Grid"/>{numbered}</w:style>',
                         f'<w:style w:type="paragraph" w:styleId=""><w:name w:val="heading 1"/>{numbered}</w:style>'):
            for styles in (STYLES + nameless + body, body + nameless, nameless + body.replace("</w:style>", based)):
                for style in ("Body", None, "missing"):
                    result = list_docx(document(para("a", style), styles))
                    self.assertEqual(result.text.split("\n")[1:], ["[1] paragraph: a"], (nameless, style))

    def test_default_style_without_id_still_used(self):
        nameless = '<w:style w:type="paragraph" w:default="1"><w:name w:val="heading 2"/></w:style>'
        body = '<w:style w:type="paragraph" w:styleId="Body"><w:name w:val="Body Text"/></w:style>'
        result = list_docx(document(para("a") + para("b", "Body"), nameless + body))
        self.assertEqual(result.text.split("\n")[1:], ["[1] heading 2: a", "[2] paragraph: b"])

    def test_style_name_lowered_once_and_cut(self):
        seen = []

        class Name(str):
            def __getitem__(self, key):
                return Name(str.__getitem__(self, key))

            def lower(self):
                seen.append(len(self))
                return str.lower(self)

        doc = document("".join(para("a", f"S{number}") for number in range(30)), STYLES + "".join(
            f'<w:style w:styleId="S{number}"><w:basedOn w:val="Child"/></w:style>' for number in range(30)))
        root = doc.styles.element
        root.find(f"{{{W}}}style[@{{{W}}}styleId='Child']/{{{W}}}name").set(f"{{{W}}}val", Name("N" * 1000))
        self.assertEqual(list_docx(doc).text.split("\n")[30], "[30] heading 1: a")
        self.assertEqual(seen, [256])

    def test_style_circle_ends(self):
        self.assertEqual(self.lines(para("a", "A")), ["[1] paragraph: a"])

    def test_list_level(self):
        numbering = '<w:numPr><w:ilvl w:val="{}"/><w:numId w:val="{}"/></w:numPr>'
        self.assertEqual(self.lines(para("a", props=numbering.format(1, 3))), ["[1] list item 2: a"])
        self.assertEqual(self.lines(para("a", "Item", numbering.format(0, 0))), ["[1] paragraph: a"])

    def test_list_item_without_its_own_level_keeps_the_level_of_the_style(self):
        level, number = '<w:ilvl w:val="{}"/>'.format, '<w:numId w:val="{}"/>'.format
        both = "<w:numPr>{}</w:numPr>".format
        made = ('<w:style w:type="paragraph" w:styleId="{}"><w:basedOn w:val="{}"/><w:pPr>{}</w:pPr></w:style>').format
        styles = (STYLES + made("Two", "Normal", both(level(1) + number(4))) + made("Off", "Two", both(number(0)))
                  + made("Next", "Two", both(number(5)))
                  + made("Last", "Next", "") + made("On", "Off", both(number(5))))
        for style, props, kind in (("Two", number(0), "paragraph"), ("Off", None, "paragraph"),
                                   ("Off", number(7), "list item 1"), ("On", None, "list item 1"),
                                   ("Two", level(0) + number(7), "list item 1"), (None, number(7), "list item 1"),
                                   ("Item", number(7), "list item 1"), ("Two", number(7), "list item 2"),
                                   ("Next", None, "list item 2"), ("Last", number(7), "list item 2")):
            with self.subTest(style=style, props=props):
                inner = para("a", style, both(props) if props else "")
                self.assertEqual(list_docx(document(inner, styles)).text.split("\n")[1:], [f"[1] {kind}: a"])

    def test_paragraph_with_only_a_page_break_has_no_empty_line_under_it(self):
        page = '<w:r><w:br w:type="page"/></w:r>'
        for inner, lines in (
            (f"<w:p>{page}{run('a')}</w:p>", ["[1] paragraph: ", "  | a"]),
            (f"<w:p>{run('a')}{page}</w:p>", ["[1] paragraph: a", "  | "]),
            (f"<w:p>{page}</w:p>", ["[1] empty paragraph"]),
            (f"<w:p>{page}{page}</w:p>", ["[1] empty paragraph"]),
        ):
            with self.subTest(inner=inner):
                self.assertEqual(self.lines(inner), lines)

    def test_document_text_cannot_pass_for_a_line(self):
        inner = ("<w:p>" + run("a") + "<w:r><w:br/></w:r>" + run("[9] heading 1: x\u2028! skipped: y") + "</w:p>"
                 + table([cell(para('b", "c') + para("[8] z\u2029q"))]))
        self.assertEqual(self.lines(inner), [
            "[1] paragraph: a", r"  | \[9\] heading 1: x", "  | ! skipped: y",
            "[2] table, 1 rows", r'  row 1: ["b\", \"c\n\\[8\\] z\nq"]'])

    def test_document_text_cannot_pass_for_a_mark(self):
        for text, listed in (("old]APPROVED[deleted: x", r"old\]APPROVED\[deleted: x"), ("a\\]b", r"a\\\]b"),
                             ("[picture skipped]", r"\[picture skipped\]"), ("[deleted: x]", r"\[deleted: x\]")):
            deleted = f"<w:p><w:del><w:r><w:delText>{text}</w:delText></w:r></w:del></w:p>"
            self.assertEqual(self.lines(deleted)[1:], [f"[1] paragraph: [deleted: {listed}]"])
            self.assertEqual(self.lines(para(text)), [f"[1] paragraph: {listed}"])
            row = self.lines(table([cell(para(text))]))[-1]
            self.assertEqual(json.loads(row.removeprefix("  row 1: ")), [listed])

    def test_text_around_xml_comments_and_instructions_kept(self):
        for inner in ("before<?x y?>after", "before<!-- c -->after", "<!--c-->be<?x?><!--c-->fore<?x?>after<?x?>"):
            self.assertEqual(self.lines(f"<w:p><w:r><w:t>{inner}</w:t></w:r></w:p>"), ["[1] paragraph: beforeafter"])
            self.assertEqual(self.lines(f"<w:p><w:del><w:r><w:delText>{inner}</w:delText></w:r></w:del></w:p>")[1:],
                             ["[1] paragraph: [deleted: beforeafter]"])
        self.assertEqual(self.lines("<w:p><w:r><w:t>a<x:new>b</x:new><!--c-->[</w:t></w:r></w:p>"),
                         ["! skipped: other content 1", r"[1] paragraph: a[other content skipped]\["])

    def test_links_fields_tabs_and_xml_comments(self):
        inner = ("<w:p><!-- note --><w:hyperlink>" + run("link") + "</w:hyperlink><w:r><w:tab/></w:r><w:r>"
                 '<w:fldChar/><w:instrText>PAGE</w:instrText></w:r><w:fldSimple>' + run("3") + "</w:fldSimple></w:p>")
        self.assertEqual(self.lines(inner), ["[1] paragraph: link\t3"])

    def test_table_inside_a_cell_named(self):
        self.assertEqual(self.lines(table([cell(para("a") + table([cell(para("b"))]))])), [
            "! skipped: table inside a cell 1", "[1] table, 1 rows", r'  row 1: ["a\n[table inside a cell skipped]"]'])

    def test_document_is_not_changed(self):
        doc = document(para("a", "Balk1") + table([cell(para("b"))]))
        before = ET.tostring(doc.element.body)
        list_docx(doc)
        self.assertEqual(ET.tostring(doc.element.body), before)


class SourceTests(unittest.TestCase):
    def test_imports_only_pure_standard_modules(self):
        tree = ast.parse(pathlib.Path(docx_read.__file__).read_text(encoding="utf-8"))
        names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        names |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        self.assertEqual(names, {"json", "re", "dataclasses"})


if __name__ == "__main__":
    unittest.main()
