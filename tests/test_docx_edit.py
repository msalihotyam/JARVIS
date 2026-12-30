"""Tests for jarvis/docx_edit.py: edit steps on a loaded document, built here as real WordprocessingML."""

import ast
import importlib.util
import io
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import docx_edit
from jarvis.docx_edit import Edited, Refused, apply_steps

ROOT = Path(__file__).resolve().parents[1]
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
SPACES = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" '
    'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"'
)
PLACED = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
BOLD = "<w:b/>"
HIDE = "<w:rPr><w:vanish/></w:rPr>"
SHOW = '<w:rPr><w:vanish w:val="0"/></w:rPr>'
POSITION = f'<wp:positionH xmlns:wp="{PLACED}"><wp:posOffset>12</wp:posOffset></wp:positionH>'


def styled(body, styles=None):
    """Stand-in for a document of python-docx: its body, and its styles part when it has one."""

    def related(kind):
        if styles is None or not kind.endswith("/relationships/styles"):
            raise KeyError(kind)
        return SimpleNamespace(element=ET.fromstring(f"<w:styles {SPACES}>{styles}</w:styles>"))  # nosec B314

    return SimpleNamespace(element=SimpleNamespace(body=body), part=SimpleNamespace(part_related_by=related))


def style(name, inner="", kind="character", more=""):
    return f'<w:style w:type="{kind}" w:styleId="{name}"{more}>{inner}</w:style>'


def document(inner, styles=None):
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))  # nosec B314
    body = ET.fromstring(f"<w:body {SPACES}>{inner}</w:body>", parser)  # nosec B314
    return styled(body, styles)


def run(text, props=""):
    props = f"<w:rPr>{props}</w:rPr>" if props else ""
    return f'<w:r>{props}<w:t xml:space="preserve">{text}</w:t></w:r>'


def para(*parts, props=""):
    parts = [part if part.startswith("<") else run(part) for part in parts]
    return f"<w:p>{f'<w:pPr>{props}</w:pPr>' if props else ''}{''.join(parts)}</w:p>"


def cell(*blocks, props=""):
    return f"<w:tc>{f'<w:tcPr>{props}</w:tcPr>' if props else ''}{''.join(blocks)}</w:tc>"


def table(*rows):
    return "<w:tbl><w:tblPr/>" + "".join(f"<w:tr>{''.join(row)}</w:tr>" for row in rows) + "</w:tbl>"


def field(*parts):
    marks = [f'<w:r><w:fldChar w:fldCharType="{kind}"/></w:r>' for kind in ("begin", "separate", "end")]
    return marks[0] + "<w:r><w:instrText>PAGE</w:instrText></w:r>" + marks[1] + "".join(parts) + marks[2]


def either(choice, fallback):
    return (
        f"<mc:AlternateContent><mc:Choice>{choice}</mc:Choice><mc:Fallback>{fallback}</mc:Fallback>"
        "</mc:AlternateContent>"
    )


def source(doc):
    return ET.tostring(doc.element.body, encoding="unicode")


def shape(node):
    """Tags, attributes and text without prefixes, to compare parts of a document."""
    return (node.tag, dict(node.attrib), node.text or "", [shape(child) for child in node])


def lines(doc):
    signs = {W + "tab": "\t", W + "br": "\n"}
    return [
        "".join(signs.get(node.tag, node.text or "") for node in p.iter() if node.tag in signs or node.tag == W + "t")
        for p in doc.element.body.iter(W + "p")
    ]


OWN_TEXT = ET.Element.__dict__["text"]


class DocxElement(ET.Element):
    """Stand-in for the elements of python-docx: .text of w:p, w:r and w:hyperlink is their joined content."""

    @property
    def text(self):
        if self.tag == W + "r":
            signs = {W + "tab": "\t", W + "ptab": "\t", W + "br": "\n", W + "cr": "\n", W + "noBreakHyphen": "-"}
            return "".join(signs.get(child.tag, child.text or "") for child in self if child.tag in {W + "t", *signs})
        if self.tag in (W + "p", W + "hyperlink"):
            return "".join(child.text for child in self if child.tag in (W + "r", W + "hyperlink"))
        return OWN_TEXT.__get__(self)

    @text.setter
    def text(self, value):
        if self.tag in (W + "p", W + "r", W + "hyperlink"):
            raise AttributeError("text")
        OWN_TEXT.__set__(self, value)

    def makeelement(self, tag, attrib):
        return DocxElement(tag, attrib)

    def __deepcopy__(self, memo):
        return twin(self, DocxElement)


def twin(node, kind):
    """A copy of the tree with elements of this class."""
    new = kind(node.tag, dict(node.attrib))
    OWN_TEXT.__set__(new, OWN_TEXT.__get__(node))
    new.tail = node.tail
    new.extend([twin(child, kind) for child in node])
    return new


def like_docx(inner):
    return styled(twin(document(inner).element.body, DocxElement))


def replace(find, text):
    return {"op": "replace_text", "find": find, "text": text}


def add(after, text, form="plain"):
    return {"op": "add_paragraph", "after": after, "text": text, "format": form}


def delete(paragraph):
    return {"op": "delete_paragraph", "paragraph": paragraph}


def put(table_number, row, column, text):
    return {"op": "set_cell", "table": table_number, "row": row, "column": column, "text": text}


class Case(unittest.TestCase):
    def refused(self, reason, inner, *steps, styles=None):
        """The step is refused alone and behind a good first step, and the document stays as it was."""
        for before in ([], [replace("FIRST", "ZZ")]):
            doc = document(para("FIRST") + inner, styles)
            old = source(doc)
            blocks = list(doc.element.body)
            self.assertEqual(apply_steps(doc, before + list(steps)), Refused(reason))
            self.assertEqual(source(doc), old)
            self.assertTrue(all(a is b for a, b in zip(blocks, doc.element.body, strict=True)))

    def edited(self, inner, *steps, styles=None):
        doc = document(inner, styles)
        self.assertEqual(apply_steps(doc, list(steps)), Edited(len(steps)))
        return doc


class Text(str):
    """Equal to a str, but not one."""


class StepTests(Case):
    def test_unknown_step_refused(self):
        for op in ("move", "_named", "body", "", None, 1, ["replace_text"]):
            self.refused("unknown_step", para("a"), {"op": op, "find": "a", "text": "b"})
        self.refused("unknown_step", para("a"), {})

    def test_step_that_is_no_plain_dict_refused(self):
        class Odd(dict):
            pass

        odd_key = {Text("op"): "delete_paragraph", "paragraph": "a"}
        for step in (None, "replace_text", [], odd_key, Odd(replace("a", "b")), {1: 2, **replace("a", "b")}):
            self.refused("bad_input:step", para("a"), step)

    def test_wrong_keys_refused(self):
        self.refused("bad_input:step", para("a"), {**replace("a", "b"), "all": True})
        self.refused("bad_input:step", para("a"), {"op": "replace_text", "find": "a"})
        self.refused("bad_input:step", para("a"), {"op": "add_paragraph", "after": "a", "text": "b"})

    def test_steps_that_are_no_list_or_empty_refused(self):
        for steps in (None, "abc", {}, iter([replace("a", "b")]), [], ()):
            self.assertEqual(apply_steps(document(para("a")), steps), Refused("bad_input:steps"))

    def test_step_cap(self):
        doc = document(para("a"))
        self.assertEqual(apply_steps(doc, [replace("a", "a")] * 200), Edited(200))
        self.assertEqual(apply_steps(doc, [replace("a", "a")] * 201), Refused("too_many_steps"))

    def test_bad_text_refused(self):
        for text in (None, 1, b"b", Text("b"), "\x00", "\ud800", "\uffff", "x" * 20_001):
            self.refused("bad_input:text", para("a"), replace("a", text))
            self.refused("bad_input:text", para("a"), replace(text, "b"))
        self.assertEqual(lines(self.edited(para("a"), replace("a", "x" * 20_000))), ["x" * 20_000])

    def test_empty_target_or_new_paragraph_refused(self):
        for step in (replace("", "b"), delete(""), add("", "b"), add("a", "")):
            self.refused("bad_input:text", para("a") + para(), step)

    def test_total_text_cap(self):
        with mock.patch.object(docx_edit, "MAX_TOTAL_CHARS", 20):
            self.refused("too_many_chars", para("a"), replace("a", "x" * 10), replace("x" * 10, "b"))
            self.edited(para("a"), replace("a", "x" * 9), replace("x" * 9, "b"))

    def test_bad_format_refused(self):
        for form in (None, "bold", ["same"], Text("same")):
            self.refused("bad_input:format", para("a"), add("a", "b", form))

    def test_bad_position_refused(self):
        for bad in (0, -1, True, 1.0, "1", None):
            for position in ((bad, 1, 1), (1, bad, 1), (1, 1, bad)):
                self.refused("bad_input:position", table([cell(para("a"))]), put(*position, "b"))


class DocumentTests(Case):
    def test_object_that_is_no_document_refused(self):
        class Hostile:
            @property
            def element(self):
                raise RuntimeError("no")

        other = document("")
        other.element.body = ET.fromstring("<body/>")  # nosec B314
        for doc in (None, 1, "text", Hostile(), SimpleNamespace(element=None), other):
            self.assertEqual(apply_steps(doc, [replace("a", "b")]), Refused("bad_input:document"))

    def test_tracked_changes_refused_before_the_first_step(self):
        inside = [
            f"<w:p><w:ins>{run('new')}</w:ins></w:p>",
            "<w:p><w:del><w:r><w:delText>old</w:delText></w:r></w:del></w:p>",
            para("b", props="<w:rPr><w:ins/></w:rPr>"),
            para("b", props="<w:pPrChange/>"),
            para(run("b", "<w:rPrChange/>")),
            table([cell(para("b"), props="<w:cellIns/>")]),
            f"<w:sdt><w:sdtContent><w:p><w:moveTo>{run('b')}</w:moveTo></w:p></w:sdtContent></w:sdt>",
        ]
        for inner in inside:
            self.refused("tracked_changes", inner, replace("FIRST", "x"))
            # also when the step itself could not be done: no step was looked up yet
            self.refused("tracked_changes", inner, replace("nowhere", "x"))

    def test_every_kind_of_tracked_change_refused(self):
        names = (
            "ins del moveFrom moveTo moveFromRangeStart moveToRangeStart rPrChange pPrChange sectPrChange tblPrChange "
            "tblPrExChange tblGridChange trPrChange tcPrChange numberingChange cellIns cellDel cellMerge "
            "customXmlInsRangeStart customXmlDelRangeStart customXmlMoveFromRangeStart customXmlMoveToRangeStart "
            "moveFromRangeEnd moveToRangeEnd customXmlInsRangeEnd customXmlDelRangeEnd customXmlMoveFromRangeEnd "
            "customXmlMoveToRangeEnd conflictIns conflictDel customXmlConflictInsRangeStart "
            "customXmlConflictInsRangeEnd customXmlConflictDelRangeStart customXmlConflictDelRangeEnd"
        )
        for name in names.split():
            for prefix in ("w", "w14"):
                with self.subTest(name=name, prefix=prefix):
                    self.refused("tracked_changes", f"<{prefix}:{name}/>", replace("FIRST", "x"))

    def not_modelled(self, *inners):
        for inner in inners:
            with self.subTest(inner=inner[:80]):
                self.refused("target_not_plain", inner, replace("FIRST", "x"))
                self.refused("target_not_plain", inner, replace("nowhere", "x"))  # before any step is looked up

    def test_text_element_with_child_nodes_refused(self):
        for child in ("<!--c-->", "<?p i?>", "<w:b/>"):
            self.not_modelled(para(f"<w:r><w:t>one{child}one</w:t></w:r>"))
            self.not_modelled(para(f"<w:r><w:delText>one{child}</w:delText></w:r>"))

    def test_outer_spaces_without_the_space_attribute_refused(self):
        for text in (" a", "a ", "\na", "a\t", " "):
            self.not_modelled(para(f"<w:r><w:t>{text}</w:t></w:r>"))
        self.not_modelled(para('<w:r><w:t xml:space="default"> a</w:t></w:r>'))
        self.edited(para("<w:r><w:t>a b\u00a0</w:t></w:r>"), replace("a", "x"))

    def test_table_in_alternate_content_refused(self):
        one = table([cell(para("A"))])
        for part in ("Choice", "Fallback"):
            inner = f"<mc:AlternateContent><mc:{part}>{{}}</mc:{part}></mc:AlternateContent>"
            self.not_modelled(inner.format(one), inner.format(f"<w:sdt>{one}</w:sdt>"))
            self.edited(para("a") + inner.format(para("b")), replace("a", "x"))

    def test_paragraph_or_run_in_a_wrong_place_refused(self):
        inner = para("B")
        self.not_modelled(para("A", inner), para(f"<w:hyperlink>{inner}</w:hyperlink>"))
        self.not_modelled(para("A", f"<w:r>{inner}</w:r>"), para("A", f"<w:r>{run('B')}</w:r>"))
        for lost in (inner, run("B"), table([cell(inner)])):  # the reader does not look inside these
            self.not_modelled(para("A", props=lost), para("A", props=f"<w:x>{lost}</w:x>"))
            self.not_modelled(para("A", f"<w:r><w:br>{lost}</w:br></w:r>"))

    def test_text_element_outside_a_run_refused(self):
        self.not_modelled(table([cell(para("<w:t>old</w:t>"))]), para("<w:hyperlink><w:t>a</w:t></w:hyperlink>"))

    def test_text_outside_a_text_element_refused(self):
        self.not_modelled(para("a") + "KEEP", para("a", "<w:r/>KEEP"), para("<!--c-->KEEP"), para("<w:r>KEEP</w:r>"))
        self.not_modelled("<w:sdt>KEEP</w:sdt>", para("<w:r><w:drawing/>KEEP</w:r>"))
        for held in (field(), f"<w:r><w:drawing>{POSITION}\n</w:drawing></w:r>", "<w:r><!-- c -->\n</w:r>"):
            self.edited(para("a") + "\n " + para(held), replace("a", "x"))

    def test_joined_text_of_python_docx_elements_is_not_text_outside_a_text_element(self):
        inner = (
            para("one ", f"<w:hyperlink>{run('link')}</w:hyperlink>", "<w:r><w:tab/></w:r>", run("old", BOLD))
            + para("gone")
            + table([cell(para("x")), cell(para())])
            + "<w:sectPr/>"
        )
        steps = [
            replace("old", "new\n2"),
            replace("link", "page"),
            add("one page\tnew\n2", "next", "same"),
            delete("gone"),
            put(1, 1, 1, "y"),
            put(1, 1, 2, "z"),
        ]
        doc = like_docx(inner)
        self.assertEqual(doc.element.body[0].text, "one link\told")
        self.assertEqual(apply_steps(doc, steps), Edited(6))
        self.assertEqual(lines(doc), ["one page\tnew\n2", "next", "y", "z"])
        self.assertEqual(shape(twin(doc.element.body, ET.Element)), shape(self.edited(inner, *steps).element.body))

    def test_text_outside_a_text_element_refused_in_python_docx_elements(self):
        for inner in (para("a", "<w:r/>KEEP"), para("<w:r>KEEP</w:r>"), para("<w:hyperlink>KEEP</w:hyperlink>")):
            self.assertEqual(apply_steps(like_docx(para("b") + inner), [replace("b", "x")]), Refused("target_not_plain"))

    def test_document_of_python_docx_or_its_stand_in(self):
        """The stand-in, everywhere. The next test runs the same on python-docx."""
        self.shape_edited(None)

    def test_real_docx_shape_skips_without_package(self):
        """The real shape is a case of its own in here: without the package it ends as a skip with a reason and
        never as a pass on the stand-in. test_parallel.py allows no skip of this module itself."""

        def real_shape():
            try:
                docx = importlib.import_module("docx")
            except ImportError:
                raise unittest.SkipTest("python-docx is not installed") from None
            self.shape_edited(docx)

        def outcome():
            result = unittest.TestResult()
            unittest.FunctionTestCase(real_shape).run(result)
            self.assertEqual(result.failures + result.errors, [])
            return [reason for _, reason in result.skipped]

        with mock.patch.object(importlib, "import_module", side_effect=ImportError):
            self.assertEqual(outcome(), ["python-docx is not installed"])
        absent = importlib.util.find_spec("docx") is None
        self.assertEqual(outcome(), ["python-docx is not installed"] if absent else [])

    def shape_edited(self, docx):
        if docx:
            made = docx.Document()
            made.add_paragraph("one old line", style="List Bullet")
            made.add_paragraph("gone")
            made.add_table(rows=1, cols=2).cell(0, 0).text = "x"
            file = io.BytesIO()
            made.save(file)
            doc = docx.Document(file)
        else:
            rows = table([cell(para("x")), cell(para())])
            doc = like_docx(para("one old line", props='<w:pStyle w:val="ListBullet"/>') + para("gone") + rows)
        steps = [replace("old", "new"), add("one new line", "two", "same"), delete("gone"), put(1, 1, 2, "y")]
        self.assertEqual(apply_steps(doc, steps), Edited(4))
        if docx:
            file = io.BytesIO()
            doc.save(file)
            doc = docx.Document(file)
        self.assertEqual(lines(doc), ["one new line", "two", "x", "y"])
        styles = [node.get(W + "val") for node in doc.element.body.iter(W + "pStyle")]
        self.assertEqual(styles, ["ListBullet", "ListBullet"])

    def test_alternatives_in_properties_refused(self):
        def row(row_props, cell_props):
            held = cell(para("b"), props=cell_props)
            return f"<w:tbl><w:tblPr/><w:tr><w:trPr>{row_props}</w:trPr>{held}</w:tr></w:tbl>"

        end, before, span = "<w:sectPr/>", '<w:gridBefore w:val="1"/>', '<w:gridSpan w:val="2"/>'
        self.not_modelled(para("b", props=either(end, end)), para("b", props=either(end, "")))
        self.not_modelled(para("b", props=f"<w:rPr>{either(end, end)}</w:rPr>"))
        self.not_modelled(row(either(before, before), ""), row("", either(span, "")))
        # the properties themselves in the alternatives
        self.not_modelled(f"<w:p>{either(f'<w:pPr>{end}</w:pPr>', '')}{run('b')}</w:p>")
        self.not_modelled(para(f"<w:r>{either('', '<w:rPr><w:vanish/></w:rPr>')}<w:t>b</w:t></w:r>"))

    def test_alternatives_with_more_than_one_reading_refused(self):
        begin, code, middle, result, end = (f"<w:r>{part}</w:r>" for part in (
            '<w:fldChar w:fldCharType="begin"/>', "<w:instrText>PAGE</w:instrText>",
            '<w:fldChar w:fldCharType="separate"/>', "<w:t>7</w:t>", '<w:fldChar w:fldCharType="end"/>',
        ))
        self.not_modelled(para("a", either(run("b"), run("b"))), para("a", either(run("b"), "<w:r><w:tab/></w:r>")))
        self.not_modelled(para(f"<w:r>{either('<w:t>b</w:t>', '<w:t>c</w:t>')}</w:r>"))
        self.not_modelled(para(begin, code, begin, code, middle, result, either(end, end), "out", end))
        self.not_modelled(para(begin, code, middle, result, either(end, "")))

    def test_alternatives_with_one_reading_edited_around(self):
        box = "<w:pict><w:txbxContent>{}</w:txbxContent></w:pict>".format(para("b", field(run("7"))))
        for inner in (para("a", f"<w:r>{either(box, box)}</w:r>"), para("a", f"<w:r>{either(box, '')}</w:r>")):
            self.assertEqual(lines(self.edited(para("one") + inner, replace("one", "x")))[0], "x")
            self.assertEqual(lines(self.edited(para("one") + inner, replace("a", "x")))[1][0], "x")

    def test_empty_or_equation_alternative_refused(self):
        equation = "<m:oMath><m:r><m:t>X</m:t></m:r></m:oMath>"
        only = f"<mc:AlternateContent><mc:Choice>{run('B')}</mc:Choice></mc:AlternateContent>"
        for part in (either("", run("B")), either(run("B"), ""), only):
            self.not_modelled(para("A", part, "C"))
            self.refused("target_not_plain", para("A", part, "C") + para("AC"), replace("AC", "x"))
        for part in (either(equation, ""), either("", equation), either(equation, equation)):
            self.not_modelled(para("A", part, "C"))
            self.refused("target_not_plain", para("A", part, "C") + para("AXC"), replace("AXC", "x"))

    def test_foreign_text_in_run_properties_refused(self):
        held = "<m:x>KEEP</m:x>"
        for props in (held, f"<m:y>{held}</m:y>", "<w:instrText>KEEP</w:instrText>"):
            inner = para(run("b", props))
            self.not_modelled(inner, para("b", props=f"<w:rPr>{props}</w:rPr>"), para("b", props=props))
            self.refused("target_not_plain", inner, delete("b"))
        self.edited(para("a") + para(run("b", "<w:lang> \n</w:lang>")), delete("b"))

    def test_section_break_in_wrapper_not_removed(self):
        for props in ("<m:wrap><w:sectPr/></m:wrap>", "<m:a><m:b><w:sectPr/></m:b></m:a>"):
            self.not_modelled(para("b", props=props))
            for step in (delete("b"), add("b", "x"), add("b", "x", "same")):
                self.refused("target_not_plain", para("b", props=props), step)
        self.refused("target_not_plain", para("b", props="<w:sectPr/>"), delete("b"))
        self.edited(para("a") + para("b", props="<w:sectPr/>"), replace("a", "x"))

    def test_properties_in_wrapper_refused(self):
        inner = para("<m:wrap><w:pPr><w:sectPr/></w:pPr></m:wrap>", "b")
        self.not_modelled(inner)
        self.refused("target_not_plain", inner, add("b", "x"))

    def test_merged_cell_in_wrapper_refused(self):
        wrapped = '<m:wrap><w:gridSpan w:val="2"/></m:wrap>'
        self.refused("target_not_plain", table([cell(para("b"), props=wrapped)]), put(1, 1, 1, "x"))

    def test_field_end_in_both_alternatives_once(self):
        begin, middle, end = (f'<w:r><w:fldChar w:fldCharType="{kind}"/></w:r>' for kind in ("begin", "separate", "end"))
        opened = para(begin, middle, begin, middle)
        inner = opened + either(para(end), para(end)) + para("out") + para(end) + para("behind")
        for step in (replace("out", "x"), delete("out"), add("out", "x")):
            self.refused("target_not_plain", inner, step)
        self.refused("target_not_plain", inner, replace("behind", "x"))

    def test_alternatives_that_leave_other_fields_open_refused(self):
        begin, middle, end = (f'<w:r><w:fldChar w:fldCharType="{kind}"/></w:r>' for kind in ("begin", "separate", "end"))
        only = f"<mc:AlternateContent><mc:Choice>{para(end)}</mc:Choice></mc:AlternateContent>"
        for opened in (para(begin), para(begin, middle)):  # in the code of the field, in its result
            self.not_modelled(opened + either(para(end), "") + para("b"), opened + only + para("b"))

    def test_element_cap(self):
        with mock.patch.object(docx_edit, "MAX_ELEMENTS", 6):
            self.refused("document_too_large", para("a"), replace("a", "b"))
        with mock.patch.object(docx_edit, "MAX_ELEMENTS", 8):
            self.edited(para("a") + para("b") + "<w:sectPr/>", replace("a", "b2"))

    def test_copied_format_counts_against_the_element_cap(self):
        tabs = "<w:tabs>" + "<w:tab/>" * 99 + "</w:tabs>"
        inner = para("a", props=tabs)  # 105 elements with the body, 101 in each copy
        steps = [add("a", f"n{number}", "same") for number in range(3)]
        with mock.patch.object(docx_edit, "MAX_ELEMENTS", 105 + 3 * 101):
            self.edited(inner, *steps)
        with mock.patch.object(docx_edit, "MAX_ELEMENTS", 104 + 3 * 101):
            self.assertEqual(apply_steps(document(inner), steps), Refused("document_too_large"))
        nine = "<w:b/><w:bCs/><w:i/><w:iCs/><w:caps/><w:strike/><w:color/><w:sz/><w:szCs/>"
        styled = para(run("a", nine))
        empty = table([cell(para(props=f"<w:rPr>{nine}</w:rPr>"))])
        for inner, step in ((styled, add("a", "b", "same")), (empty, put(1, 1, 1, "b"))):
            size = len(list(document(inner).element.body.iter()))
            with mock.patch.object(docx_edit, "MAX_ELEMENTS", size + 10):
                self.edited(inner, step)
            with mock.patch.object(docx_edit, "MAX_ELEMENTS", size + 9):
                self.assertEqual(apply_steps(document(inner), [step]), Refused("document_too_large"))

    def test_deep_nesting_refused(self):
        def deep(number):
            return "<w:customXml>" * number + "</w:customXml>" * number

        self.refused("document_too_large", deep(200), replace("a", "b"))
        self.edited(para("a") + deep(199), replace("a", "b"))


class ReplaceTests(Case):
    def test_target_missing_refused(self):
        self.refused("target_missing", para("one") + para("two"), replace("three", "x"))
        self.refused("target_missing", para("one") + para("two"), replace("onetwo", "x"))
        self.refused("target_missing", para("one"), replace("One", "x"))

    def test_target_found_twice_refused(self):
        self.refused("target_not_unique", para("one one"), replace("one", "x"))
        self.refused("target_not_unique", para("one") + table([cell(para("one"))]), replace("one", "x"))
        self.refused("target_not_unique", para("aaa"), replace("aa", "x"))

    def test_target_also_in_control_or_text_box_counts_as_twice(self):
        control = f"<w:sdt><w:sdtContent>{para('one')}</w:sdtContent></w:sdt>"
        box = f"<w:p><w:r><w:pict><w:txbxContent>{para('one')}</w:txbxContent></w:pict></w:r></w:p>"
        for other in (control, box):
            self.refused("target_not_unique", para("one") + other, replace("one", "x"))
            self.refused("target_not_plain", other, replace("one", "x"))

    def test_formatting_of_untouched_runs_kept(self):
        runs = run("Dear ", BOLD), run("Mr ", "<w:i/>"), run("Smith", BOLD), run(", hello", "<w:u/>")
        inner = para(*runs, props="<w:jc/>")
        doc = self.edited(inner + para(run("other", BOLD)), replace("Mr Smith", "Ms Jones"))
        self.assertEqual(lines(doc), ["Dear Ms Jones, hello", "other"])
        new = list(doc.element.body[0])
        old = list(document(inner).element.body[0])
        for index in (0, 1, 4):  # paragraph format, first and last run
            self.assertEqual(shape(new[index]), shape(old[index]))
        self.assertEqual([[c.tag for c in r.find(W + "rPr")] for r in new[1:]], [[W + n] for n in "bibu"])
        self.assertEqual([r.find(W + "t").text for r in new[1:]], ["Dear ", "Ms Jones", "", ", hello"])
        self.assertEqual(shape(doc.element.body[1]), shape(document(para(run("other", BOLD))).element.body[0]))

    def test_replace_inside_one_run(self):
        doc = self.edited(para(run("a target b", BOLD)), replace("target", "new"))
        self.assertEqual(shape(doc.element.body[0]), shape(document(para(run("a new b", BOLD))).element.body[0]))

    def test_empty_text_takes_the_words_out(self):
        self.assertEqual(lines(self.edited(para("a b", " c"), replace("b c", ""))), ["a "])

    def test_empty_text_element_inside_the_target(self):
        for empty in ("<w:r><w:t/></w:r>", "<w:r><w:t></w:t></w:r>", '<w:r><w:t xml:space="preserve"/></w:r>'):
            for parts in (("ab", empty, "cd"), ("ab", empty, empty, "cd"), (empty, "ab", empty, "cd", empty)):
                doc = self.edited(para(*parts), replace("bc", "Z"))
                self.assertEqual(lines(doc), ["aZd"])
        one_run = para("<w:r><w:t>ab</w:t><w:t/><w:t>cd</w:t></w:r>")
        self.assertEqual(lines(self.edited(one_run, replace("bc", ""))), ["ad"])

    def test_edit_after_the_edited_document_was_saved_and_loaded(self):
        for text, find in (("b", "bc"), ("", "ac")):  # the first edit leaves an empty text element
            doc = self.edited(para("ab", "XY", "cd"), replace("bXY", text))
            loaded = styled(ET.fromstring(source(doc)))  # nosec B314
            self.assertIn(None, [node.text for node in loaded.element.body.iter(W + "t")])
            self.assertEqual(apply_steps(loaded, [replace(find, "Z")]), Edited(1))
            self.assertEqual(lines(loaded), ["aZd" if text else "Zd"])

    def test_empty_text_element_in_a_link_inside_the_target_refused(self):
        inner = para("ab", "<w:hyperlink><w:r><w:t/></w:r></w:hyperlink>", "cd")
        self.refused("target_not_plain", inner, replace("bc", "x"))

    def test_outer_spaces_of_edited_text_are_marked_to_be_kept(self):
        inner = para("<w:r><w:t>ab</w:t></w:r>", "<w:r><w:t>c d</w:t></w:r>")
        doc = self.edited(inner, replace("bc", " x \n y "))
        texts = list(doc.element.body.iter(W + "t"))
        self.assertEqual([node.text for node in texts], ["a x ", " y ", " d"])
        self.assertEqual([node.get(docx_edit._SPACE) for node in texts], ["preserve"] * 3)

    def test_text_in_merged_cells_can_be_replaced(self):
        for mark in ('<w:gridSpan w:val="2"/>', '<w:vMerge w:val="restart"/>'):
            doc = self.edited(table([cell(para("a"), props=mark)]), replace("a", "x"), add("x", "y"), delete("x"))
            self.assertEqual(lines(doc), ["y"])

    def test_breaks_and_tabs_become_elements(self):
        doc = self.edited(para(run("[x]", BOLD)), replace("x", "1\r\n2\t3\r\n\n"))
        self.assertEqual(lines(doc), ["[1\n2\t3\n\n]"])
        names = [node.tag[len(W) :] for node in doc.element.body[0][0]]
        self.assertEqual(names, ["rPr", "t", "br", "t", "tab", "t", "br", "br", "t"])

    def test_raw_line_break_behind_the_target_stays_text(self):
        doc = self.edited(para("x\n"), replace("x", "1\n"))
        self.assertEqual([node.tag for node in doc.element.body[0][0]], [W + "t", W + "br", W + "t"])

    def test_target_over_a_break_refused(self):
        inner = para("a", "<w:r><w:br/></w:r>", "b", "<w:r><w:tab/></w:r>", "c")
        for find in ("a\nb", "\n", "b\tc"):
            self.refused("target_not_plain", inner, replace(find, "x"))

    def test_target_over_a_picture_or_mark_refused(self):
        marks = "<w:r><w:drawing/></w:r>", '<w:bookmarkEnd w:id="1"/>', "<w:r><w:footnoteReference/></w:r>"
        for mark in marks:
            self.refused("target_not_plain", para("ab", mark, "cd"), replace("bc", "x"))
            self.assertEqual(lines(self.edited(para("ab", mark, "cd"), replace("ab", "x"))), ["xcd"])
        self.edited(para("ab", "<w:proofErr/>", "cd"), replace("bc", "x"))

    def test_field_result_refused(self):
        self.refused("target_not_plain", para("page ", field(run("7"))), replace("7", "8"))
        self.refused("target_not_plain", f"<w:p><w:fldSimple>{run('7')}</w:fldSimple></w:p>", replace("7", "8"))
        self.refused("target_not_plain", para(field(run("7")), " of 9"), replace("9", "8"))  # holds a field code

    def test_paragraph_with_text_of_another_kind_refused(self):
        held = {
            "X": "<m:oMath><m:r><m:t>X</m:t></m:r></m:oMath>",
            "PAGE": field(),
            "12": f"<w:r><w:drawing>{POSITION}</w:drawing></w:r>",
            "Q": run("Q", "<w:vanish/>"),
        }
        for text, part in held.items():
            with self.subTest(text=text):
                inner = para("a", part, "b")
                for name in ("ab", f"a{text}b"):
                    for step in (replace(name, "x"), delete(name), add(name, "x"), add(name, "x", "same")):
                        self.refused("target_not_plain", inner, step)
                for find in ("a", "b", text):
                    self.refused("target_not_plain", inner, replace(find, "x"))
                self.refused("target_not_plain", table([cell(inner)]), put(1, 1, 1, "x"))
                # the same words in another paragraph are not the only ones
                self.refused("target_not_unique", para(text) + inner, replace(text, "x"))
                self.refused("target_not_unique", para("ab") + inner, delete("ab"))
                self.refused("target_not_unique", para(text) + para(part), delete(text))
                self.refused("target_not_unique", para(text, part), replace(text, "x"))
                self.edited(para("c") + inner, replace("c", "x"))

    def test_hidden_val_zero_is_visible(self):
        def styled(value):
            return run("B", f'<w:vanish w:val="{value}"/>')

        secret = run("H", "<w:vanish/>")
        for value in ("1", "true", "on", "x"):
            self.refused("target_not_plain", para("A", styled(value)), replace("A", "x"))
        both = run("B", '<w:vanish w:val="0"/><w:vanish/>')
        self.refused("target_not_plain", para("A", both), replace("A", "x"))
        for value in ("0", "false", "off"):
            seen = para("A", secret, styled(value))
            self.refused("target_not_unique", seen + para("AB"), replace("AB", "x"))
            self.refused("target_not_unique", seen + para("AB"), delete("AB"))
            self.assertEqual(lines(self.edited(para("A", styled(value)), replace("AB", "x"))), ["x"])

    def test_equation_beside_field_reading(self):
        equation = "<m:oMath><m:r>{}<m:t>{}</m:t></m:r></m:oMath>"
        hidden = equation.format("<w:rPr><w:vanish/></w:rPr>", "Y")
        for more in (field(run("7")), run("H", "<w:vanish/>") + run("7"), hidden + run("7")):
            seen = para("A", equation.format("", "X"), more)
            for step in (replace("AX7", "x"), delete("AX7"), add("AX7", "x")):
                self.refused("target_not_unique", seen + para("AX7"), step)
                self.refused("target_not_plain", seen, step)

    def test_field_over_several_paragraphs_refused(self):
        whole = field("<w:r/></w:p>", para("entry"), "<w:p>")
        inner = f"<w:p>{whole}</w:p>" + para("behind")
        self.refused("target_not_plain", inner, replace("entry", "x"))
        self.refused("target_not_plain", inner, delete("entry"))
        self.refused("target_not_plain", inner, add("entry", "x"))
        self.refused("target_not_plain", inner, replace("behind", "x"))

    def test_target_half_inside_a_link_refused(self):
        inner = para("see ", f"<w:hyperlink>{run('this page')}</w:hyperlink>", " now")
        self.refused("target_not_plain", inner, replace("see this", "x"))
        doc = self.edited(inner, replace("this page", "that"))
        self.assertEqual(doc.element.body[0][1][0].find(W + "t").text, "that")


class ParagraphTests(Case):
    def test_named_paragraph_missing_or_twice_refused(self):
        for step in (delete, lambda text: add(text, "new")):
            self.refused("target_missing", para("one two"), step("one"))
            self.refused("target_not_unique", para("one") + para("one"), step("one"))

    def test_add_with_the_same_format(self):
        inner = para(run("a", BOLD), run("b", "<w:i/>"), props='<w:pStyle w:val="List"/>')
        doc = self.edited(inner + para("end"), add("ab", "new\nline", "same"))
        self.assertEqual(lines(doc), ["ab", "new\nline", "end"])
        new = doc.element.body[1]
        self.assertEqual(shape(new[0]), shape(document(inner).element.body[0][0]))
        self.assertEqual([child.tag for child in new[1].find(W + "rPr")], [W + "b"])

    def test_add_with_the_same_format_copies_no_text_between_elements(self):
        inner = f"<w:p><w:pPr><w:jc/></w:pPr>\n  <w:r><w:rPr>{BOLD}</w:rPr>\n  <w:t>a</w:t></w:r></w:p>"
        new = self.edited(inner, add("a", "b", "same")).element.body[1]
        self.assertEqual([new[0].tag, new[1][0].tag], [W + "pPr", W + "rPr"])
        self.assertEqual([new[0].tail, new[1][0].tail], [None, None])

    def test_add_plain_in_a_cell_and_later_steps_see_it(self):
        inner = table([cell(para(run("a", BOLD), props="<w:jc/>"))]) + para("end")
        doc = self.edited(inner, add("a", "new"), replace("new", "newer"), add("newer", "last"))
        self.assertEqual(lines(doc), ["a", "newer", "last", "end"])
        self.assertEqual([child.tag for child in doc.element.body.find(f".//{W}tc")[1]], [W + "r"])
        self.assertIsNone(doc.element.body.find(f".//{W}tc")[1][0].find(W + "rPr"))

    def test_symbol_is_no_silent_gap_in_the_paragraph_text(self):
        inner = para("A", '<w:r><w:sym w:font="Wingdings" w:char="F04A"/></w:r>', "B")
        for step in (add("AB", "x"), delete("AB"), replace("AB", "x")):
            self.refused("target_missing", inner, step)
        for step in (delete("A\ufffdB"), replace("\ufffd", "x")):
            self.refused("target_not_plain", inner, step)

    def test_add_in_a_control_or_behind_a_section_end_refused(self):
        self.refused("target_not_plain", f"<w:sdt><w:sdtContent>{para('a')}</w:sdtContent></w:sdt>", add("a", "b"))
        self.refused("target_not_plain", para("a", props="<w:sectPr/>"), add("a", "b"))

    def test_delete(self):
        doc = self.edited(para("a") + para("b", "<w:r><w:br/></w:r>", "c") + para("d"), delete("b\nc"))
        self.assertEqual(lines(doc), ["a", "d"])
        self.refused("target_missing", para("a") + para("b"), delete("b"), replace("b", "x"))

    def test_delete_of_more_than_text_refused(self):
        page = '<w:r><w:br w:type="page"/></w:r>'
        for part in ("<w:r><w:drawing/></w:r>", '<w:bookmarkStart w:id="1"/>', "<!-- note -->"):
            self.refused("target_not_plain", para("a", part), delete("a"))
        self.refused("target_not_plain", para("a", page), delete("a\n"))
        self.refused("target_not_plain", para("a", props="<w:sectPr/>"), delete("a"))
        self.refused("target_not_plain", f"<w:sdt><w:sdtContent>{para('a')}</w:sdtContent></w:sdt>", delete("a"))

    def test_delete_of_a_needed_paragraph_refused(self):
        one = table([cell(para("x"))])
        other = table([cell(para("y"))])
        self.refused("paragraph_needed", one + para("end"), delete("x"))
        self.refused("paragraph_needed", one + para("a") + other, delete("a"))
        self.refused("paragraph_needed", one + para("a") + '<w:bookmarkEnd w:id="1"/>' + other, delete("a"))
        self.refused("paragraph_needed", one + para("a") + "<w:sectPr/>", delete("a"))
        self.assertEqual(lines(self.edited(one + para("a") + para("b"), delete("a"))), ["x", "b"])


class CellTests(Case):
    def test_set_cell_keeps_its_format(self):
        inner = table([cell(para("a")), cell(para(run("b", BOLD), run("c", "<w:i/>"), props="<w:jc/>"))])
        doc = self.edited(inner + para("end"), put(1, 1, 2, "new\n2"))
        self.assertEqual(lines(doc), ["a", "new\n2", "end"])
        target = doc.element.body.findall(f".//{W}tc")[1][0]
        self.assertEqual([child.tag for child in target], [W + "pPr", W + "r"])
        self.assertEqual([child.tag for child in target[1].find(W + "rPr")], [W + "b"])
        self.assertEqual(shape(doc.element.body[0][1][0]), shape(document(inner).element.body[0][1][0]))

    def test_set_empty_cell_and_clear_one(self):
        empty = para(props=f"<w:rPr>{BOLD}</w:rPr>")
        inner = table([cell(empty), cell(para("b"))], [cell(para()), cell(para("<w:r/>"))])
        steps = put(1, 1, 1, "x"), put(1, 1, 2, ""), put(1, 2, 1, "y"), put(1, 2, 2, "z"), replace("x", "w")
        doc = self.edited(inner, *steps)
        self.assertEqual(lines(doc), ["w", "", "y", "z"])
        first = doc.element.body.find(f".//{W}r")
        self.assertEqual([child.tag for child in first.find(W + "rPr")], [W + "b"])

    def test_missing_table_row_or_column_refused(self):
        for position in ((2, 1, 1), (1, 2, 1), (1, 1, 2)):
            self.refused("target_missing", table([cell(para("a"))]), put(*position, "x"))

    def test_table_numbers(self):
        nested = table([cell(table([cell(para("in"))]), para("out"))])
        control = f"<w:sdt><w:sdtContent>{table([cell(para('held'))])}</w:sdtContent></w:sdt>"
        inner = nested + para("-") + control + para("-2") + table([cell(para("last"))])
        self.assertEqual(lines(self.edited(inner, put(3, 1, 1, "x")))[-1], "x")
        self.refused("target_missing", inner, put(4, 1, 1, "x"))
        self.refused("target_not_plain", inner, put(2, 1, 1, "x"))
        self.refused("target_not_plain", inner, put(1, 1, 1, "x"))

    def test_text_box_table_is_not_counted(self):
        box = f"<w:p><w:r><w:pict><w:txbxContent>{table([cell(para('in'))])}</w:txbxContent></w:pict></w:r></w:p>"
        self.assertEqual(lines(self.edited(box + table([cell(para("a"))]), put(1, 1, 1, "x")))[-1], "x")

    def test_merged_cells_refused(self):
        for mark in ('<w:gridSpan w:val="2"/>', '<w:vMerge w:val="restart"/>'):
            inner = table([cell(para("a"), props=mark), cell(para("b"))])
            self.refused("merged_cell", inner, put(1, 1, 2, "x"))
        self.refused("merged_cell", table([cell(para("a"), props="<w:gridSpan/>")]), put(1, 1, 1, "x"))
        for mark in ("<w:vMerge/>", '<w:vMerge w:val=""/>', '<w:hMerge w:val="1"/>'):
            self.refused("merged_cell", table([cell(para(), props=mark)]), put(1, 1, 1, "x"))
        for mark in ("<w:gridBefore/>", '<w:gridAfter w:val="1"/>'):
            self.refused("merged_cell", table([f"<w:trPr>{mark}</w:trPr>", cell(para("a"))]), put(1, 1, 1, "x"))

    def test_values_that_merge_nothing(self):
        row = '<w:trPr><w:gridBefore w:val="0"/><w:gridAfter w:val="0"/></w:trPr>'
        inner = table([row, cell(para("a"), props='<w:gridSpan w:val="1"/>')])
        self.assertEqual(lines(self.edited(inner, put(1, 1, 1, "x"))), ["x"])

    def test_row_or_cell_in_a_control_refused(self):
        held = "<w:sdt><w:sdtContent>{}</w:sdtContent></w:sdt>"
        inner = table([held.format(cell(para("a"))), cell(para("b"))])
        self.refused("target_not_plain", inner, put(1, 1, 1, "x"))

    def test_cell_with_more_than_one_plain_paragraph_refused(self):
        link = para(f"<w:hyperlink>{run('a')}</w:hyperlink>")
        for blocks in ((para("a"), para("b")), (para("a", "<w:r><w:drawing/></w:r>"),), (link,)):
            self.refused("target_not_plain", table([cell(*blocks)]), put(1, 1, 1, "x"))

    def test_empty_cell_with_a_hidden_format_refused(self):
        hidden = "<w:rPr><w:vanish/></w:rPr>"
        for block in (para(props=hidden), para(f"<w:r>{hidden}</w:r>")):  # the new text would be hidden too
            self.refused("target_not_plain", table([cell(block)]), put(1, 1, 1, "x"))


class PlaceTests(Case):
    """Properties count only where the steps read them, and text only as one reading."""

    def stopped(self, *inners):
        for inner in inners:
            for step in (delete("Z"), replace("a", "b"), put(1, 1, 1, "b")):
                with self.subTest(inner=inner[:80], op=step["op"]):
                    self.refused("target_not_plain", inner + para("Z") + table([cell(para("c"))]), step)

    def test_section_end_out_of_place_refused(self):
        end = "<w:sectPr/>"
        for inside in (
            f"<w:tcPr>{end}</w:tcPr>",
            f"<w:trPr>{end}</w:trPr>",
            f"<w:sdt><w:tcPr>{end}</w:tcPr></w:sdt>",
            f"<w:pPr>{end}</w:pPr>",
            f"<w:rPr>{end}</w:rPr>",
            f"<w:numPr>{end}</w:numPr>",
        ):
            self.stopped(para("a", props=inside))
        self.stopped(
            para(run("a", f"<w:sdt>{end}</w:sdt>")),
            para("a") + table([cell(para("b"), props=end)]),
            para("a", end),
            para("a", props="<w:keepNext/>").replace("</w:pPr>", f"</w:pPr><w:pPr>{end}</w:pPr>"),
            para("a", f"<w:pPr>{end}</w:pPr>"),
        )

    def test_merge_mark_out_of_place_refused(self):
        span = '<w:gridSpan w:val="2"/>'
        marks = f"<w:tcPr>{span}</w:tcPr>"
        for props in (f"<w:sdt>{marks}</w:sdt>", marks, f"<w:shd>{span}</w:shd>", f"<w:pPr>{span}</w:pPr>"):
            self.stopped(para("a") + table([cell(para("b"), props=props)]))
        self.stopped(
            para("a") + table([f"<w:tc><w:tcPr/>{marks}{para('b')}</w:tc>"]),
            para("a") + table([f"<w:tc>{para('b')}{marks}</w:tc>"]),
            para("a") + table([f"<w:trPr/><w:trPr>{span}</w:trPr>", cell(para("b"))]),
            para("a") + table([cell(para("b")), f"<w:trPr>{span}</w:trPr>"]),
            para("a", props="<w:vMerge/>"),
            para("a") + f"<w:tbl><w:tblPr/><w:tblPr/><w:tr>{cell(para('b'))}</w:tr></w:tbl>",
        )

    def test_repeated_or_late_run_format_refused(self):
        hidden = "<w:rPr><w:vanish/></w:rPr>"
        self.stopped(
            para(f"<w:r><w:rPr/>{hidden}<w:t>a</w:t></w:r>"),
            para(f"<w:r><w:t>a</w:t>{hidden}</w:r>"),
            para(f"<w:hyperlink>{hidden}{run('a')}</w:hyperlink>"),
        )

    def test_text_in_a_wrapper_under_properties_refused(self):
        extra = '<x:a xmlns:x="urn:x"><x:b>lost</x:b></x:a>'
        self.stopped(
            para("a") + table([cell(para("b"), props=extra)]),
            para("a") + table([f"<w:trPr>{extra}</w:trPr>", cell(para("b"))]),
            para("a", props=extra),
        )

    def test_blank_from_elsewhere_makes_a_paragraph_no_target(self):
        equation = para("A", "<m:oMath><m:r><m:t> </m:t></m:r></m:oMath>", "B")
        foreign = para("A", '<x:a xmlns:x="urn:x"> </x:a>', "B")  # not on the list: the whole document is refused
        for step in (delete("A B"), replace("A B", "C"), add("A B", "C")):
            self.refused("target_not_unique", equation + para("A B"), step)
            self.refused("target_not_plain", equation, step)
            self.refused("target_not_plain", foreign + para("A B"), step)

    def test_alternatives_with_an_equation_or_foreign_text_refused(self):
        for inside in (
            "<m:oMath><m:r><m:t> </m:t></m:r></m:oMath>",
            "<m:oMath><m:rad/></m:oMath>",
            '<x:a xmlns:x="urn:x">lost</x:a>',
        ):
            self.stopped(para("a", either(inside, "")), para("a", either("", inside)))

    def test_section_end_in_a_nested_body_refused(self):
        end = "<w:body><w:sectPr/></w:body>"
        self.stopped(
            para("a", props=end),
            para("a", props=f"<w:rPr>{end}</w:rPr>"),
            para("a", end),
            para("a") + table([cell(para("b"), props=end)]),
            para("a") + end,
        )

    def test_unknown_text_in_a_picture_of_an_alternative_refused(self):
        for inside in (
            '<w:drawing><x:a xmlns:x="urn:x">lost</x:a></w:drawing>',
            '<w:pict><x:a xmlns:x="urn:x"><x:b>lost</x:b></x:a></w:pict>',
            '<w:object><x:align xmlns:x="urn:x">left</x:align></w:object>',
            "<w:drawing><m:posOffset>12</m:posOffset></w:drawing>",
            "<w:pict><w:posOffset>12</w:posOffset></w:pict>",
        ):
            self.stopped(para("a", either(inside, "")), para("a", either("", inside)))

    def test_picture_text_of_word_in_an_alternative_stays_editable(self):
        sizes = "http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing"
        for inside in (
            f'<w:drawing><p:align xmlns:p="{PLACED}">left</p:align></w:drawing>',
            f'<w:drawing><s:pctWidth xmlns:s="{sizes}">0</s:pctWidth></w:drawing>',
            '<w:object><o:LinkType xmlns:o="urn:schemas-microsoft-com:office:office">Picture</o:LinkType></w:object>',
        ):
            doc = self.edited(para("a") + para(f"<w:r>{either(inside, '<w:pict/>')}</w:r>"), replace("a", "b"))
            self.assertEqual(lines(doc), ["b", ""])

    def test_blank_of_an_unknown_element_makes_a_paragraph_no_target(self):
        for blank in (
            "<w:other> </w:other>",
            "<w:r><w:other>\t</w:other></w:r>",
            '<w:r><w:other xml:space="preserve"> </w:other></w:r>',
            "<w:smartTag><w:other> </w:other></w:smartTag>",
        ):
            seen = "A\tB" if "\t" in blank else "A B"
            mixed = para("A", blank, "B")
            for step in (delete(seen), replace(seen, "C"), add(seen, "C")):
                with self.subTest(blank=blank, op=step["op"]):
                    self.refused("target_not_plain", mixed, step)
        laid_out = para("A", "<w:r> </w:r>", "<w:hyperlink>\n</w:hyperlink>", "B")
        self.assertEqual(lines(self.edited(laid_out, replace("AB", "C"))), ["C"])

    def test_text_element_in_properties_refused(self):
        equation = "<m:oMath><m:r><m:t> </m:t></m:r></m:oMath>"
        for lost in ("<m:t> </m:t>", "<m:t/>", equation, "<w:t> </w:t>", "<w:instrText> </w:instrText>"):
            self.stopped(
                para("a", props=lost),
                para("a", props=f"<w:rPr>{lost}</w:rPr>"),
                para(run("a", lost)),
                para("a") + table([cell(para("b"), props=lost)]),
            )

    def test_merge_mark_of_the_other_properties_refused(self):
        for mark in ("gridSpan", "vMerge", "hMerge"):
            self.stopped(para("a") + table([f'<w:trPr><w:{mark} w:val="1"/></w:trPr>', cell(para("b"))]))
        for mark in ("gridBefore", "gridAfter"):
            self.stopped(para("a") + table([cell(para("b"), props=f'<w:{mark} w:val="0"/>')]))

    def test_table_format_behind_a_row_refused(self):
        row = f"<w:tr>{cell(para('b'))}</w:tr>"
        for before in (row, f"<w:sdt><w:sdtContent>{row}</w:sdtContent></w:sdt>", f"<w:customXml>{row}</w:customXml>"):
            for late in ("<w:tblPr/>", "<w:tblGrid/>"):
                self.stopped(para("a") + f"<w:tbl>{before}{late}</w:tbl>")
        self.stopped(para("a") + f"<w:tbl><w:tblPr/>{row}<w:tblGrid/>{row}</w:tbl>")

    def test_table_format_outside_a_table_refused(self):
        for lost in ("<w:tblPr/>", "<w:tblGrid/>"):
            self.stopped(para("a") + lost, para("a") + table([cell(para("b") + lost)]))

    def test_field_in_the_code_of_a_field_is_no_target(self):
        simple = f'<w:fldSimple w:instr="PAGE">{run("1")}</w:fldSimple>'
        begin = '<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText>IF </w:instrText></w:r>'
        rest = field(run("B")).split("</w:r>", 1)[1]
        for inner in (field(run("1")), simple, f"<w:hyperlink>{field(run('1'))}</w:hyperlink>", begin + simple + rest):
            mixed = para("A", begin + inner + rest)
            names = ["AB", "A1BB"] if inner.endswith(rest) and inner != field(run("1")) else ["AB", "A1B"]
            for name in names:
                for step in (delete(name), replace(name, "C"), add(name, "C")):
                    with self.subTest(inner=inner[:60], name=name, op=step["op"]):
                        self.refused("target_not_unique", mixed + para(name), step)
                        self.refused("nested_field", mixed, step)
            self.refused("nested_field", mixed, replace("1", "2"))
            self.refused("nested_field", table([cell(mixed)]), put(1, 1, 1, "x"))

    def test_field_in_the_code_of_a_field_over_paragraphs(self):
        begin, rest = '<w:r><w:fldChar w:fldCharType="begin"/></w:r>', field().split("</w:r>", 1)[1]
        inner = para(begin) + para(field(run("1"))) + para("x", rest) + para("Z")
        for step in (replace("1", "2"), delete("1"), replace("Z", "Y")):  # a paragraph ends inside a field
            self.refused("target_not_plain", inner, step)
        in_result = para("a", field(run("b"), field(run("c"))))  # a table of contents: the inner field is in the result
        self.refused("target_not_plain", in_result, delete("abc"))

    def test_text_hidden_by_a_style_is_no_target(self):
        base = '<w:basedOn w:val="{}"/>'
        styles = (
            style("H", HIDE)
            + style("On", '<w:rPr><w:vanish w:val="true"/></w:rPr>')
            + style("Child", base.format("H"))
            + style("Grand", base.format("Child") + "<w:rPr><w:b/></w:rPr>")
            + style("P", HIDE, "paragraph")
            + style("PChild", base.format("P"), "paragraph")
        )
        used = [para("A", run("H", f'<w:rStyle w:val="{name}"/>'), "B") for name in ("H", "On", "Child", "Grand")]
        used.append(para("A", "<w:hyperlink>" + run("H", '<w:rStyle w:val="H"/>') + "</w:hyperlink>", "B"))
        shown = [f"<w:r>{SHOW}<w:t>{text}</w:t></w:r>" for text in "AB"]
        marks = [f'<w:pStyle w:val="{name}"/>{SHOW}' for name in ("P", "PChild")]  # the end mark itself is shown
        used += [para(shown[0], "H", shown[1], props=mark) for mark in marks]
        for mixed in used:
            for step in (delete("AB"), replace("AB", "C"), add("AB", "C")):
                with self.subTest(mixed=mixed[:200], op=step["op"]):
                    self.refused("target_not_unique", mixed + para("AB"), step, styles=styles)
                    self.refused("target_not_plain", mixed, step, styles=styles)
        for props in ('<w:pStyle w:val="P"/>', '<w:pStyle w:val="PChild"/>'):
            self.refused("target_not_plain", table([cell(para(props=props))]), put(1, 1, 1, "x"), styles=styles)
        empty = para('<w:r><w:rPr><w:rStyle w:val="Child"/></w:rPr></w:r>')
        self.refused("target_not_plain", table([cell(empty)]), put(1, 1, 1, "x"), styles=styles)

    def test_text_hidden_by_the_default_paragraph_style_is_no_target(self):
        for on in ("1", "true"):
            styles = style("Normal", HIDE, "paragraph", f' w:default="{on}"')
            self.refused("target_not_plain", para("a"), delete("a"), styles=styles)
        styles = style("Normal", HIDE, "paragraph", ' w:default="0"') + style("C", HIDE)
        self.assertEqual(lines(self.edited(para("a"), replace("a", "b"), styles=styles)), ["b"])

    def test_unknown_paragraph_style_counts_as_a_hiding_default_style(self):
        styles = style("Normal", HIDE, "paragraph", ' w:default="1"') + style("Own", SHOW, "paragraph")
        unknown = para("a", props='<w:pStyle w:val="Gone"/>')
        for step in (delete("a"), replace("a", "b"), add("a", "b")):
            self.refused("target_not_plain", unknown, step, styles=styles)
        known = para("a", props='<w:pStyle w:val="Own"/>')
        self.refused("target_not_plain", known, replace("a", "b"), styles=styles)  # a default style that hides

    def test_two_hiding_styles_count_with_and_without_the_text(self):
        styles = style("H", HIDE) + style("P", HIDE, "paragraph")
        shown = [f"<w:r>{SHOW}<w:t>{text}</w:t></w:r>" for text in "AB"]
        mixed = para(shown[0], run("H", '<w:rStyle w:val="H"/>'), shown[1], props=f'<w:pStyle w:val="P"/>{SHOW}')
        for name in ("AB", "AHB"):
            self.refused("target_not_unique", mixed + para(name), delete(name), styles=styles)
            self.refused("target_not_plain", mixed, delete(name), styles=styles)

    def test_style_that_does_not_hide_stays_editable(self):
        base = '<w:basedOn w:val="H"/>'
        styles = (
            style("H", HIDE)
            + style("Shown", base + SHOW)
            + style("Below", '<w:basedOn w:val="Shown"/>')
            + style("Bold", "<w:rPr><w:b/></w:rPr>")
            + style("List", "<w:pPr/>", "paragraph")
        )
        for name in ("Bold", "Unknown"):
            inner = para(run("a", f'<w:rStyle w:val="{name}"/>'), props='<w:pStyle w:val="List"/>')
            self.assertEqual(lines(self.edited(inner, replace("a", "b"), styles=styles)), ["b"])
        for name in ("Shown", "Below"):  # Word may toggle the two values: not sure what it shows
            inner = para(run("a", f'<w:rStyle w:val="{name}"/>'))
            self.refused("target_not_plain", inner, replace("a", "b"), styles=styles)
            self.edited(para("a"), replace("a", "b"), styles=styles)  # the style is not in use
        own = para(run("a", '<w:rStyle w:val="H"/><w:vanish w:val="0"/>'))
        self.assertEqual(lines(self.edited(own, replace("a", "b"), styles=styles)), ["b"])

    def test_style_chain_that_cannot_be_read_refused(self):
        for styles in (
            style("A", '<w:basedOn w:val="A"/>'),
            style("A", '<w:basedOn w:val="B"/>') + style("B", '<w:basedOn w:val="A"/>'),
            style("A", '<w:basedOn w:val="Gone"/>'),
            style("A", "<w:basedOn/>"),
            style("A") + style("A", HIDE),
            "<w:style/>",
        ):
            with self.subTest(styles=styles):
                self.refused("bad_input:document", para("a"), delete("a"), styles=styles)

    def test_what_word_writes_stays_editable(self):
        fonts = '<w:rFonts w:ascii="Cambria Math"/>'
        placed = (
            f"<w:sdt><w:sdtPr><w:rPr>{BOLD}</w:rPr></w:sdtPr><w:sdtEndPr><w:rPr/></w:sdtEndPr><w:sdtContent>"
            f"{para('s', props='<w:rPr/><w:sectPr/>')}</w:sdtContent></w:sdt>"
            f"<w:p>\n  <w:pPr>\n    <w:rPr/>\n  </w:pPr>\n  {run('a', BOLD)}\n</w:p>{para('Z')}"
            f"<w:p><m:oMath><m:r><m:rPr/><w:rPr>{fonts}</w:rPr><m:t>x</m:t></m:r></m:oMath></w:p>"
            f"<w:p><w:r>{either(f'<w:drawing>{POSITION}</w:drawing>', '<w:pict/>')}</w:r></w:p>"
            '<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid><w:tr><w:tblPrEx/>'
            f"<w:trPr><w:cantSplit/></w:trPr>{cell(para('c'), props='<w:tcW/>')}</w:tr></w:tbl>"
            '<w:tbl><w:bookmarkStart w:id="1"/><w:tblPr/><w:tr><w:tc><w:p/></w:tc></w:tr></w:tbl><w:p/><w:sectPr/>'
        )
        doc = self.edited(placed, replace("a", "b"), put(1, 1, 1, "d"), delete("Z"))
        self.assertEqual([line for line in lines(doc) if line], ["s", "b", "d"])


MARK = "<w:rPr><w:vanish/><w:specVanish/></w:rPr>"  # the end mark Word writes for a style separator
BEGIN = '<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText>PAGE</w:instrText></w:r>'


class LineTests(Case):
    """What joins, hides or stacks text is not on the list of the editor and stops the whole document."""

    def stopped(self, inner, *names, styles=None):
        """Every edit is refused: on the text itself, on the parts of it, and on plain text far from it."""
        body = inner + para("Z") + table([cell(para("c"))]) + para("end")
        steps = [put(1, 1, 1, "x")]
        for name in ("Z", *names):
            steps += [delete(name), replace(name, "x"), add(name, "x")]
        for step in steps:
            with self.subTest(inner=inner[:80], step=step):
                self.refused("target_not_plain", body, step, styles=styles)

    def test_drop_cap_refused(self):
        for kind in ("drop", "margin"):
            cap = f'<w:framePr w:dropCap="{kind}" w:lines="3" w:wrap="around"/>'
            dear = para("D", props=cap) + para("ear reader")
            self.stopped(dear, "D", "ear reader")
            self.stopped(dear + para("Dear reader"), "Dear reader")
            self.stopped(dear + para("Dear Bob"), "Dear")
            self.stopped(para("P", props=cap) + para("aris is large.") + para("We left Paris."), "Paris")
        self.stopped(para("a", props='<w:framePr w:w="2000" w:hAnchor="page"/>') + para("b"), "a", "b")  # a text frame

    def test_phonetic_guide_refused(self):
        def ruby(small, base):
            parts = f"<w:rubyPr/><w:rt>{run(small)}</w:rt><w:rubyBase>{run(base)}</w:rubyBase>"
            return f"<w:r><w:ruby>{parts}</w:ruby></w:r>"

        guides = ruby("tk", "XY") + ruby("dg", "ZQ")
        self.stopped(para("at ", guides, " now") + para("XYZQ"), "XYZQ")
        self.stopped(para(guides) + para("XYZQ"), "XYZQ")
        self.stopped(para(ruby("", "")))

    def test_hidden_paragraph_mark_refused(self):
        styles = style("H", HIDE) + style("P", HIDE, "paragraph") + style("C", '<w:basedOn w:val="P"/>', "paragraph")
        marks = [MARK, HIDE, "<w:rPr><w:specVanish/></w:rPr>", '<w:rPr><w:vanish w:val="1"/></w:rPr>']
        marks += ['<w:rPr><w:rStyle w:val="H"/></w:rPr>', '<w:pStyle w:val="P"/>', '<w:pStyle w:val="C"/>']
        for mark in marks:
            head = para(f"<w:r>{SHOW}<w:t>Head</w:t></w:r>", props=mark)
            self.stopped(head + para("Body") + para("HeadBody"), "HeadBody", "Head", "Body", styles=styles)
            content = f"<w:sdt><w:sdtContent>{head}</w:sdtContent></w:sdt>"
            self.stopped(content + para("Body"), "Body", styles=styles)
            self.stopped(table([cell(para("d")), cell(head)]) + para("Body"), "Body", styles=styles)

    def test_hidden_text_before_a_hidden_mark_refused(self):
        self.stopped(para(run("a", "<w:vanish/>"), props=HIDE) + para("aa"), "aa")
        secret = para(run("secret", "<w:vanish/>"), props=HIDE)
        body = secret + para("Body") + para("Next") + para("secretNext")
        self.stopped(body, "Body", "secretNext")
        self.refused("target_not_plain", body, delete("Body"), delete("secretNext"))

    def test_paragraph_that_ends_inside_a_field_refused(self):
        self.stopped(para("a", BEGIN) + para("b"), "a", "b")
        self.stopped(para(BEGIN) * 50)
        self.stopped(para("b", '<w:r><w:fldChar w:fldCharType="end"/></w:r>'), "b")
        box = f"<w:r><w:pict><v:textbox xmlns:v='urn:schemas-microsoft-com:vml'><w:txbxContent>{para(BEGIN)}"
        self.stopped(para(box + "</w:txbxContent></v:textbox></w:pict></w:r>"))

    def test_field_depth_is_capped(self):
        def nested(number):
            inner = run("1")
            for _ in range(number):
                inner = field(inner)
            return para(inner) + para("Z")

        doc = self.edited(nested(docx_edit.MAX_FIELDS), replace("Z", "Y"))
        self.assertEqual(lines(doc)[-1], "Y")
        self.stopped(nested(docx_edit.MAX_FIELDS + 1))

    def test_hidden_text_and_a_field_result_count_together(self):
        mixed = para("A", run("H", "<w:vanish/>"), field(run("7")), "B")
        for name in ("AH7B", "A7B"):
            for step in (delete(name), replace(name, "x"), add(name, "x")):
                self.refused("target_not_unique", mixed + para(name), step)
                self.refused("target_not_plain", mixed, step)

    def test_style_is_looked_up_once_per_paragraph(self):
        calls = []

        class Counting(DocxElement):
            def makeelement(self, tag, attrib):
                return Counting(tag, attrib)

            def __deepcopy__(self, memo):
                return twin(self, Counting)

            def find(self, *args, **kwargs):
                calls.append(self.tag.rsplit("}")[-1] == "p")
                return super().find(*args, **kwargs)

        counts = []
        for number in (5, 50):
            doc = document(para("a", "<w:r/>" * number))
            doc.element.body = twin(doc.element.body, Counting)
            calls.clear()
            self.assertEqual(docx_edit.apply_steps(doc, [replace("a", "b")]), docx_edit.Edited(1))
            counts.append(sum(calls))
        self.assertGreater(counts[0], 0)
        self.assertEqual(counts[0], counts[1])

    def test_alternatives_in_the_styles_part_refused(self):
        hiding = style("P", HIDE, "paragraph")
        for styles in (either(hiding, ""), either("", hiding), style("P", either(HIDE, ""), "paragraph")):
            self.stopped(para("a", props='<w:pStyle w:val="P"/>'), "a", styles=styles)

    def test_marks_and_runs_in_the_wrong_place_refused(self):
        bookmark = '<w:bookmarkStart w:id="1" w:name="x"/>'
        self.stopped(para("a", props=bookmark), "a")
        self.stopped(run("loose") + para("loose"), "loose")
        self.stopped(table([cell(run("loose"), para("loose"))]), "loose")
        self.stopped("<w:hyperlink>" + run("a") + "</w:hyperlink>")

    def test_later_cell_of_a_merge_with_any_text_refused(self):
        for merge in ("vMerge", "hMerge"):
            for part in ("<w:noBreakHyphen/>", "<w:tab/>", "<w:br/>", '<w:sym w:font="A" w:char="F041"/>', "<w:t>-</w:t>"):
                rows = [cell(para("top"), props=f'<w:{merge} w:val="restart"/>')]
                rows = rows, [cell(para(f"<w:r>{part}</w:r>"), props=f"<w:{merge}/>")]
                for step in (add("-", "NEW"), replace("Z", "x")):
                    with self.subTest(merge=merge, part=part[:40], op=step["op"]):
                        self.refused("target_not_plain", table(*rows) + para("Z"), step)

    def test_result_that_word_does_not_show_refused(self):
        for name in ("SET x 1", "ASK x", "XE x", "TC x", "TA x", "RD x", "NEXT"):
            code = f"<w:r><w:instrText>{name}</w:instrText></w:r>"
            shown = field(run("res")).replace("<w:r><w:instrText>PAGE</w:instrText></w:r>", code)
            mark = BEGIN.replace("PAGE", name) + '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
            simple = f'<w:fldSimple w:instr="{name}">{run("res")}</w:fldSimple>'
            for inner in (shown, simple):
                with self.subTest(name=name, inner=inner[:40]):
                    self.refused("target_not_plain", para("a", inner, "b") + para("ab"), delete("ab"))
            with self.subTest(name=name, result=False):  # as Word writes an index entry
                self.edited(para("a", mark) + para("Z"), delete("Z"))

    def test_text_that_looks_the_same_counts(self):
        caps = '<w:style w:type="paragraph" w:styleId="C"><w:rPr><w:caps/></w:rPr></w:style>'
        caps += '<w:style w:type="paragraph" w:styleId="S"><w:basedOn w:val="C"/></w:style>'
        by_style = '<w:pStyle w:val="S"/>'
        for one, two, styles in (
            (para(run("total", "<w:caps/>")), "TOTAL", None),
            (para(run("total", "<w:smallCaps/>")), "TOTAL", None),
            (para(run("bilgi", "<w:caps/>")), "B\u0130LG\u0130", None),
            (para("total", props=by_style), "TOTAL", caps),
            (para("a\nb"), "a b", None),
            (para("a\u00a0b"), "a b", None),
            (para("ab\u200bcd"), "abcd", None),
            (para("ab\u00adcd"), "abcd", None),
        ):
            for step in (delete(two), replace(two, "x"), add(two, "x")):
                with self.subTest(two=two, one=one[:60], op=step["op"]):
                    self.refused("target_not_unique", one + para(two), step, styles=styles)
        both = para(run("total", "<w:caps/>"), " TOTAL")
        self.refused("target_not_unique", both, replace("TOTAL", "x"))
        self.edited(para("total") + para("TOTAL"), delete("TOTAL"))  # no capitals format: they look different
        self.edited(para("total") + para("TOTAL"), delete("TOTAL"), styles=caps)  # the style is not in use

    def test_field_name_is_read_from_its_code_alone(self):
        data = "<w:fldData>PAGE </w:fldData>"
        begin = f'<w:r><w:fldChar w:fldCharType="begin">{data}</w:fldChar></w:r>'
        rest = '<w:r><w:instrText>{}</w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        rest += run("7") + '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        for name in ("ADVANCE \\l 99", "PAGE"):  # also with a good name: the data is not on the list
            self.stopped(para("a", begin, rest.format(name)), "a")
        self.stopped(para("a", f'<w:fldSimple w:instr="PAGE">{data}{run("7")}</w:fldSimple>'), "a")
        plain = '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        for before in (run("PAGE "), "<m:oMath><m:r><m:t>PAGE </m:t></m:r></m:oMath>"):
            self.stopped(para("a", plain, before, rest.format("ADVANCE")), "a")
        begin, silent = (plain + f"<w:r><w:instrText>{code}</w:instrText></w:r>" for code in ("PA", "TC x"))
        inner = silent + '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        self.stopped(para("a", begin, inner, rest.format("GE")), "a")  # a field splits the name
        self.edited(para("a", plain, rest.format("PAGE")) + para("Z"), delete("Z"))

    def test_field_code_outside_a_field_refused(self):
        for text in ("KEEP", ""):
            code = f"<w:r><w:instrText>{text}</w:instrText></w:r>"
            simple = f'<w:fldSimple w:instr="PAGE">{code}{run("7")}</w:fldSimple>'
            for part in (code, field(code, run("7")), simple):
                self.stopped(para("a", part), "a")

    def test_field_that_word_fills_anew_refused(self):
        simple = '<w:fldSimple w:instr="PAGE"{}>' + run("7") + "</w:fldSimple>"
        for value in ("1", "true", "on"):
            dirty = f' w:dirty="{value}"'
            self.stopped(para("a", simple.format(dirty)), "a")
            begin = field(run("7")).replace('"begin"', f'"begin"{dirty}')
            self.stopped(para("a", begin), "a")
        self.stopped(para("a", '<w:fldSimple w:instr="PAGE"/>'), "a")
        for value in ("0", "false"):
            dirty = f' w:dirty="{value}"'
            self.edited(para("a", simple.format(dirty)) + para("Z"), delete("Z"))
            begin = field(run("7")).replace('"begin"', f'"begin"{dirty}')
            self.edited(para("a", begin) + para("Z"), delete("Z"))

    def test_accent_in_its_own_character_counts(self):
        one, two = "Cafe\u0301", "Caf\u00e9"
        for here, there in ((one, two), (two, one)):
            for step in (delete(here), replace(here, "x"), add(here, "x")):
                self.refused("target_not_unique", para(here) + para(there), step)
        self.refused("target_missing", para(one + " bar"), replace("Cafe", "x"))
        for inner, text in (  # the one place that counts is not the one that would be written
            (para(f"le {one} noir, le\u00a0Cafe vert"), "le Cafe"),
            (para("Resume\u0301 and ", run("resume", "<w:smallCaps/>")), "Resume"),
            (para("le Cafe\u200b\u0301 noir, le\u00a0Cafe vert"), "le Cafe"),
            (para("the m\u0303 sign"), "m"),  # no single character for these two
            (para("the m\u0303 sign"), "\u0303 sign"),
            (para("le \u1112\u1161\u11ab, le\u00a0\u1112\u1161 x"), "le \u1112\u1161"),
        ):
            self.refused("target_missing", inner, replace(text, "x"))
        self.edited(para("the m\u0303 sign"), replace("m\u0303", "x"))
        doc = self.edited(para("a b"), replace("a", one))
        self.assertEqual(lines(doc), [one + " b"])  # written as it was given

    def test_symbol_counts_as_any_character(self):
        symbol = '<w:r><w:sym w:font="Symbol" w:char="F02B"/></w:r>'
        for step in (delete("a+b"), replace("a+b", "x"), add("a+b", "x")):
            self.refused("target_not_unique", para("a", symbol, "b") + para("a+b"), step)
        self.edited(para("a", symbol, "c") + para("a+b"), delete("a+b"))

    def test_list_number_counts(self):
        number = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="{}"/></w:numPr>'
        by_style = '<w:pStyle w:val="{}"/>'
        styles = style("L", f"<w:pPr>{number.format(1)}</w:pPr>", "paragraph")
        styles += style("M", '<w:basedOn w:val="L"/>', "paragraph")
        styles += style("N", f'<w:basedOn w:val="L"/><w:pPr>{number.format(0)}</w:pPr>', "paragraph")
        for props in (number.format(1), by_style.format("L"), by_style.format("M")):
            for step in (delete("1st"), replace("1st", "x"), add("1st", "x")):
                self.refused("target_not_unique", para("st", props=props) + para("1st"), step, styles=styles)
        for text in ("1. Item", "a) Item", "2.1 Item"):
            self.refused("target_not_unique", para("Item", props=number.format(1)) + para(text), delete(text))
        off = (number.format(0), by_style.format("N"), by_style.format("L") + number.format(0))
        for props in off:
            self.edited(para("st", props=props) + para("1st"), delete("1st"), styles=styles)
        self.edited(para("one", props=number.format(1)) + para("two", props=number.format(1)), delete("one"))
        for item, text, find in (  # a sign that ends a word or a sentence is no bullet
            ("elma", "armut, elma ve muz", ", elma"),
            ("The end", "Done. The rest", ". The"),
        ):
            self.edited(para(item, props=number.format(1)) + para(text), replace(find, "x"))
        for text in ("\u2022 Item", "- Item", "1 Item", "1) Item", "(1) Item", "2.1. Item"):
            self.refused("target_not_unique", para("Item", props=number.format(1)) + para(text), delete(text))
        default = styles.replace('w:styleId="L"', 'w:default="1" w:styleId="L"')
        self.refused("target_not_unique", para("st") + para("1st"), delete("1st"), styles=default)

    def test_note_number_counts(self):
        for name in ("footnote", "endnote"):
            note = f'<w:r><w:{name}Reference w:id="2"/></w:r>'
            for part, text in ((note, "A1B"), (note + note, "A12B")):
                for step in (delete(text), replace(text, "x"), add(text, "x")):
                    self.refused("target_not_unique", para("A", part, "B") + para(text), step)
            self.edited(para("A", note, "C") + para("A1B"), delete("A1B"))
            self.edited(para("A", note, "B") + para("12"), delete("12"))  # a number alone is none of the text
            hidden = note.replace("<w:r>", "<w:r><w:rPr><w:vanish/></w:rPr>")
            self.edited(para("A", hidden, "B") + para("A1B"), delete("A1B"))

    def test_list_number_of_four_digits_counts(self):
        listed = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>'
        for text in ("1000. Item", "1000) Item", "32767. Item", "2.1000 Item"):
            for step in (delete(text), replace(text, "x"), add(text, "x")):
                self.refused("target_not_unique", para("Item", props=listed) + para(text), step)
        self.edited(para("Item", props=listed) + para("100000. Item"), delete("100000. Item"))  # no list counts so far
        self.edited(para("Item") + para("1000. Item"), delete("1000. Item"))

    def test_year_at_line_start_is_not_a_label(self):
        listed = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>'
        for text in ("1000. Item", "(1000) Item", "999 Item"):  # these may still be the label of a list
            self.refused("target_not_unique", para("Item", props=listed) + para(text), delete(text))
        for text in ("2024 Item", "12345 Item", "2024\u00a0Item"):
            for step in (delete(text), replace(text, "x"), add(text, "x")):
                self.edited(para("Item", props=listed) + para(text), step)
            self.refused("target_not_unique", para(text) + para(text), delete(text))

    def test_decimal_weight_is_not_a_label(self):
        listed = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>'
        for number, rest in (("2.1000 ", "Item"), ("2.1 ", "kgs"), ("2.1 ", "g-force"), ("2.1. ", "kg"), ("2.1.3 ", "kg"),
                             ("2 ", "kg"), ("2.1 ", "G protein")):
            with self.subTest(number + rest):
                body = para(rest, props=listed) + para(number + rest)
                self.refused("target_not_unique", body, delete(number + rest))
        for number in ("2.1000 ", "2.5 ", "2.5"):
            for rest in ("kg", "KG", "mg of salt", "g of salt"):
                for step in (delete(number + rest), replace(number + rest, "x"), add(number + rest, "x")):
                    with self.subTest(number + rest):
                        self.edited(para(rest, props=listed) + para(number + rest), step)

    def label_cases(self, kept, free):
        """kept, free: (what may be the label, the rest). The list item is the rest alone, as Word stores it."""
        listed = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>'
        for cases, seen in ((kept, True), (free, False)):
            for label, rest in cases:
                text = label + rest
                for step in (delete(text), replace(text, "x"), add(text, "x")):
                    with self.subTest(text, op=step["op"]):
                        for body in (para(rest, props=listed) + para(text), para(text) + para(rest, props=listed)):
                            if seen:
                                self.refused("target_not_unique", body, step)
                            else:
                                self.edited(body, step)

    def test_real_list_label_is_still_seen(self):
        self.label_cases(kept=(
            ("2. ", "5 kg"), ("2) ", "2024-2025"), ("2.5 ", "cmyk"), ("2.5 ", "m-files"), ("2.5 ", "ML models"),
            ("2.5 ", "TL loans"), ("2.5 ", "%50 off"), ("2.5. ", "cm"), ("2.5.1 ", "cm"), ("2", ",5 kgs"), ("2", ",5 Item"),
            ("12.13.2024 ", "Item"), ("32.12.2024 ", "Item"), ("0.12.2024 ", "Item"), ("12.3.24 ", "Item"),
            ("12.3.2024.1 ", "Item"), ("12.3.20245 ", "Item"), ("12.3.1000 ", "Item"), ("2024", "-Item"),
            ("2024", "-20255"), ("2024", "-5 Item"), ("12", "/13/2024"), ("12", "-5 Item"), ("12", "-3/2024"),
            ("1", "/2 Item"), ("12", "/03/245 Item"), ("12", "-03-20245 Item"), ("3 ", "March 2024"),
        ), free=())

    def test_amount_with_unit_is_no_label(self):
        units = ("kg", "cm", "TL", "%", "\u20ac", "$", "\u20ba")
        free = [("2", f",5{blank}{unit}") for blank in ("", " ", "\u00a0") for unit in units]
        free += [("2", ",5 KG of salt"), ("2", ",5 kg, dry"), ("1.000", ",50 TL"), ("12", ",75 mL")]
        free += [("2.5 ", unit) for unit in ("cm", "mm of snow", "m", "km", "ml", "l")]
        self.label_cases(kept=(), free=free)

    def test_year_range_and_date_are_no_label(self):
        ranges = [("2024", f"{sign}2025 plan") for sign in ("-", "\u2010", "\u2013", "\u2014", "/", " - ")]
        ranges += [("2024", "-25 season"), ("1999", "-2001"), ("(2024", "-2025) plan")]
        dates = [("12.03.2024 ", "plan"), ("1.5.2024 ", "plan"), ("31.12.1999", ": closed"), ("12.03.2024. ", "Closed")]
        dates += [("12", "/03/2024 plan"), ("12", "-03-2024 plan"), ("12", "/03/24 plan"), ("2024", "-03-12 plan")]
        self.label_cases(kept=(), free=ranges + dates)

    def test_unit_that_goes_on_is_a_label(self):
        self.label_cases(kept=(
            ("2.5 ", "l\u2019introduction"), ("2.5 ", "m'lik kablo"), ("2.5 ", "m.\u00d6. d\u00f6nemi"),
            ("2.5 ", "l'"), ("2.5 ", "m\u2019 Item"), ("2.5 ", "m/s"), ("2.5 ", "g\u2014Item"), ("2.5 ", "kg,Item"),
            ("2.5 ", "m)Item"), ("2.5 ", "m\u0308 Item"), ("2", ",5 m'lik kablo"), ("2", ",5 kg.Item"), ("2", ",5 %'lik"),
        ), free=(
            ("2.5 ", "m. Item"), ("2.5 ", "kg, dry"), ("(2.5 ", "m) Item"), ("2.5 ", "l."), ("2", ",5 kg\u2026 Item"),
            ("2", ",5 kg\u201c Item"), ("2024", "-2025\u203a plan"),
        ))

    def test_thousands_group_has_three_digits(self):
        self.label_cases(kept=(
            ("2.5.1", ",5 kg"), ("2.5", ",5 kg"), ("2.50", ",5 kg"), ("2.5000", ",5 kg"), ("2.500.1", ",5 kg"),
            ("2000.500", ",5 kg"),
        ), free=(("2.500", ",5 kg"), ("2.500.000", ",50 TL"), ("2500", ",5 kg")))

    def test_year_range_is_a_whole_token(self):
        self.label_cases(kept=(
            ("2024", "-25th item"), ("2024", "-03-99"), ("2024", "-2025th item"), ("2024", "-25.1 Item"),
            ("2024", "-2025'te"), ("2024", "/25-Item"), ("2024", "-13-01 Item"), ("2024", "-02-30 Item"),
            ("2024", "-03/12 Item"), ("2024", "-03-12a Item"), ("2024", "-03-12-1 Item"),
        ), free=(
            ("2024", "- 2025 plan"), ("2024", "-25, season"), ("2024", "-2025"), ("2024", "-02-29 plan"),
            ("2024", "/03/12: closed"),
        ))

    def test_date_is_whole_and_in_the_calendar(self):
        self.label_cases(kept=(
            ("31.02.2024 ", "Item"), ("31.04.2024 ", "Item"), ("29.02.2023 ", "Item"), ("29.02.1900 ", "Item"),
            ("31", "/11/2024 Item"), ("29", "-02-23 Item"), ("12.00.2024 ", "Item"),
            ("12.03.2024", "a Item"), ("12.03.2024", "'te Item"), ("12.03.2024", "-Item"), ("12.03.2024.", "Item"),
            ("12", "/03/24.1 Item"), ("12", "/03/24a Item"), ("12", "/03/2024/1 Item"), ("12", "-03/2024 Item"),
        ), free=(
            ("29.02.2024 ", "plan"), ("29.02.2000 ", "plan"), ("30.04.2024 ", "plan"), ("31", "/12/24, closed"),
            ("29", "-02-24 plan"), ("(12.03.2024", ") plan"),
        ))

    def test_note_number_of_four_digits_counts(self):
        for name in ("footnote", "endnote"):
            note = f'<w:r><w:{name}Reference w:id="2"/></w:r>'
            for text in ("A1000B", "A32767B"):
                for step in (delete(text), replace(text, "x"), add(text, "x")):
                    self.refused("target_not_unique", para("A", note, "B") + para(text), step)
            self.edited(para("A", note, "B") + para("A100000B"), delete("A100000B"))

    def test_note_number_in_brackets_counts(self):
        note = '<w:r><w:endnoteReference w:id="2"/></w:r>'
        for one, two in ("[]", "()"):
            text = f"{one}1{two}"
            for inner in (para(one, note, two), para(f"see {one}", note, f"{two}.")):
                self.refused("target_not_unique", inner + para(text), replace(text, "x"))
            for step in (delete(text), add(text, "x")):
                self.refused("target_not_unique", para(one, note, two) + para(text), step)
            self.edited(para("A", note, "B") + para(text), replace(text, "x"))
        self.edited(para("A", note, ".") + para("1."), replace("1.", "x"))  # no brackets: a number alone

    def test_list_item_that_is_only_a_sign_counts(self):
        listed = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>'
        for text in ("1. -", "a) \u2014", "\u2022 ?"):
            for step in (delete(text), replace(text, "x"), add(text, "x")):
                self.refused("target_not_unique", para(text[-1], props=listed) + para(text), step)
        for text in ("1.", "12"):  # a number alone is not the text of a list item
            self.edited(para("Item", props=listed) + para(text), replace(text, "x"))

    def test_greek_capitals_with_accents_in_their_own_characters_count(self):
        small, apart = "\u1fb4", "\u03b1\u0345\u0301"  # one letter, whole and in parts
        for here, there in ((small, apart), (apart, small)):
            inner = para(run(here, "<w:caps/>")) + para(run(there, "<w:caps/>"))
            for step in (delete(here), replace(here, "x"), add(here, "x")):
                self.refused("target_not_unique", inner, step)

    def test_text_shown_in_another_order_refused(self):
        for sign in "\u202d\u202e":
            self.stopped(para(f"{sign}ba"), "ab")
            self.refused("target_not_plain", para("a"), replace("a", f"{sign}x"))

    def test_capitals_count_where_they_are(self):
        styles = style("P", "<w:rPr><w:caps/></w:rPr>", "paragraph") + style("R", "<w:rPr><w:caps/></w:rPr>")
        for far in (para("far", props='<w:pStyle w:val="P"/>'), para(run("far", '<w:rStyle w:val="R"/>'))):
            self.edited(far + para("total") + para("TOTAL"), delete("TOTAL"), styles=styles)
        near = para(run("total", '<w:rStyle w:val="R"/>'))
        self.refused("target_not_unique", near + para("TOTAL"), delete("TOTAL"), styles=styles)
        near, styles = table([cell(para("total"))]) + para("Z"), style("T", "<w:rPr><w:caps/></w:rPr>", "table")
        self.edited(near + para("TOTAL"), delete("TOTAL"), styles=styles)  # the style is not in use
        near = near.replace("<w:tblPr/>", '<w:tblPr><w:tblStyle w:val="T"/></w:tblPr>')
        self.refused("target_not_unique", near + para("TOTAL"), delete("TOTAL"), styles=styles)

    def test_alternatives_in_an_unused_style_refused(self):
        inner = either("<w:rPr><w:b/></w:rPr>", "<w:rPr/>")
        for kind in ("character", "paragraph", "table"):
            self.refused("target_not_plain", para("a"), replace("a", "b"), styles=style("U", inner, kind))

    def test_note_mark_of_its_own_refused(self):
        for name in ("footnote", "endnote"):
            for value in ("1", "true"):
                mark = f'<w:r><w:{name}Reference w:customMarkFollows="{value}" w:id="2"/><w:t>*</w:t></w:r>'
                inner = para("body", mark, " end")
                for text in ("*", "body", " end", "body* end"):
                    for step in (replace(text, ""), replace(text, "x"), delete("body* end"), add("body* end", "x")):
                        self.refused("target_not_plain", inner, step)
                self.refused("target_not_unique", inner + para("body* end"), delete("body* end"))
                self.assertEqual(lines(self.edited(inner + para("c"), replace("c", "d")))[1], "d")
            counted = mark.replace('"true"', '"0"')
            self.edited(para("body", counted), replace("body", "x"))

    def test_other_names_not_on_the_list_refused(self):
        words = 'xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml"'
        for part in (
            f'<w:bdo w:val="rtl">{run("ab")}</w:bdo>',
            f'<w:dir w:val="rtl">{run("ab")}</w:dir>',
            run("a", '<w:fitText w:val="10"/>'),
            run("a", '<w:eastAsianLayout w:combine="1"/>'),
            run("a", "<w:webHidden/>"),
            "<m:oMath><m:f><m:num><m:r><m:t>1</m:t></m:r></m:num><m:den><m:r><m:t>2</m:t></m:r></m:den></m:f></m:oMath>",
        ):
            self.stopped(para("x", part, "y"))
        for code in (r"EQ \o(a,b)", "SYMBOL 65", "ADVANCE \\d5", "NOSUCHFIELD", ""):
            self.stopped(para(field(run("1")).replace("PAGE", code)))
        self.stopped(para("a", props=f"<w15:collapsed {words}/>") + para("b"), "b")
        self.stopped(table(["<w:trPr><w:hidden/></w:trPr>", cell(para("a"))]))
        first = cell(para("a"), props='<w:vMerge w:val="restart"/>')
        self.stopped(table([first], [cell(para("b"), props="<w:vMerge/>")]))
        for inner in ('<w:pPr><w:framePr w:dropCap="drop"/></w:pPr>', "<w:rPr><w:specVanish/></w:rPr>"):
            used = para("a", props='<w:pStyle w:val="P"/>')
            self.stopped(used + para("b"), "b", styles=style("P", inner, "paragraph"))

    def test_plain_marks_and_unused_styles_stay_editable(self):
        for value in ("0", "false", "off"):
            shown = f'<w:rPr><w:vanish w:val="{value}"/></w:rPr>'
            doc = self.edited(para("a", props=shown) + para("b"), replace("a", "x"), delete("b"))
            self.assertEqual(lines(doc), ["x"])
        styles = style("Frame", '<w:pPr><w:framePr w:dropCap="drop"/></w:pPr>', "paragraph")
        self.assertEqual(lines(self.edited(para("a"), replace("a", "x"), styles=styles)), ["x"])
        merged = table([cell(para("a"), props='<w:vMerge w:val="restart"/>')], [cell(para(), props="<w:vMerge/>")])
        self.assertEqual(lines(self.edited(merged + para("b"), replace("b", "x"))), ["a", "", "x"])

    def test_ordinary_document_stays_editable(self):
        art = "http://schemas.openxmlformats.org/drawingml/2006/"
        picture = (  # as python-docx writes it
            f'<w:r><w:drawing><wp:inline xmlns:wp="{PLACED}" xmlns:a="{art}main" xmlns:pic="{art}picture">'
            '<wp:extent cx="1" cy="1"/><wp:docPr id="1" name="Picture 1"/><wp:cNvGraphicFramePr>'
            '<a:graphicFrameLocks noChangeAspect="1"/></wp:cNvGraphicFramePr><a:graphic><a:graphicData uri="x">'
            '<pic:pic><pic:nvPicPr><pic:cNvPr id="0" name="a.png"/><pic:cNvPicPr/></pic:nvPicPr><pic:blipFill>'
            '<a:blip/><a:stretch><a:fillRect/></a:stretch></pic:blipFill><pic:spPr><a:xfrm><a:off x="0" y="0"/>'
            '<a:ext cx="1" cy="1"/></a:xfrm><a:prstGeom prst="rect"/></pic:spPr></pic:pic></a:graphicData>'
            "</a:graphic></wp:inline></w:drawing></w:r>"
        )
        item = '<w:pStyle w:val="ListBullet"/><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>'
        body = (
            para("Title", props='<w:pStyle w:val="Heading1"/>')
            + para('<w:proofErr w:type="spellStart"/>', "Helo ", run("bold", "<w:b/>"), '<w:proofErr w:type="spellEnd"/>')
            + para("one", props=item)
            + para("gone")
            + para('<w:bookmarkStart w:id="1" w:name="m"/>', "marked", '<w:bookmarkEnd w:id="1"/>')
            + para("see ", f"<w:hyperlink>{run('link')}</w:hyperlink>", "<w:r><w:lastRenderedPageBreak/></w:r>")
            + para(picture)
            + para("noted", '<w:r><w:footnoteReference w:id="2"/></w:r>')
            + '<w:sdt><w:sdtPr><w:alias w:val="n"/><w:id w:val="5"/><w:text/></w:sdtPr>'
            + f"<w:sdtContent>{para('box')}</w:sdtContent></w:sdt>"
            + table([cell(para("c"), props='<w:tcW w:w="1" w:type="dxa"/>')])
            + '<w:sectPr><w:headerReference w:type="default"/><w:footerReference w:type="default"/><w:pgSz/></w:sectPr>'
        )
        styles = style("Heading1", "<w:rPr><w:b/></w:rPr>", "paragraph") + style("ListBullet", "", "paragraph")
        steps = [replace("Helo", "Hello"), add("one", "two", "same"), delete("gone"), put(1, 1, 1, "d")]
        doc = self.edited(body, *steps, styles=styles)
        self.assertEqual(
            lines(doc), ["Title", "Hello bold", "one", "two", "marked", "see link", "", "noted", "box", "d"]
        )


class HiddenByTheDocumentTests(Case):
    """Text can also be hidden by document defaults, the default character style and a table style."""

    def tables(self, name="T"):
        style_of = f'<w:tblPr><w:tblStyle w:val="{name}"/></w:tblPr>' if name else "<w:tblPr/>"
        return f"<w:tbl>{style_of}<w:tr>{cell(para('c'))}</w:tr></w:tbl>" + para("a")

    def test_document_defaults_and_default_character_style_that_hide_refused(self):
        for styles in (
            f"<w:docDefaults><w:rPrDefault>{HIDE}</w:rPrDefault></w:docDefaults>",
            style("C", HIDE, more=' w:default="1"'),
            style("H", HIDE) + style("C", '<w:basedOn w:val="H"/>', more=' w:default="true"'),
        ):
            for step in (put(1, 1, 1, "x"), replace("a", "x"), delete("a"), add("a", "x")):
                with self.subTest(styles=styles, op=step["op"]):
                    self.refused("target_not_plain", self.tables(""), step, styles=styles)

    def test_table_style_that_hides_refused(self):
        part = f'<w:tblStylePr w:type="firstRow">{HIDE}</w:tblStylePr>'
        base = '<w:basedOn w:val="B"/>'
        for name, styles in (
            ("T", style("T", HIDE, "table")),
            ("T", style("T", part, "table")),
            ("T", style("T", base, "table") + style("B", HIDE, "table")),
            ("T", style("T", base + SHOW, "table") + style("B", part, "table")),
            ("", style("T", HIDE, "table", ' w:default="1"')),
            ("Gone", style("T", HIDE, "table", ' w:default="1"')),
        ):
            for step in (put(1, 1, 1, "x"), replace("c", "x"), delete("a")):
                with self.subTest(name=name, styles=styles, op=step["op"]):
                    self.refused("target_not_plain", self.tables(name), step, styles=styles)
                    outer = table([cell(self.tables(name))])
                    self.refused("target_not_plain", outer, step, styles=styles)

    def test_styles_that_hide_nothing_here_stay_editable(self):
        plain = "<w:docDefaults><w:rPrDefault><w:rPr><w:b/></w:rPr></w:rPrDefault><w:pPrDefault/></w:docDefaults>"
        styles = (
            plain
            + style("C", "<w:rPr><w:b/></w:rPr>", more=' w:default="1"')
            + style("Normal", "", "paragraph", ' w:default="1"')
            + style("TableNormal", "<w:tblPr/>", "table", ' w:default="1"')
            + style("T", '<w:basedOn w:val="TableNormal"/><w:tblStylePr w:type="firstRow"/>', "table")
            + style("Unused", HIDE, "table")
        )
        for name in ("", "T", "Gone"):
            doc = self.edited(self.tables(name), put(1, 1, 1, "x"), replace("a", "b"), styles=styles)
            self.assertEqual(lines(doc), ["x", "b"])


class NothingHalfDoneTests(Case):
    INNER = para("a") + para("b") + table([cell(para("c"))]) + para("end")

    def test_failing_step_leaves_nothing_half_done(self):
        good = [replace("a", "x"), add("x", "new", "same"), delete("b"), put(1, 1, 1, "y")]
        self.refused("target_missing", self.INNER, *good, delete("b"))
        self.refused("target_missing", self.INNER, *good, put(1, 1, 2, "z"))
        self.refused("paragraph_needed", self.INNER, *good, delete("y"))
        self.assertEqual(lines(self.edited(self.INNER, *good)), ["x", "new", "y", "end"])

    def test_error_inside_a_step_leaves_nothing_half_done(self):
        with mock.patch.object(docx_edit._Editor, "set_cell", side_effect=RuntimeError("secret")):
            self.refused("edit_failed", self.INNER, replace("a", "x"), put(1, 1, 1, "y"))

    def test_body_that_breaks_while_the_result_is_put_in_place(self):
        class Body(list):
            tag, text = W + "body", None
            fail = 0

            def __deepcopy__(self, memo):
                return document(NothingHalfDoneTests.INNER).element.body

            def __setitem__(self, key, value):
                Body.fail += 1
                if Body.fail == 1:
                    super().__setitem__(key, value[:1])  # half done, then broken
                    raise RuntimeError("secret")
                if always:
                    raise RuntimeError("secret")
                super().__setitem__(key, value)

        for always in (False, True):
            Body.fail = 0
            body = Body(document(self.INNER).element.body)
            blocks = list(body)
            doc = styled(body)
            self.assertEqual(apply_steps(doc, [replace("a", "x")]), Refused("edit_failed"))
            if not always:
                self.assertTrue(all(a is b for a, b in zip(blocks, body, strict=True)))

    def test_caller_steps_and_body_object_are_kept(self):
        doc = document(self.INNER)
        body = doc.element.body
        steps = [replace("a", "x\r\ny")]
        self.assertEqual(apply_steps(doc, steps), Edited(1))
        self.assertIs(doc.element.body, body)
        self.assertEqual(steps, [replace("a", "x\r\ny")])


class StaticTests(unittest.TestCase):
    def test_module_imports_only_four_standard_modules(self):
        tree = ast.parse((ROOT / "jarvis" / "docx_edit.py").read_text(encoding="utf-8"))
        found = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                found.add(node.module)
        self.assertEqual(found, {"copy", "re", "dataclasses", "unicodedata"})


if __name__ == "__main__":
    unittest.main()
