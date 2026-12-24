"""DOCXVERIFY1: original, steps and result of a Word document. Built from XML text here: no file, no library."""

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


def doc(*body, parts=None, rels=None, whole=None):
    """What the library returns, as far as the module looks at it."""
    text = whole or f"<w:document><w:body>{''.join(body)}{END}</w:body></w:document>"
    keep = ElementTree.TreeBuilder(insert_comments=True, insert_pis=True)  # as the library does
    root = ElementTree.fromstring(f'<x xmlns:w="{SPACE}">{text}</x>', ElementTree.XMLParser(target=keep))[0]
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
        small = doc(par("old"))  # document, body, p, r, t, sectPr, pgSz
        for name, cap in (("MAX_ELEMENTS", 7), ("MAX_DEPTH", 5), ("MAX_CHARS", 3)):
            with self.subTest(name):
                with mock.patch.object(docx_verify, name, cap):
                    self.matches(small, [replace()], doc(par("new")))
                with mock.patch.object(docx_verify, name, cap - 1):
                    self.refused("unverifiable:too_large", small, [replace()])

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
        inner = f"<w:p>{run('A')}{par('box')}</w:p>"
        self.unclear(inner + par("B"), delete(), par("B"))

    def test_delete_with_a_page_break(self):
        page = '<w:p><w:r><w:t>A</w:t><w:br w:type="page"/></w:r></w:p>'
        self.unclear(page + par("B"), delete("A\n"), par("B"))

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


class MatchTests(Case):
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
