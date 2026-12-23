"""DOCXREAD1: numbered text of a loaded Word document (jarvis/docx_read.py).

The documents are real WordprocessingML parsed with the standard library; python-docx is not needed, the
reader uses only what both element types share.
"""

import ast
import pathlib
import types
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from jarvis import docx_read
from jarvis.docx_read import BAD_DOCUMENT, READ_FAILED, TOO_MUCH_TEXT, Listing, Refused, list_docx

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
SPACES = (
    f'xmlns:w="{W}" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture" '
    'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
    'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" xmlns:v="urn:schemas-microsoft-com:vml"'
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
    return ET.fromstring(f"<w:{tag} {SPACES}>{inner}</w:{tag}>")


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


class Base(unittest.TestCase):
    def read(self, inner):
        result = list_docx(document(inner))
        self.assertIs(type(result), Listing, result)
        return result

    def lines(self, inner):
        return self.read(inner).text.split("\n")


class RefusalTests(Base):
    def test_too_much_text_refused(self):
        inner = para("abc") + para("def")
        size = len(self.read(inner).text) + 1
        with mock.patch.object(docx_read, "MAX_CHARS", size):
            self.assertIs(type(list_docx(document(inner))), Listing)
        with mock.patch.object(docx_read, "MAX_CHARS", size - 1):
            self.assertEqual(list_docx(document(inner)), Refused(TOO_MUCH_TEXT))

    def test_too_much_text_refused_at_the_real_cap(self):
        self.assertEqual(list_docx(document(para("x" * docx_read.MAX_CHARS))), Refused(TOO_MUCH_TEXT))
        big = table(*[[cell(para("y" * 1000))]] * 501)
        self.assertEqual(list_docx(document(big)), Refused(TOO_MUCH_TEXT))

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


class NamedTests(Base):
    def test_tracked_changes_named_and_marked(self):
        result = self.read("<w:p>" + run("a ") + f'<w:ins w:id="1">{run("new")}</w:ins>'
                           '<w:del w:id="2"><w:r><w:delText>old</w:delText></w:r></w:del></w:p>')
        self.assertEqual(result.text.split("\n"), [
            "! tracked changes: 2 (inserted and deleted text is marked in place)",
            "[1] paragraph: a [inserted: new][deleted: old]"])
        self.assertEqual(result.notes, (("tracked changes", 2),))

    def test_moved_text_marked(self):
        self.assertEqual(self.lines(f"<w:p><w:moveFrom>{run('x')}</w:moveFrom><w:moveTo>{run('x')}</w:moveTo></w:p>")[1:],
                         ["[1] paragraph: [deleted: x][inserted: x]"])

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
            "[1] title: Rapor", "[2] heading 1: Giriş", "[3] paragraph: ilk", "[4] empty paragraph",
            "[5] table, 2 rows", '  row 1: ["Ad", "Not"]', '  row 2: ["Ayşe", ""]',
            "[6] paragraph: kutu", "[7] list item 1: son"])
        self.assertEqual((result.blocks, result.notes), (7, ()))

    def test_empty_document(self):
        self.assertEqual(self.read("<w:sectPr/>"), Listing("", 0, ()))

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

    def test_style_circle_ends(self):
        self.assertEqual(self.lines(para("a", "A")), ["[1] paragraph: a"])

    def test_list_level(self):
        numbering = '<w:numPr><w:ilvl w:val="{}"/><w:numId w:val="{}"/></w:numPr>'
        self.assertEqual(self.lines(para("a", props=numbering.format(1, 3))), ["[1] list item 2: a"])
        self.assertEqual(self.lines(para("a", "Item", numbering.format(0, 0))), ["[1] paragraph: a"])

    def test_document_text_cannot_pass_for_a_line(self):
        inner = ("<w:p>" + run("a") + "<w:r><w:br/></w:r>" + run("[9] heading 1: x\u2028! skipped: y") + "</w:p>"
                 + table([cell(para('b", "c') + para("[8] z\u2029q"))]))
        self.assertEqual(self.lines(inner), [
            "[1] paragraph: a", "  | [9] heading 1: x", "  | ! skipped: y",
            "[2] table, 1 rows", r'  row 1: ["b\", \"c\n[8] z\nq"]'])

    def test_links_fields_tabs_and_xml_comments(self):
        inner = ("<w:p><!-- note --><w:hyperlink>" + run("link") + "</w:hyperlink><w:r><w:tab/></w:r><w:r>"
                 '<w:fldChar/><w:instrText>PAGE</w:instrText></w:r><w:fldSimple>' + run("3") + "</w:fldSimple></w:p>")
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
        doc = document("")
        doc.element.body = ET.fromstring(f"<w:body {SPACES}>{inner}</w:body>", parser)
        self.assertEqual(list_docx(doc).text, "[1] paragraph: link\t3")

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
