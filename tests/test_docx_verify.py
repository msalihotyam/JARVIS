"""DOCXVERIFY1: original, steps and result of a Word document. Built from XML text here: no file, no library."""

import importlib
import io
import unittest
from collections import deque
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree

from jarvis import docx_verify
from jarvis.docx_verify import MATCH, MISMATCH, Refused, compare_docs

SPACE = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
BOLD = "<w:rPr><w:b/></w:rPr>"
LEFT = '<w:pPr><w:jc w:val="left"/></w:pPr>'
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
END = '<w:sectPr><w:pgSz w:w="100"/></w:sectPr>'


def run(text, style="", inside=""):
    return f'<w:r>{style}<w:t xml:space="preserve">{text}</w:t>{inside}</w:r>'


def par(text="", style="", props=""):
    return f"<w:p>{props}{run(text, style) if text else ''}</w:p>"


def table(*rows):
    cells = ["".join(f"<w:tc>{cell}</w:tc>" for cell in row) for row in rows]
    return "<w:tbl>" + "".join(f"<w:tr>{row}</w:tr>" for row in cells) + "</w:tbl>"


def links(**targets):
    made = [
        SimpleNamespace(rId=name, reltype="link", is_external=True, target_ref=to) for name, to in targets.items()
    ]
    return {rel.rId: rel for rel in made}


class Element(ElementTree.Element):
    """Reads its text as python-docx does: a paragraph, run or link answers with the text of what is inside it."""

    nsmap = None

    @property
    def text(self):
        name = self.tag.rpartition("}")[2] if type(self.tag) is str else ""
        inside = {"p": ("r", "hyperlink"), "hyperlink": ("r",), "r": ("t", "tab", "br")}.get(name)
        if inside is None:
            return ElementTree.Element.text.__get__(self)
        kids = [(child.tag.rpartition("}")[2], child) for child in self if type(child.tag) is str]
        return "".join({"tab": "\t", "br": "\n"}.get(tag) or child.text or "" for tag, child in kids if tag in inside)

    @text.setter
    def text(self, value):
        ElementTree.Element.text.__set__(self, value)


class Builder(ElementTree.TreeBuilder):
    """Keeps comments, and gives each element the namespaces known there, as the library does."""

    def __init__(self):
        super().__init__(element_factory=Element, insert_comments=True, insert_pis=True)
        self.new, self.known = {}, [{}]

    def start_ns(self, prefix, uri):
        self.new[prefix or None] = uri

    def start(self, tag, attrs):
        self.known.append({**self.known[-1], **self.new})
        self.new = {}
        element = super().start(tag, attrs)
        element.nsmap = self.known[-1]
        return element

    def end(self, tag):
        self.known.pop()
        return super().end(tag)


def doc(*body, parts=None, rels=None, whole=None):
    """What the library returns, as far as the module looks at it."""
    text = whole or f"<w:document><w:body>{''.join(body)}{END}</w:body></w:document>"
    text = f'<x xmlns:w="{SPACE}" xmlns:mc="{MC}" xmlns:m="urn:math">{text}</x>'
    root = ElementTree.fromstring(text, ElementTree.XMLParser(target=Builder()))[0]
    main = SimpleNamespace(partname="/word/document.xml", content_type="main", rels=rels or {})
    others = [
        SimpleNamespace(partname=name, content_type="part", blob=blob, rels={})
        for name, blob in (parts or {"/word/styles.xml": b"styles"}).items()
    ]
    main.package = SimpleNamespace(rels={}, iter_parts=lambda: [main, *others])
    return SimpleNamespace(element=root, part=main)


def replace(find="old", text="new"):
    return {"op": "replace_text", "find": find, "text": text}


def add(after="A", text="new", like="same"):
    return {"op": "add_paragraph", "after": after, "text": text, "format": like}


def delete(paragraph="A"):
    return {"op": "delete_paragraph", "paragraph": paragraph}


def cell(text="new", at=(1, 1, 1)):
    return {"op": "set_cell", "table": at[0], "row": at[1], "column": at[2], "text": text}


class Case(unittest.TestCase):
    def differs(self, original, steps, result):
        self.assertEqual(compare_docs(original, steps, result), MISMATCH)

    def matches(self, original, steps, result):
        self.assertEqual(compare_docs(original, steps, result), MATCH)

    def refused(self, reason, original, steps, result=None):
        self.assertEqual(compare_docs(original, steps, result or original), Refused(reason))


class MismatchTests(Case):
    def test_missing_change_fails(self):
        for body, step in (
            (par("old text"), replace()),
            (par("A"), add()),
            (par("A") + par("B"), delete()),
            (table([par("A")]), cell()),
        ):
            with self.subTest(step["op"]):
                self.differs(doc(body), [step], doc(body))
        both = [replace("one", "1"), replace("two", "2")]
        self.differs(doc(par("one two")), both, doc(par("1 two")))
        self.differs(doc(par("one two")), both, doc(par("1 3")))

    def test_extra_change_fails(self):
        before = doc(par("old"), par("B"), table([par("C"), par("D")]))
        rest = table([par("C"), par("D")])
        for body in (
            par("new") + par("b") + rest,
            par("new") + rest,
            par("new") + par("B") + par() + rest,
            par("B") + par("new") + rest,
            par("new") + par("B") + table([par("D"), par("C")]),
            par("new") + par("B") + table([par("C")], [par("D")]),
            par("new") + rest + par("B"),
        ):
            self.differs(before, [replace()], doc(body))

    def test_lost_table_fails(self):
        first, second = table([par("C")]), table([par("D")])
        before = doc(par("old"), first, second)
        self.differs(before, [replace()], doc(par("new"), first))
        self.differs(before, [replace()], doc(par("new"), second))
        self.differs(before, [replace()], doc(par("new"), par("C"), second))

    def test_lost_style_fails(self):
        before = doc(par("old", BOLD, LEFT), par("B", BOLD))
        self.differs(before, [replace()], doc(par("new", "", LEFT), par("B", BOLD)))
        self.differs(before, [replace()], doc(par("new", BOLD), par("B", BOLD)))
        self.differs(before, [replace()], doc(par("new", BOLD, LEFT), par("B")))
        self.differs(doc(par("A", BOLD, LEFT)), [add()], doc(par("A", BOLD, LEFT), par("new")))
        self.differs(doc(par("A", BOLD)), [add(like="plain")], doc(par("A", BOLD), par("new", BOLD)))
        self.differs(doc(table([par("A", BOLD)])), [cell()], doc(table([par("new")])))

    def test_changed_part_or_link_fails(self):
        old, new = par("old"), par("new")
        self.differs(doc(old), [replace()], doc(new, parts={"/word/styles.xml": b"other"}))
        self.differs(doc(old), [replace()], doc(new, parts={"/word/styles.xml": b"styles", "/x": b""}))
        self.differs(doc(old, rels=links(r1="a")), [replace()], doc(new, rels=links(r1="b")))
        # a real difference wins over a step that is not clear
        self.differs(doc(old), [replace("absent")], doc(new, parts={"/word/styles.xml": b"other"}))

    def test_lost_picture_break_or_setting_fails(self):
        picture = run("old", "", '<w:drawing><w:pic w:id="1"/></w:drawing>')
        other = picture.replace('"1"', '"2"')
        self.differs(doc(f"<w:p>{picture}</w:p>"), [replace()], doc(par("new")))
        self.differs(doc(f"<w:p>{picture}</w:p>"), [replace()], doc(f"<w:p>{other.replace('old', 'new')}</w:p>"))
        page = '<w:p><w:r><w:br w:type="page"/></w:r></w:p>'
        self.differs(doc(par("old"), page), [replace()], doc(par("new"), page.replace(' w:type="page"', "")))
        size = "<w:document><w:body>{}<w:sectPr><w:pgSz w:w='7'/></w:sectPr></w:body></w:document>"
        self.differs(doc(par("old")), [replace()], doc(whole=size.format(par("new"))))

    def test_edge_space_that_becomes_visible_fails(self):
        hidden = "<w:p><w:r><w:t>B </w:t></w:r></w:p>"
        self.differs(doc(par("old"), hidden), [replace()], doc(par("new"), par("B ")))
        self.matches(doc(par("old"), hidden), [replace()], doc(par("new"), hidden))

    def test_each_xml_space_at_the_edge_that_becomes_visible_fails(self):
        for space in (" ", "&#9;", "&#10;", "&#13;"):
            for text in (f"B{space}", f"{space}B", f"B\xa0{space}"):
                with self.subTest(ascii(text)):
                    hidden = f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"
                    self.differs(doc(par("old"), hidden), [replace()], doc(par("new"), par(text)))

    def test_link_that_takes_in_the_next_text_fails(self):
        link = "<w:p><w:hyperlink>{}</w:hyperlink>{}</w:p>"
        before, tail = doc(link.format(run("old"), run(" tail"))), run(" tail")
        self.matches(before, [replace()], doc(link.format(run("new"), tail)))
        self.differs(before, [replace()], doc(link.format(run("new") + tail, "")))

    def test_lost_mark_inside_the_replaced_text_fails(self):
        mark = '<w:bookmarkStart w:id="1"/>'
        before = doc(f"<w:p>{run('o')}{mark}{run('ld')}</w:p>")
        self.matches(before, [replace()], doc(f"<w:p>{run('new')}{mark}</w:p>"))
        self.differs(before, [replace()], doc(par("new")))

    def test_changed_paragraph_or_run_attribute_fails(self):
        body = '<w:p w:id="{}"><w:r w:id="{}"><w:t>B</w:t></w:r></w:p>'
        before = doc(par("old"), body.format(1, 1))
        self.matches(before, [replace()], doc(par("new"), body.format(1, 1)))
        self.differs(before, [replace()], doc(par("new"), body.format(2, 1)))
        self.differs(before, [replace()], doc(par("new"), body.format(1, 2)))

    def test_text_box_change_fails(self):
        box = "<w:p><w:r><w:pict>{}</w:pict></w:r></w:p>"
        self.differs(doc(par("old"), box.format(par("B"))), [replace()], doc(par("new"), box.format(par("b"))))


    def test_prefix_that_names_another_namespace_fails(self):
        word = "http://schemas.microsoft.com/office/word/2010/wordml"
        inner = '<mc:Choice xmlns:q="{0}" Requires="{1}">{2}</mc:Choice><mc:Fallback>{3}</mc:Fallback>'
        both = f"<mc:AlternateContent>{inner}</mc:AlternateContent>"
        jc = ('<w:jc w:val="left"/>', '<w:jc w:val="right"/>')
        bodies = {
            "paragraph settings": f"<w:p><w:pPr>{both.format('{0}', 'q', *jc)}</w:pPr>{run('B')}</w:p>",
            "run settings": par("B", f"<w:rPr>{both.format('{0}', 'q', '<w:b/>', '<w:i/>')}</w:rPr>"),
            "in a run": f"<w:p><w:r>{both.format('{0}', 'q', '<w:drawing/>', '<w:pict/>')}</w:r></w:p>",
            "around runs": f"<w:p>{both.format('{0}', 'q', run('B'), run('C'))}</w:p>",
            "around paragraphs": both.format("{0}", "q", par("B"), par("C")),
            "second of two": f"<w:p>{both.format('{0}', 'w q', run('B'), run('C'))}</w:p>",
            "ignorable": '<w:p xmlns:q="{0}" mc:Ignorable="q"/>',
            "must understand": '<w:p xmlns:q="{0}" mc:MustUnderstand="q"/>',
            "process content": '<w:p xmlns:q="{0}" mc:ProcessContent="q:*"/>',
            "preserve elements": '<w:p xmlns:q="{0}" mc:PreserveElements="q:*"/>',
            "preserve attributes": '<w:p xmlns:q="{0}" mc:PreserveAttributes="q:a"/>',
            "type": '<w:p xmlns:q="{0}" xmlns:i="http://www.w3.org/2001/XMLSchema-instance" i:type="q:T"/>',
        }
        for name, body in bodies.items():
            with self.subTest(name):
                before = doc(par("old"), body.format(word))
                self.matches(before, [replace()], doc(par("new"), body.format(word)))
                self.differs(before, [replace()], doc(par("new"), body.format("urn:unsupported")))

    def test_changed_symbol_fails(self):
        symbol = '<w:p><w:r><w:sym w:font="{}" w:char="{}"/></w:r></w:p>'
        before = doc(par("old"), symbol.format("Wingdings", "F04A"))
        self.matches(before, [replace()], doc(par("new"), symbol.format("Wingdings", "F04A")))
        self.differs(before, [replace()], doc(par("new"), symbol.format("Wingdings", "F04B")))
        self.differs(before, [replace()], doc(par("new"), symbol.format("Symbol", "F04A")))
        self.differs(before, [replace()], doc(par("new"), par("\ufffd")))


class NotCheckedTests(Case):
    def test_unreadable_result_is_not_checked(self):
        good = doc(par("old"))
        broken = doc(par("new"))
        del broken.part
        hostile = mock.Mock()
        type(hostile).element = mock.PropertyMock(side_effect=RuntimeError("secret"))
        for bad in (None, b"PK", "x", object(), SimpleNamespace(element=None), broken, hostile):
            self.assertEqual(compare_docs(good, [replace()], bad), Refused("unverifiable:result"))
            self.assertEqual(compare_docs(bad, [replace()], good), Refused("unverifiable:original"))

    def test_foreign_root_is_not_checked(self):
        other = doc(whole=f"<w:hdr><w:body>{par('new')}</w:body></w:hdr>")
        self.assertEqual(compare_docs(doc(par("old")), [replace()], other), Refused("unverifiable:result"))
        self.refused("unverifiable:original", other, [replace("new", "x")])

    def test_missing_body_is_not_checked(self):
        other = doc(whole=f"<w:document>{par('old')}</w:document>")
        self.refused("unverifiable:original", other, [replace()])

    def test_caps_on_the_document(self):
        small = doc(par("old"))  # body, p, r, t, sectPr, pgSz: the editor starts at the body too
        for name, cap in (("MAX_ELEMENTS", 6), ("MAX_DEPTH", 4), ("MAX_CHARS", 3)):
            with self.subTest(name):
                with mock.patch.object(docx_verify, name, cap):
                    self.matches(small, [replace()], doc(par("new")))
                with mock.patch.object(docx_verify, name, cap - 1):
                    self.refused("unverifiable:too_large", small, [replace()])

    def test_deepest_document_the_editor_takes_is_checked(self):
        for pairs, right in ((199, MATCH), (200, Refused("unverifiable:too_large"))):  # the body is 1
            with self.subTest(pairs):
                nest = "<w:sdt>" * pairs + "</w:sdt>" * pairs
                self.assertEqual(compare_docs(doc(par("old"), nest), [replace()], doc(par("new"), nest)), right)

    def test_very_deep_document_is_not_checked(self):
        deep = doc("<w:sdt>" * 5000 + "</w:sdt>" * 5000)
        self.refused("unverifiable:too_large", deep, [replace()])

    def split(self, original, steps, result):
        self.refused("unverifiable:split_text", original, steps, result)

    def test_node_inside_a_text_element_is_not_checked(self):
        clean, right = doc(par("old"), par("abcd")), doc(par("new"), par("abcd"))
        self.matches(clean, [replace()], right)
        for node in ("<!--c-->", "<?p i?>", "<w:b/>", "<w:t>x</w:t>"):
            for place in (f"{node}abcd", f"ab{node}cd", f"abcd{node}", node):
                for name in ("t", "delText"):
                    with self.subTest(place, name=name):
                        text = f"<w:p><w:r><w:{name}>{place}</w:{name}></w:r></w:p>"
                        before, after = doc(par("old"), text), doc(par("new"), text)
                        self.split(before, [replace()], after)
                        self.split(before, [replace()], right)
                        self.split(clean, [replace()], after)

    def test_node_inside_a_text_element_anywhere_is_not_checked(self):
        text = run("ab<!--c-->cd")
        box, link = f"<w:r><w:pict><w:p>{text}</w:p></w:pict></w:r>", f"<w:hyperlink>{text}</w:hyperlink>"
        for inside in (f"<w:p>{box}</w:p>", f"<w:p>{link}</w:p>", table([f"<w:p>{text}</w:p>"])):
            with self.subTest(inside):
                self.split(doc(par("old"), inside), [replace()], doc(par("new"), inside))

    def test_wrong_text_behind_a_comment_is_never_a_match(self):
        before = doc(par("ab<!--c-->cd"))
        self.split(before, [replace("b", "X\nY")], doc("<w:p><w:r><w:t>aXcd</w:t><w:br/><w:t>Y</w:t></w:r></w:p>"))
        before = doc(f"<w:p>{run('ab<!--c-->cd')}{run('ef')}</w:p>")
        self.split(before, [replace("be", "Z")], doc(f"<w:p>{run('aZ<!--c-->cd')}{run('f')}</w:p>"))
        for text in ("ab<!--c-->{}", "<!--c-->{}", "ab<?p i?>{}"):
            with self.subTest(text):
                before, after = doc(par("old"), par(text.format("cd"))), doc(par("new"), par(text.format("XX")))
                self.split(before, [replace()], after)

    def test_node_inside_a_text_element_comes_before_every_comparison(self):
        bad, other = par("ab<!--c-->cd"), {"/word/styles.xml": b"other"}
        self.split(doc(par("old"), bad), [replace()], doc(par("new"), bad, parts=other))
        self.split(doc(par("old")), [replace("absent")], doc(par("new"), bad, parts=other))

    def test_text_in_pieces_in_any_element_is_not_checked(self):
        holders = {
            "formula": "<w:p><m:oMath><m:r><m:t>{}</m:t></m:r></m:oMath></w:p>",
            "field": "<w:p><w:r><w:instrText>{}</w:instrText></w:r></w:p>",
            "deleted field": "<w:p><w:r><w:delInstrText>{}</w:delInstrText></w:r></w:p>",
            "field data": "<w:p><w:r><w:fldChar><w:fldData>{}</w:fldData></w:fldChar></w:r></w:p>",
            "picture": "<w:p><w:r><w:drawing><m:offset>{}</m:offset></w:drawing></w:r></w:p>",
            "run settings": par("B", "<w:rPr><m:x>{}</m:x></w:rPr>"),
            "paragraph settings": "<w:p><w:pPr><m:x>{}</m:x></w:pPr></w:p>",
            "outside paragraphs": "<w:sdt><w:sdtPr><m:x>{}</m:x></w:sdtPr></w:sdt>",
        }
        for name, holder in holders.items():
            for pieces in ("{}<!--c-->", "<!--c-->{}", "a<!--c-->{}", "{}<?p q?>", "<?p q?>{}", "{}<m:y/>", "<m:y/>{}"):
                with self.subTest(name, pieces=pieces):
                    good, bad = (holder.format(pieces.format(text)) for text in ("PAGE", "DATE"))
                    self.split(doc(par("old"), good), [replace()], doc(par("new"), bad))
                    self.split(doc(par("old"), good), [replace()], doc(par("new"), good))
                    self.split(doc(par("old"), holder.format("PAGE")), [replace()], doc(par("new"), good))
            with self.subTest(name, pieces="one"):
                good, bad = holder.format("PAGE"), holder.format("DATE")
                self.matches(doc(par("old"), good), [replace()], doc(par("new"), good))
                self.differs(doc(par("old"), good), [replace()], doc(par("new"), bad))

    def test_text_between_elements_is_not_checked(self):
        for body in ("<w:p/>x", "<w:p><w:r/>x</w:p>", "<w:p><w:r><w:tab/>x</w:r></w:p>", "<w:p><w:pPr/>\xa0</w:p>"):
            with self.subTest(ascii(body)):
                self.split(doc(par("old"), body), [replace()], doc(par("new"), body))

    def test_space_next_to_a_comment_is_compared(self):
        field = "<w:p><w:r><w:instrText>{}<!--c-->{}</w:instrText></w:r></w:p>"
        before = doc(par("old"), field.format(" ", ""))
        self.matches(before, [replace()], doc(par("new"), field.format("", " ")))
        self.differs(before, [replace()], doc(par("new"), field.format(" ", " ")))

    def test_prefix_without_a_known_namespace_is_not_checked(self):
        choice = '<w:p><w:r><mc:AlternateContent><mc:Choice Requires="{}"/></mc:AlternateContent></w:r></w:p>'
        for value in ("q", "w q", "q w"):
            with self.subTest(value):
                body = choice.format(value)
                self.refused("unverifiable:namespace", doc(par("old"), body), [replace()], doc(par("new"), body))
        plain = doc(par("old"), choice.format("w"))
        for element in plain.element.iter():
            element.nsmap = None
        self.refused("unverifiable:namespace", plain, [replace()])

    def named(self, name, value, uri="urn:one", **more):
        """A document with an attribute that names prefixes; set by hand, as this parser refuses some of them."""
        made = doc(par("new" if more.pop("done", False) else "old"), "<w:sdt/>")
        element = made.element[0][1]
        element.set(name, value)
        element.nsmap = {"w": SPACE, "v": SPACE, **dict.fromkeys(more.pop("prefixes", ()), uri)}
        return made

    def test_only_xml_space_stands_between_two_prefixes(self):
        for name in sorted(docx_verify._PREFIXED):
            for space in "\u1680\xa0\x85\u2003\u2028\u3000\x1c\x0b":
                with self.subTest(ascii(space), name=name):
                    one = f"w{space}w"
                    value = one + ":Name" * name.endswith("}type")
                    before, right = (self.named(name, value, prefixes=[one], done=done) for done in (False, True))
                    self.matches(before, [replace()], right)
                    self.differs(before, [replace()], self.named(name, value, "urn:two", prefixes=[one], done=True))
                    self.refused("unverifiable:namespace", self.named(name, value), [replace()])
            for value in ("w v", "w\tv", "w\nv", "w\rv", " w  v\r\n"):
                if not name.endswith("}type"):
                    with self.subTest(ascii(value), name=name):
                        self.matches(self.named(name, value), [replace()], self.named(name, value, done=True))

    def test_type_without_a_prefix_is_not_checked(self):
        kind = "{http://www.w3.org/2001/XMLSchema-instance}type"
        for value in ("Name", "w"):  # "w" is a prefix too, but here it is the name of a type
            with self.subTest(value):
                self.refused("unverifiable:namespace", self.named(kind, value, prefixes=[None]), [replace()])


class StepShapeTests(Case):
    def bad(self, *steps):
        for one in steps:
            with self.subTest(str(one)[:80]):
                self.refused("bad_input:steps", doc(par("old"), par("A"), table([par("C")])), one)

    def test_steps_must_be_a_filled_list(self):
        self.bad(None, "x", {}, replace(), iter([replace()]), deque([replace()]), [], ())

    def test_step_cap(self):
        before, after = doc(par("a")), doc(par("b"))
        steps = [replace("a", "b"), replace("b", "a")] * 100
        self.matches(before, steps, before)
        self.refused("bad_input:steps", before, [*steps, replace("a", "b")], after)

    def test_step_must_be_a_plain_dict(self):
        self.bad([None], ["x"], [[("op", "delete_paragraph")]], [type("D", (dict,), {})(replace())])

    def test_unknown_op(self):
        self.bad([{}], [{"op": None}], [{"op": []}], [{"op": "_named"}], [{**replace(), "op": "REPLACE_TEXT"}])
        self.bad([{**replace(), "op": type("S", (str,), {})("replace_text")}])

    def test_wrong_keys(self):
        short = replace()
        del short["text"]
        self.bad([short], [{**replace(), "x": 1}], [{**delete(), 1: 1}], [{**cell(), "format": "same"}])

    def test_text_must_be_text(self):
        self.bad([replace(text=None)], [replace(text=7)], [replace(find=b"old")], [cell(type("S", (str,), {})("x"))])

    def test_text_cap(self):
        with mock.patch.object(docx_verify, "MAX_TEXT", 3):
            self.matches(doc(par("old")), [replace()], doc(par("new")))
            self.bad([replace(text="newX")])

    def test_empty_text(self):
        self.bad([replace(find="")], [add(after="")], [add(text="")], [delete("")])

    def test_format_name(self):
        self.bad([add(like=None)], [add(like=["same"])], [add(like="bold")])

    def test_cell_position(self):
        self.bad([cell(at=(0, 1, 1))], [cell(at=(1, -1, 1))], [cell(at=(1, 1, True))], [cell(at=(1, 1.0, 1))])


class TargetTests(Case):
    def unclear(self, body, step, after=None):
        self.refused("unverifiable:target", doc(body), [step], doc(body if after is None else after))

    def test_replace_target_missing_or_twice(self):
        self.unclear(par("text"), replace())
        self.unclear(par("old old"), replace(), par("new old"))
        self.unclear(par("old") + par("old"), replace(), par("new") + par("old"))
        self.unclear(par("aaa"), replace("aa", "b"), par("ba"))

    def test_named_paragraph_missing_or_twice(self):
        self.unclear(par("B"), add())
        self.unclear(par("A") + par("B") + par("A"), delete(), par("B") + par("A"))

    def test_delete_with_a_picture(self):
        self.unclear(f"<w:p>{run('A', '', '<w:drawing/>')}</w:p>" + par("B"), delete(), par("B"))

    def test_delete_with_a_text_box(self):
        box = f"<w:pict><w:txbxContent>{par('box')}</w:txbxContent></w:pict>"
        inner = f"<w:p>{run('A', '', box)}</w:p>"
        self.unclear(inner + par("B"), delete(), par("B"))

    def test_delete_with_a_page_break(self):
        page = '<w:p><w:r><w:t>A</w:t><w:br w:type="page"/></w:r></w:p>'
        self.unclear(page + par("B"), delete("A\n"), par("B"))

    def test_symbol_or_page_break_that_a_step_would_take_out(self):
        page = '<w:br w:type="page"/>'
        for char, made in (("\ufffd", '<w:sym w:font="Wingdings" w:char="F04A"/>'), ("\n", page)):
            with self.subTest(ascii(char)):
                body = f"<w:p>{run('A', '', made)}{run('B')}</w:p>"
                self.unclear(body, replace(f"A{char}B"), par("new"))
                self.unclear(body, replace(char), par("AnewB"))
                self.unclear(body + par("C"), delete(f"A{char}B"), par("C"))
                self.unclear(table([body]), cell(), table([par("new")]))

    def test_delete_or_add_at_a_section_end(self):
        last = par("A", "", f"<w:pPr>{END}</w:pPr>")
        self.unclear(last + par("B"), delete(), par("B"))
        self.unclear(last + par("B"), add(), last + last.replace("A", "new") + par("B"))

    def test_cell_position_outside(self):
        body = table([par("A")])
        for at in ((2, 1, 1), (1, 2, 1), (1, 1, 2)):
            self.unclear(body, cell(at=at))

    def test_cell_without_exactly_one_paragraph(self):
        self.unclear(table([par("A") + par("B")]), cell(), table([par("new") + par("B")]))
        self.unclear(table([""]), cell(), table([par("new")]))


class RealLibraryTests(Case):
    """With python-docx installed on two saved files, elsewhere (CI too) the same on the stand-in.
    In-body branch instead of a skip: the runner allows only listed skips."""

    def opened(self, word, other="B"):
        try:
            docx = importlib.import_module("docx")
        except ImportError:
            return doc(par(f"{word} text", BOLD), par(other), table([par("C")]))
        made, file = docx.Document(), io.BytesIO()
        made.add_paragraph().add_run(f"{word} text").bold = True
        made.add_paragraph(other)
        made.add_table(1, 1).cell(0, 0).text = "C"
        made.save(file)
        return docx.Document(io.BytesIO(file.getvalue()))

    def test_one_changed_word(self):
        self.matches(self.opened("old"), [replace()], self.opened("new"))
        self.differs(self.opened("old"), [replace()], self.opened("other"))
        self.differs(self.opened("old"), [replace()], self.opened("new", "b"))


class MatchTests(Case):
    def test_text_put_together_by_the_library_is_not_loose_text(self):
        for body in (
            "<w:p><w:r><w:t>{}</w:t></w:r></w:p>",
            "<w:p><w:r><w:t>{}</w:t><w:tab/><w:t>x</w:t><w:br/></w:r></w:p>",
            "<w:p><w:hyperlink><w:r><w:t>{}</w:t></w:r></w:hyperlink></w:p>",
            table(["<w:p><w:pPr/><w:r><w:t>{}</w:t></w:r></w:p>"]),
        ):
            with self.subTest(body):
                before = doc(body.format("old"))
                self.assertTrue(next(before.element.iter(docx_verify._P)).text.startswith("old"))
                self.matches(before, [replace()], doc(body.format("new")))
                self.differs(before, [replace()], doc(body.format("neW")))
                with mock.patch.dict(globals(), Element=type("Plain", (ElementTree.Element,), {"nsmap": None})):
                    self.matches(before, [replace()], doc(body.format("new")))

    def test_correct_edit_passes(self):
        box = table([par("C", BOLD), par("D")], [par("E"), par("", "", f"<w:pPr>{BOLD}</w:pPr>")])
        before = doc(par("old text", BOLD, LEFT), par("A", BOLD, LEFT), par("B"), box)
        steps = [replace(), add(text="x\ty\r\nz"), add("B", "plain", "plain"), delete("B")]
        steps += [cell("c"), cell("", (1, 2, 1)), cell("f", (1, 2, 2))]
        broken = f"<w:p>{LEFT}<w:r>{BOLD}<w:t>x</w:t><w:tab/><w:t>y</w:t><w:br/><w:t>z</w:t></w:r></w:p>"
        filled = par("f", BOLD, f"<w:pPr>{BOLD}</w:pPr>")
        after = doc(
            par("new text", BOLD, LEFT),
            par("A", BOLD, LEFT),
            broken,
            par("plain"),
            table([par("c", BOLD), par("D")], [par(), filled]),
        )
        self.matches(before, steps, after)

    def test_correct_edit_next_to_a_visible_space_passes(self):
        for space in "\xa0\u202f\u3000\u2009\u2003\x85":  # Word shows them with and without xml:space
            for text in ("price" + space, space + "price"):
                with self.subTest(ascii(text)):
                    before = f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"
                    after = par(text.replace("price", "cost"))
                    self.matches(doc(before), [replace("price", "cost")], doc(after))
                    self.matches(doc(table([before])), [replace("price", "cost")], doc(table([after])))
                    self.differs(doc(before), [replace("price", "cost")], doc(par("cost")))

    def test_empty_cell_takes_the_format_of_its_run_before_that_of_the_mark(self):
        mark = "<w:pPr><w:rPr><w:i/></w:rPr></w:pPr>"
        before = doc(table([f"<w:p>{mark}<w:r>{BOLD}</w:r></w:p>"]))
        self.matches(before, [cell()], doc(table([par("new", BOLD, mark)])))
        self.differs(before, [cell()], doc(table([par("new", "<w:rPr><w:i/></w:rPr>", mark)])))

    def test_added_paragraph_keeps_its_format_when_emptied(self):
        for like, right, wrong in (("same", BOLD, ""), ("plain", "", BOLD)):
            with self.subTest(like):
                before = doc(table([par("A", BOLD)]))
                steps = [add(text="old", like=like), delete(), replace(text=""), cell()]
                self.matches(before, steps, doc(table([par("new", right)])))
                self.differs(before, steps, doc(table([par("new", wrong)])))

    def test_cell_written_twice_keeps_the_format_of_the_first_write(self):
        for first, second in ((BOLD, ""), ("", BOLD)):  # right and wrong format of the last write
            empty_run = f"<w:r>{second}</w:r>" + run("old", first)
            two_texts = run("ab", second) + run("old", first)
            for name, runs, steps in (
                ("emptied", empty_run, [cell(""), cell()]),
                ("emptied twice", empty_run, [cell(""), cell(""), cell()]),
                ("filled between", empty_run, [cell("x"), cell(""), cell()]),
                ("emptied by replace", empty_run, [cell("x"), replace("x", ""), cell()]),
                ("first run emptied before", two_texts, [replace("ab", ""), cell(""), cell()]),
            ):
                with self.subTest(name, first=first):
                    before = doc(table([f"<w:p>{runs}</w:p>"]))
                    self.matches(before, steps, doc(table([par("new", first)])))
                    self.differs(before, steps, doc(table([par("new", second)])))

    def test_cell_emptied_by_replace_takes_the_format_of_its_first_run(self):
        for first, second in ((BOLD, ""), ("", BOLD)):
            before = doc(table([f"<w:p>{run('ab', first)}{run('old', second)}</w:p>"]))
            for order in (("ab", "old"), ("old", "ab")):  # the editor leaves the emptied runs in place
                with self.subTest(order, first=first):
                    steps = [replace(order[0], ""), replace(order[1], ""), cell()]
                    self.matches(before, steps, doc(table([par("new", first)])))
                    self.differs(before, steps, doc(table([par("new", second)])))

    def test_steps_see_what_earlier_steps_made(self):
        self.matches(doc(par("A")), [add(text="old"), replace(), delete()], doc(par("new")))

    def test_what_nobody_sees_is_allowed(self):
        cut = f"<w:p><!-- c -->{run('ne')}<w:proofErr/><w:r/>{run('w')}<w:r><w:lastRenderedPageBreak/></w:r></w:p>"
        self.matches(doc(par("old")), [replace()], doc(cut))

    def test_comment_outside_a_text_element_is_allowed(self):
        for node in ("<!--c-->", "<?p i?>"):
            with self.subTest(node):
                text = f"{node}<w:p>{node}<w:r>{node}<w:t>new</w:t>{node}</w:r>{node}</w:p>{node}"
                self.matches(doc(par("old")), [replace()], doc(text))

    def test_text_across_runs_and_in_a_link(self):
        across = f"<w:p>{run('ol', BOLD)}{run('d')}</w:p>"
        self.matches(doc(across), [replace()], doc(par("new", BOLD)))
        link = "<w:p><w:hyperlink>{}</w:hyperlink></w:p>"
        self.matches(doc(link.format(run("old"))), [replace()], doc(link.format(run("new"))))
        self.differs(doc(link.format(run("old"))), [replace()], doc(par("new")))
        self.matches(doc(link.format(run("A")), par("B")), [delete()], doc(par("B")))

    def test_paragraph_named_by_its_symbol(self):
        for before in ("", "x"):
            with self.subTest(before):
                symbol = f"<w:p><w:r>{BOLD}<w:t>{before}</w:t><w:sym w:char='F04A'/></w:r></w:p>"
                self.matches(doc(symbol), [add(f"{before}\ufffd")], doc(symbol, par("new", BOLD)))
                self.differs(doc(symbol), [add(f"{before}\ufffd")], doc(symbol, par("new")))
        beside = [doc(f"<w:p>{run(text, '', '<w:sym/>')}</w:p>") for text in ("old", "new")]
        self.matches(beside[0], [replace()], beside[1])

    def test_nested_table_is_not_counted(self):
        nested = table([par("A") + table([par("B")])])
        after = table([par("new") + table([par("B")])])
        self.matches(doc(nested, table([par("C")])), [cell()], doc(after, table([par("C")])))
        self.matches(doc(nested, table([par("C")])), [cell(at=(2, 1, 1))], doc(nested, table([par("new")])))

    def test_input_is_left_alone(self):
        before, steps = doc(par("old"), par("A")), [replace(), add(text="a\rb")]
        kept = ElementTree.tostring(before.element), repr(steps)
        compare_docs(before, steps, before)
        self.assertEqual((ElementTree.tostring(before.element), repr(steps)), kept)
