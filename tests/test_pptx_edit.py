"""PPTXEDIT1: edit steps on a loaded deck. No python-pptx needed: a stand-in deck on ElementTree is used."""

import ast
import copy
import importlib
import io
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree as ET  # nosec B405

from jarvis import pptx_edit, pptx_verify
from jarvis.pptx_edit import Edited, Refused, apply_steps

ROOT = Path(__file__).resolve().parents[1]
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
RID = f"{{{REL}}}id"
SPACES = f'xmlns:p="{P[1:-1]}" xmlns:a="{A[1:-1]}" xmlns:r="{REL}"'
OWN_TEXT = ET.Element.__dict__["text"]


def parse(xml):
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))  # nosec B314
    return ET.fromstring(xml, parser)  # nosec B314


def run(text, props=""):
    return f"<a:r>{props}<a:t>{text}</a:t></a:r>"


def para(*parts, props="", end=""):
    return f"<a:p>{props}{''.join(p if p.startswith('<') else run(p) for p in parts)}{end}</a:p>"


def holder(mark, *paras):
    return (
        f"<p:sp><p:nvSpPr><p:cNvPr id='2' name='x'/><p:cNvSpPr/><p:nvPr>{mark}</p:nvPr></p:nvSpPr><p:spPr/>"
        f"<p:txBody><a:bodyPr/><a:lstStyle/>{''.join(paras)}</p:txBody></p:sp>"
    )


def title(*paras):
    return holder('<p:ph type="title"/>', *(paras or (para("Title"),)))


def body(*paras):
    return holder('<p:ph idx="1"/>', *paras)


def cell(*paras, props=""):
    return f"<a:tc {props}><a:txBody><a:bodyPr/><a:lstStyle/>{''.join(paras)}</a:txBody><a:tcPr/></a:tc>"


def table(*rows):
    rows = "".join(f"<a:tr h='1'>{''.join(row)}</a:tr>" for row in rows)
    return (
        "<p:graphicFrame><p:nvGraphicFramePr/><a:graphic><a:graphicData uri='t'><a:tbl><a:tblPr/><a:tblGrid/>"
        f"{rows}</a:tbl></a:graphicData></a:graphic></p:graphicFrame>"
    )


def group(*shapes):
    return f"<p:grpSp><p:nvGrpSpPr/><p:grpSpPr/>{''.join(shapes)}</p:grpSp>"


def slide_xml(inner, root="sld"):
    tree = f"<p:spTree><p:nvGrpSpPr/><p:grpSpPr/>{inner}</p:spTree>"
    return f"<p:{root} {SPACES}><p:cSld>{tree}</p:cSld><p:clrMapOvr/></p:{root}>"


class PptxElement(ET.Element):
    """Stand-in for the elements of python-pptx: .text of a:p, a:r, a:br and a:fld is their joined content."""

    @property
    def text(self):
        if self.tag == A + "br":
            return "\v"
        if self.tag in (A + "p", A + "r", A + "fld"):
            return "".join(child.text or "" for child in self if child.tag in (A + "r", A + "br", A + "fld", A + "t"))
        return OWN_TEXT.__get__(self)

    @text.setter
    def text(self, value):
        if self.tag in (A + "p", A + "br"):
            raise AttributeError("text")
        OWN_TEXT.__set__(self, value)

    def makeelement(self, tag, attrib):
        return PptxElement(tag, attrib)

    def __deepcopy__(self, memo):
        return twin(self, PptxElement)


def twin(node, kind):
    """A copy of the tree with elements of this class."""
    new = kind(node.tag, dict(node.attrib))
    OWN_TEXT.__set__(new, OWN_TEXT.__get__(node))
    new.tail = node.tail
    new.extend([twin(child, kind) for child in node])
    return new


class Part:
    """Stand-in for a part of the package with its links."""

    def __init__(self, partname, root=None):
        self.partname = partname
        self.rels = {}
        self.slide = SimpleNamespace(element=root)

    def link(self, kind, target, external=False):
        rid = next(f"rId{n}" for n in range(1, 1000) if f"rId{n}" not in self.rels)
        self.rels[rid] = SimpleNamespace(reltype=f"{REL}/{kind}", target_part=target, is_external=external)
        if external:
            del self.rels[rid].target_part  # the library raises here too
        return rid


class DeckPart(Part):
    outside = ()  # the links of the package itself, besides the one to this part

    def related_part(self, rid):
        return self.rels[rid].target_part

    def relate_to(self, part, reltype):
        for rid, link in self.rels.items():
            if link.reltype == reltype and not link.is_external and link.target_part is part:
                return rid
        return self.link(reltype.rsplit("/", 1)[1], part)

    def drop_rel(self, rid):
        if sum(node.get(RID) == rid for node in self.slide.element.iter()) < 2:
            self.rels.pop(rid)

    def rename_slide_parts(self, rids):
        for number, rid in enumerate(rids, 1):
            self.related_part(rid).partname = f"/ppt/slides/slide{number}.xml"

    @property
    def package(self):
        return SimpleNamespace(iter_parts=self._reachable, iter_rels=self._links)

    def _links(self):
        return iter([*self.outside, *(link for part in self._reachable() for link in part.rels.values())])

    def _reachable(self):
        seen, left = [], [self]
        while left:
            part = left.pop()
            if not any(part is one for one in seen):
                seen.append(part)
                left += [link.target_part for link in part.rels.values() if not link.is_external]
        return iter(seen)


class Deck:
    """Stand-in for the presentation object of python-pptx, as far as pptx_edit uses it."""

    NEW = holder('<p:ph type="title"/>', "<a:p/>") + holder('<p:ph idx="1"/>', "<a:p/>")

    def __init__(self, *slides, lists="", layouts=("title", "obj"), kind=ET.Element, ids="<p:sldIdLst/>"):
        self.kind = kind
        self.element = twin(parse(f"<p:presentation {SPACES}><p:sldMasterIdLst/>{ids}{lists}</p:presentation>"), kind)
        self.part = DeckPart("/ppt/presentation.xml", self.element)
        self.slide_masters = []
        self.add_master(*layouts)
        self.slide_layouts = self.slide_masters[0].slide_layouts  # as the library: those of the first master
        self.slides = self
        self.used = []
        for inner in slides:
            self.append(slide_xml(inner))

    def add_master(self, *layouts):
        layouts = [SimpleNamespace(element=parse(
            f'<p:sldLayout {SPACES} type="{name}"><p:cSld><p:spTree/></p:cSld></p:sldLayout>')) for name in layouts]
        self.slide_masters.append(SimpleNamespace(slide_layouts=layouts))

    @property
    def ids(self):
        found = self.element.find(P + "sldIdLst")
        return [] if found is None else found

    def append(self, xml):
        if self.element.find(P + "sldIdLst") is None:
            self.element.insert(1, self.element.makeelement(P + "sldIdLst", {}))
        part = Part(f"/ppt/slides/slide{len(self.ids) + 1}.xml", twin(parse(xml), self.kind))
        number = max([255] + [int(entry.get("id")) for entry in self.ids]) + 1
        rid = self.part.link("slide", part)
        self.ids.append(self.ids.makeelement(P + "sldId", {"id": str(number), RID: rid}))
        return part

    def add_slide(self, layout):
        self.used.append(layout)
        self.append(slide_xml(self.NEW))

    def parts(self):
        return [self.part.related_part(entry.get(RID)) for entry in self.ids if entry.tag == P + "sldId"]

    def tree(self, number):
        return self.parts()[number - 1].slide.element.find(f"{P}cSld/{P}spTree")


def shape(node):
    """Tags, attributes and text without prefixes, to compare parts of a deck."""
    tag = node.tag if isinstance(node.tag, str) else "comment"
    return (tag, dict(node.attrib), OWN_TEXT.__get__(node) or "", node.tail or "", [shape(child) for child in node])


def state(deck):
    """All that a refusal must leave alone. A link may get another id, so its target stands for it."""
    slides = [(id(p), p.partname, [id(c) for c in p.slide.element.iter()], shape(p.slide.element)) for p in deck.parts()]
    links = sorted((id(link.target_part), link.reltype) for link in deck.part.rels.values() if not link.is_external)
    return slides, [entry.get("id") for entry in deck.ids], links, len(deck.element)


def texts(deck, number=1):
    """The text of every paragraph of a slide."""
    return [
        "".join("\n" if n.tag == A + "br" else n.text or "" for n in p.iter() if n.tag in (A + "br", A + "t"))
        for p in deck.tree(number).iter(A + "p")
    ]


def heads(deck):
    return [texts(deck, number)[0] for number in range(1, len(deck.parts()) + 1)]


def names(deck):
    return [part.partname.rsplit("/", 1)[1] for part in deck.parts()]


def set_title(slide, text):
    return {"op": "set_title", "slide": slide, "text": text}


def set_bullet(slide, bullet, text):
    return {"op": "set_bullet", "slide": slide, "bullet": bullet, "text": text}


def set_cell(slide, number, row, column, text):
    return {"op": "set_cell", "slide": slide, "table": number, "row": row, "column": column, "text": text}


def add(after, head, *bullets):
    return {"op": "add_slide", "after": after, "title": head, "bullets": list(bullets)}


def delete(slide):
    return {"op": "delete_slide", "slide": slide}


def move(slide, to):
    return {"op": "move_slide", "slide": slide, "to": to}


FULL = title() + body(para("one"), para("two")) + table([cell(para("x")), cell("<a:p/>")])


class Case(unittest.TestCase):
    def refused(self, reason, deck, *steps):
        """Refused alone and behind good steps that touch the deck; it is as before both times."""
        before = state(deck)
        last = len(deck.parts())
        good = [add(last, "new", "b"), set_title(last + 1, "newer"), delete(last + 1)]
        for plan in (list(steps), good + list(steps)):
            self.assertEqual(apply_steps(deck, plan), Refused(reason))
            self.assertEqual(state(deck), before)

    def edited(self, deck, *steps):
        self.assertEqual(apply_steps(deck, list(steps)), Edited(len(steps)))
        return deck


class Text(str):
    pass


class Number(int):
    pass


class ContractTests(Case):
    def test_unknown_step_refused(self):
        for op in ("move", "", None, 1, ["set_title"], Text("set_title"), "check", "commit", "undo", "_gone", "__init__"):
            self.refused("unknown_step", Deck(FULL), {"op": op, "slide": 1, "text": "x"})
        self.refused("unknown_step", Deck(FULL), {"slide": 1, "text": "x"})

    def test_slide_missing_refused(self):
        steps = (set_title(3, "x"), set_bullet(3, "one", "x"), set_cell(3, 1, 1, 1, "x"), add(3, "x"), delete(3))
        for step in (*steps, move(3, 1), move(1, 3)):
            self.refused("slide_missing", Deck(FULL, FULL), step)

    def test_target_missing_refused(self):
        self.refused("target_missing", Deck(body(para("one"))), set_title(1, "x"))
        for step in (set_bullet(1, "three", "x"), set_bullet(1, "on", "x"), set_bullet(1, "One", "x")):
            self.refused("target_missing", Deck(FULL), step)
        for place in ((2, 1, 1), (1, 2, 1), (1, 1, 3)):
            self.refused("target_missing", Deck(FULL), set_cell(1, *place, "x"))

    def test_target_found_twice_refused(self):
        step = set_bullet(1, "one", "x")
        self.refused("target_not_unique", Deck(body(para("one"), para("one"))), step)
        elsewhere = (title(para("one")), table([cell(para("one"))]), holder("", para("one")), group(body(para("one"))))
        for other in elsewhere:
            self.refused("target_not_unique", Deck(body(para("one")) + other), step)
        self.refused("target_not_unique", Deck(title() + title()), set_title(1, "x"))
        self.refused("target_not_unique", Deck(title() + group(holder('<p:ph type="ctrTitle"/>'))), set_title(1, "x"))

    def test_failing_step_leaves_nothing_half_done(self):
        good = [set_title(1, "a"), set_bullet(2, "one", "b"), set_cell(1, 1, 1, 1, "c"), add(0, "d", "e")]
        good += [delete(2), move(1, 2)]
        for kind in (ET.Element, PptxElement):
            deck = Deck(FULL, FULL, FULL, kind=kind)
            before = state(deck)
            for number in range(1, len(good) + 1):
                self.assertEqual(apply_steps(deck, good[:number] + [set_title(9, "x")]), Refused("slide_missing"))
                self.assertEqual(state(deck), before)
            self.edited(deck, *good)

    def test_other_slides_unchanged(self):
        deck = Deck(FULL, FULL, FULL)
        before = state(deck)[0]
        self.edited(deck, set_title(2, "a"), set_bullet(2, "one", "b"), set_cell(2, 1, 1, 1, "c"))
        after = state(deck)[0]
        self.assertEqual((after[0], after[2]), (before[0], before[2]))
        self.assertEqual(texts(deck, 2), ["a", "b", "two", "c", ""])
        self.edited(deck, add(1, "new", "n"), move(3, 1), delete(4))
        self.assertEqual([part[0] for part in state(deck)[0]][:2], [after[1][0], after[0][0]])
        self.assertEqual(state(deck)[0][1][2:], after[0][2:])


class PlanTests(Case):
    def test_steps_must_be_a_filled_list(self):
        deck = Deck(FULL)
        for steps in (None, "x", {}, 5, [], (), iter([set_title(1, "x")]), {"op": "set_title"}):
            self.assertEqual(apply_steps(deck, steps), Refused("bad_input:steps"))
        self.assertEqual(apply_steps(deck, (set_title(1, "x"),)), Edited(1))

    def test_too_many_steps_refused(self):
        with mock.patch.object(pptx_edit, "MAX_STEPS", 2):
            self.assertEqual(apply_steps(Deck(FULL), [set_title(1, "x")] * 3), Refused("too_many_steps"))
            self.assertEqual(apply_steps(Deck(FULL), [set_title(1, "x")] * 2), Edited(2))

    def test_step_must_be_a_plain_dict_with_the_exact_keys(self):
        class Step(dict):
            pass

        good = set_title(1, "x")
        for step in (None, "x", [], Step(good), {**good, "more": 1}, {"op": "set_title", "slide": 1}, {**good, 1: 1}):
            self.refused("bad_input:step", Deck(FULL), step)
        odd = {Text(key): value for key, value in good.items()}
        self.refused("bad_input:step", Deck(FULL), odd)
        self.refused("bad_input:step", Deck(FULL), {**good, "bullets": []})
        self.refused("bad_input:step", Deck(FULL), {"op": "add_slide", "after": 0, "title": "x"})

    def test_bad_text_refused(self):
        for text in (None, 1, b"x", Text("x"), "", "a\x00", "a\x0b", "\ud800", "\ufffe"):
            for step in (set_title(1, text), set_bullet(1, "one", text), set_bullet(1, text, "x"), add(0, text)):
                self.refused("bad_input:text", Deck(FULL), step)
            self.refused("bad_input:text", Deck(FULL), add(0, "x", text))
            if text != "":
                self.refused("bad_input:text", Deck(FULL), set_cell(1, 1, 1, 1, text))

    def test_long_text_refused(self):
        with mock.patch.object(pptx_edit, "MAX_TEXT", 5):
            self.refused("bad_input:text", Deck(FULL), set_title(1, "123456"))
            self.edited(Deck(FULL), set_title(1, "12345"))

    def test_bad_bullets_refused(self):
        for bullets in (None, "ab", ("a",), {"a": 1}):
            self.refused("bad_input:bullets", Deck(FULL), {**add(0, "x"), "bullets": bullets})
        with mock.patch.object(pptx_edit, "MAX_BULLETS", 2):
            self.refused("bad_input:bullets", Deck(FULL), add(0, "x", "a", "b", "c"))
            self.edited(Deck(FULL), add(0, "x", "a", "b"))

    def test_all_texts_together_are_bounded(self):
        with mock.patch.object(pptx_edit, "MAX_TOTAL_CHARS", 20):
            for step in (add(0, "a", "b" * 20), set_bullet(1, "b" * 10, "a" * 11)):
                self.assertEqual(apply_steps(Deck(FULL), [step]), Refused("too_many_chars"))
            self.assertEqual(apply_steps(Deck(FULL), [set_title(1, "a" * 11)] * 2), Refused("too_many_chars"))
            self.edited(Deck(FULL), set_title(1, "a" * 10), set_title(1, "a" * 10))

    def test_bad_position_refused(self):
        steps = (set_title(1, "x"), set_bullet(1, "one", "x"), set_cell(1, 1, 1, 1, "x"), add(1, "x"), delete(1), move(1, 1))
        for step in steps:
            for key in set(step) & {"slide", "table", "row", "column", "to", "after"}:
                for value in (None, "1", 1.0, True, Number(1), -1, *(() if key == "after" else (0,))):
                    self.refused("bad_input:position", Deck(FULL, FULL), {**step, key: value})

    def test_steps_of_the_caller_stay_as_they_are(self):
        steps = [set_title(1, "a\r\nb"), add(0, "c", "d\r")]
        before = copy.deepcopy(steps)
        self.edited(Deck(FULL), *steps)
        self.assertEqual(steps, before)


class DocumentTests(Case):
    def bad(self, deck, spoil=None):
        if spoil:
            spoil(deck)
        self.assertEqual(apply_steps(deck, [set_title(1, "x")]), Refused("bad_input:document"))

    def test_not_a_deck_refused(self):
        for thing in (None, 1, "x", [], SimpleNamespace(element=None, part=None)):
            self.bad(thing)
        self.assertEqual(apply_steps(Deck(), [set_title(1, "x")]), Refused("slide_missing"))

    def test_deck_that_is_not_built_as_expected_refused(self):
        def second_list(deck):
            deck.element.append(deck.element.makeelement(P + "sldIdLst", {}))

        def other_entry(deck):
            deck.ids.append(deck.ids.makeelement(P + "other", {}))

        def other_entry_with_a_link(deck):
            deck.ids[0].tag = P + "other"

        def same_part_twice(deck):
            deck.ids.append(copy.deepcopy(deck.ids[0]))

        def lost_link(deck):
            deck.part.rels.clear()

        def second_tree(deck):
            deck.parts()[0].slide.element.find(P + "cSld").append(deck.tree(1))

        def second_content(deck):
            deck.parts()[0].slide.element.append(deck.parts()[0].slide.element[0])

        def other_root(deck):
            deck.element.tag = P + "other"

        def other_slide(deck):
            deck.parts()[0].slide.element.tag = P + "notes"

        spoils = (second_list, other_entry, other_entry_with_a_link, same_part_twice, lost_link, second_tree, second_content)
        for spoil in (*spoils, other_root, other_slide):
            with self.subTest(spoil.__name__):
                self.bad(Deck(FULL), spoil)
        self.assertEqual(apply_steps(Deck(ids=""), [set_title(1, "x")]), Refused("slide_missing"))

    def test_large_slide_refused_and_only_when_edited(self):
        deck = Deck(FULL, title())
        size = sum(1 for _ in deck.tree(1).iter())
        with mock.patch.object(pptx_edit, "MAX_ELEMENTS", size - 1):
            self.assertEqual(apply_steps(deck, [set_title(1, "x")]), Refused("slide_too_large"))
            self.assertEqual(apply_steps(deck, [set_bullet(1, "none", "x")]), Refused("slide_too_large"))
            self.edited(deck, set_title(2, "x"))

    def test_deep_slide_refused(self):
        def depth(node):
            return 1 + max(map(depth, node), default=0)

        plain, deep = Deck(title()), Deck(title() + group(body(para("a"))))
        levels = depth(plain.tree(1))
        self.assertEqual(depth(deep.tree(1)), levels + 1)
        with mock.patch.object(pptx_edit, "MAX_DEPTH", levels):
            self.edited(plain, set_title(1, "x"))
            self.assertEqual(apply_steps(deep, [set_title(1, "x")]), Refused("slide_too_large"))
        for old in (para(end="<a:endParaRPr><a:ln><a:x/></a:ln></a:endParaRPr>"), "<a:p/>"):  # the result is deeper
            deck = Deck(title(old))
            before, levels = state(deck), depth(deck.tree(1))
            with mock.patch.object(pptx_edit, "MAX_DEPTH", levels):
                self.assertEqual(apply_steps(deck, [set_title(1, "x")]), Refused("slide_too_large"))
                self.assertEqual(state(deck), before)
            with mock.patch.object(pptx_edit, "MAX_DEPTH", levels + 1):
                self.edited(deck, set_title(1, "x"))

    def test_growth_of_the_edited_slide_is_bounded(self):
        size = sum(1 for _ in Deck(title()).tree(1).iter())
        with mock.patch.object(pptx_edit, "MAX_ELEMENTS", size + 40):
            self.edited(Deck(title()), set_title(1, "\n" * 9))
            self.assertEqual(apply_steps(Deck(title()), [set_title(1, "\n" * 10)]), Refused("slide_too_large"))
            small = Deck(title())
            steps = [set_title(1, "\n" * 5)] * 2
            self.assertEqual(apply_steps(small, steps), Refused("slide_too_large"))
            fat = Deck(title(para(run("a", f"<a:rPr lang='{'x' * 900}'><a:ln/></a:rPr>"))))
            self.assertEqual(apply_steps(fat, [set_title(1, "\n\n")]), Refused("slide_too_large"))

    def test_all_content_of_a_copied_format_is_charged(self):
        long = " " * 3000
        kinds = {
            "text": f"<a:ln>{long}</a:ln>",
            "tail": f"<a:ln/>{long}",
            "comment": f"<a:ln><!--{long}--></a:ln>",
            "value": f"<a:ln w='{long}'/>",
            "attribute": f"<a:ln {'w' * 3000}='1'/>",
            "tag": f"<a:{'w' * 3000}/>",
        }
        for name, inner in kinds.items():
            for old in (para(run("a", f"<a:rPr>{inner}</a:rPr>")), para(end=f"<a:endParaRPr>{inner}</a:endParaRPr>")):
                with self.subTest(name), mock.patch.object(pptx_edit, "MAX_ELEMENTS", 200):
                    self.edited(Deck(title(old)), set_title(1, "x"))
                    with mock.patch.object(pptx_edit._Slide, "_styled", side_effect=AssertionError("copied")):
                        self.assertEqual(apply_steps(Deck(title(old)), [set_title(1, "\n\n\n")]), Refused("slide_too_large"))

    def test_text_of_a_comment_is_found_when_its_base_class_has_none(self):
        class Base:  # as in lxml: the text of an element, none for a comment
            text = property(lambda self: None)

        class Comment(Base):
            tag = staticmethod(ET.Comment)
            text = "note"

        self.assertEqual(pptx_edit._raw(Comment()), "note")
        node = SimpleNamespace(tag=ET.ProcessingInstruction, target="t" * 300, text="", attrib={}, tail=None)
        self.assertEqual(pptx_edit._chars(node), 300)

    def test_format_is_copied_whole(self):
        class Style(PptxElement):  # stands for an element with a declaration of its own
            def __deepcopy__(self, memo):
                return twin(self, Style)

        for tag in ("rPr", "endParaRPr"):
            style = Style(A + tag, {"lang": "tr"})
            style.tail = "\n"
            new = pptx_edit._Slide._styled(SimpleNamespace(tree=PptxElement("x")), "r", style)[0]
            self.assertIsInstance(new, Style)
            self.assertEqual((new.tag, new.tail, style.tag, style.tail), (A + "rPr", None, A + tag, "\n"))

    def test_layout_is_counted_before_the_library_copies_it(self):
        deck = Deck(FULL)
        deck.slide_layouts[1].element.extend([ET.Element(P + "ph") for _ in range(3)])
        with mock.patch.object(pptx_edit, "MAX_PLACEHOLDERS", 2):
            self.assertEqual(apply_steps(deck, [add(0, "x")]), Refused("slide_too_large"))
        self.assertEqual(deck.used, [])
        with mock.patch.object(pptx_edit, "MAX_PLACEHOLDERS", 3):
            self.edited(deck, add(0, "x"))

    def test_content_of_a_copied_paragraph_is_charged_before_the_copy(self):
        old = f"<a:p><a:pPr><a:tab/>{' ' * 9000}</a:pPr></a:p>"
        big = mock.patch.object(Deck, "NEW", title("<a:p/>") + body(old))
        with big, mock.patch.object(pptx_edit, "MAX_ELEMENTS", 400):
            self.edited(Deck(FULL), add(0, "x", "a", "b"))
            self.assertEqual(apply_steps(Deck(FULL), [add(0, "x", *"abcdefgh")]), Refused("slide_too_large"))
        with big, mock.patch.object(pptx_edit, "MAX_ELEMENTS", 150):
            with mock.patch.object(pptx_edit._Slide, "write") as write:
                self.assertEqual(apply_steps(Deck(FULL), [add(0, "x", "a", "b")]), Refused("slide_too_large"))
            self.assertEqual(write.call_count, 1)  # the title only: the paragraph was not copied

    def test_namespaces_that_a_copy_carries_are_charged(self):
        def spaces(prefix, *tags, uri="u" * 3000):  # as in lxml: every declaration that holds at the element
            names = property(lambda node: {prefix: uri} if not tags or node.tag in tags else {})
            return mock.patch.object(PptxElement, "nsmap", names, create=True)

        old = title(para(run("a", "<a:rPr><a:ln/></a:rPr>")))
        cases = [spaces(prefix, *tags) for prefix in ("x", None) for tags in ((A + "ln",), (A + "rPr", A + "ln"))]
        cases.append(spaces("x" * 3000, uri="u"))  # known on the slide, but written with each name
        for number, case in enumerate(cases):
            with self.subTest(number):
                with case, mock.patch.object(pptx_edit, "MAX_ELEMENTS", 200):
                    self.edited(Deck(old, kind=PptxElement), set_title(1, "x"))
                    with mock.patch.object(pptx_edit._Slide, "_styled", side_effect=AssertionError("copied")):
                        deck = Deck(old, kind=PptxElement)
                        self.assertEqual(apply_steps(deck, [set_title(1, "\n\n\n")]), Refused("slide_too_large"))
        size = sum(1 for _ in Deck(old).tree(1).iter())
        with mock.patch.object(pptx_edit, "MAX_ELEMENTS", size + 20):
            self.edited(Deck(old, kind=PptxElement), set_title(1, "x"))
            for tag in (P + "spTree", A + "bodyPr"):
                with spaces("x", tag):
                    deck = Deck(old, kind=PptxElement)
                    self.assertEqual(apply_steps(deck, [set_title(1, "x")]), Refused("slide_too_large"))
        new = mock.patch.object(Deck, "NEW", title("<a:p/>") + body("<a:p><a:pPr><a:tab/></a:pPr></a:p>"))
        with new, spaces("x", A + "tab"), mock.patch.object(pptx_edit, "MAX_ELEMENTS", 80):
            self.edited(Deck(FULL, kind=PptxElement), add(0, "x", "a"))
            with mock.patch.object(pptx_edit._Slide, "write") as write:
                deck = Deck(FULL, kind=PptxElement)
                self.assertEqual(apply_steps(deck, [add(0, "x", "a", "b")]), Refused("slide_too_large"))
            self.assertEqual(write.call_count, 1)

    def test_namespaces_that_the_slide_has_already_are_not_charged_again(self):
        old = title(para(run("a", "<a:rPr><a:ln/></a:rPr>")))
        for known in ({"x": "u" * 3000}, {None: None}):  # None: xmlns=""
            names = property(lambda node, known=known: known)
            with mock.patch.object(PptxElement, "nsmap", names, create=True):
                with self.subTest(len(str(known))), mock.patch.object(pptx_edit, "MAX_ELEMENTS", 200):
                    self.edited(Deck(old, kind=PptxElement), set_title(1, "\n" * 9))
        bare = property(lambda node: {None: None} if node.tag == A + "ln" else {None: "u"})
        with mock.patch.object(PptxElement, "nsmap", bare, create=True):
            self.edited(Deck(old, kind=PptxElement), set_title(1, "x"))
        style = PptxElement(A + "rPr")
        style.append(PptxElement(A + "ln"))
        own = property(lambda node: {} if node.tag == A + "p" else {"x": "u" * 1000})
        with mock.patch.object(PptxElement, "nsmap", own, create=True):  # declared on rPr: paid there, not on ln
            self.assertEqual(pptx_edit._weight(style, PptxElement(A + "p")), 12)

    def test_namespaces_in_force_cost_nothing_on_an_ordinary_slide(self):
        tree = PptxElement(P + "spTree")
        for _ in range(299):
            tree.append(PptxElement(A + "tc"))
        for number, size in ((10, 300), (11, 303), (110, 603)):  # 300 elements, the declarations are paid once
            names = {f"{index:03}": "" for index in range(number)}
            with self.subTest(number), mock.patch.object(PptxElement, "nsmap", names, create=True):
                self.assertEqual(pptx_edit._measure(tree), size)
                with mock.patch.object(pptx_edit, "MAX_ELEMENTS", size - 1), self.assertRaises(pptx_edit._Stop):
                    pptx_edit._measure(tree)

    def test_namespace_that_many_elements_inherit_is_charged_at_each(self):
        rows = para("a") * 60
        for names in ({f"n{index}": "u" * 1000 for index in range(8)}, {"n" * 8000: "u"}, {None: "u" * 8000}):
            with mock.patch.object(PptxElement, "nsmap", names, create=True):
                with self.subTest(len(names)), mock.patch.object(pptx_edit, "MAX_ELEMENTS", 3000):
                    deck = Deck(title() + body(rows), kind=PptxElement)
                    before = state(deck)
                    with mock.patch.object(pptx_edit.copy, "deepcopy", side_effect=AssertionError("copied")):
                        self.assertEqual(apply_steps(deck, [set_title(1, "x")]), Refused("slide_too_large"))
                    self.assertEqual(state(deck), before)
                    self.edited(Deck(title(), kind=PptxElement), set_title(1, "x"))  # few elements hold it

    def test_measure_holds_the_namespaces_of_one_branch_only(self):
        class Names(dict):
            __hash__ = object.__hash__

        tree = PptxElement(P + "spTree")
        for _ in range(50):
            tree.append(PptxElement(A + "tc"))
            tree[-1].append(PptxElement(A + "p"))
        alive, most = weakref.WeakSet(), []

        def names(node):
            new = Names(x="u")
            alive.add(new)
            most.append(len(alive))
            return new

        with mock.patch.object(PptxElement, "nsmap", property(names), create=True):
            self.assertEqual(pptx_edit._measure(tree), 101)
        self.assertLessEqual(max(most), 5)

    def test_texts_and_values_are_charged_before_the_slide_is_copied(self):
        long = "y" * 8000
        kinds = {
            "text": body(para(long)),
            "tail": f"<p:pic/>{long}",
            "comment": f"<!--{long}-->",
            "value": f"<p:pic descr='{long}'/>",
        }
        for kind in (ET.Element, PptxElement):
            for name, inner in kinds.items():
                with self.subTest(name), mock.patch.object(pptx_edit, "MAX_ELEMENTS", 80):
                    deck = Deck(title() + inner, kind=kind)
                    before = state(deck)
                    with mock.patch.object(pptx_edit.copy, "deepcopy", side_effect=AssertionError("copied")):
                        self.assertEqual(apply_steps(deck, [set_title(1, "x")]), Refused("slide_too_large"))
                    self.assertEqual(state(deck), before)
                    self.edited(Deck(title() + inner.replace(long, "y" * 500), kind=kind), set_title(1, "x"))

    def test_joined_text_of_the_library_is_charged_once(self):
        tree = Deck(body(para("y" * 1000)), kind=PptxElement).tree(1)
        self.assertEqual(pptx_edit._measure(tree), sum(1 for _ in tree.iter()) + 10)

    def test_weighing_a_style_stops_at_the_limit(self):
        style = PptxElement(A + "rPr")
        for _ in range(50):
            style.append(PptxElement(A + "ln"))
        read = []
        names = property(lambda node: read.append(node) or {f"x{len(read)}": "u" * 999})
        with mock.patch.object(PptxElement, "nsmap", names, create=True):
            with mock.patch.object(pptx_edit, "MAX_ELEMENTS", 30), self.assertRaises(pptx_edit._Stop):
                pptx_edit._weight(style, PptxElement(A + "p"))
        self.assertEqual(len(read), 4)  # the place, the style and two of its children

    def test_growth_of_a_new_slide_is_bounded(self):
        big = Deck.NEW.replace("<a:p/></p:txBody></p:sp>", f"<a:p><a:pPr>{'<a:tab/>' * 50}</a:pPr></a:p></p:txBody></p:sp>")
        with mock.patch.object(Deck, "NEW", big), mock.patch.object(pptx_edit, "MAX_ELEMENTS", 400):
            self.edited(Deck(FULL), add(0, "x", "a"))
            self.assertEqual(apply_steps(Deck(FULL), [add(0, "x", *"abcdefgh")]), Refused("slide_too_large"))


class PlainTests(Case):
    def not_plain(self, *paras):
        for paragraph in paras:
            with self.subTest(paragraph):
                self.refused("target_not_plain", Deck(title(paragraph)), set_title(1, "x"))
                self.refused("target_not_plain", Deck(table([cell(paragraph)])), set_cell(1, 1, 1, 1, "x"))

    def test_paragraph_with_more_than_runs_refused(self):
        link = "<a:rPr><a:hlinkClick r:id='rId1'/></a:rPr>"
        self.not_plain(
            para("a", "<a:fld id='1' type='slidenum'><a:t>1</a:t></a:fld>"),
            para("a", "<a:math/>"),
            para(run("a", link)),
            para(run("a", link.replace("Click", "MouseOver"))),
            para("a", end="<a:endParaRPr><a:hlinkClick/></a:endParaRPr>"),
            para("a", "<!--c-->"),
            para("<a:r><a:x/><a:t>a</a:t></a:r>"),
            para("<a:br><a:t>a</a:t></a:br>"),
            para("<a:r><a:t>a<a:x/></a:t></a:r>"),
        )
        self.refused("target_not_plain", Deck(body(para("a", "<a:fld><a:t>1</a:t></a:fld>"))), set_bullet(1, "a1", "x"))

    def test_shape_with_a_link_of_its_own_refused(self):
        named = "<p:cNvPr id='2' name='x'/>"
        for link in ("<a:hlinkClick r:id='rId1'/>", "<a:hlinkClick r:id='' action='ppaction://x'/>", "<a:hlinkHover r:id='rId1'/>"):
            linked = f"<p:cNvPr id='2' name='x'>{link}</p:cNvPr>"
            head, points = title().replace(named, linked), body(para("one")).replace(named, linked)
            with self.subTest(link):
                self.refused("target_not_plain", Deck(head), set_title(1, "x"))
                self.refused("target_not_plain", Deck(points), set_bullet(1, "one", "x"))
                self.edited(Deck(title() + points + body(para("two"))), set_title(1, "x"), set_bullet(1, "two", "y"))
                self.edited(Deck(head + body(para("two"))), set_bullet(1, "two", "y"))

    def refused_with(self, old, new):
        """Both placeholders are refused when ``new`` stands for ``old``, and edited without it."""
        for kind in (ET.Element, PptxElement):
            for shape, step in ((title(), set_title(1, "x")), (body(para("one")), set_bullet(1, "one", "x"))):
                with self.subTest(new, kind=kind, step=step["op"]):
                    self.assertIn(old, shape)
                    self.edited(Deck(shape, kind=kind), step)
                    self.refused("target_not_plain", Deck(shape.replace(old, new), kind=kind), step)

    def test_neg_wrapped_link_of_the_shape_refused(self):
        mc = "xmlns:mc='http://schemas.openxmlformats.org/markup-compatibility/2006'"
        link = "<a:hlinkClick r:id='rId1'/>"
        choice = f"<mc:Choice Requires='a'>{link}</mc:Choice>"
        for inner in (f"<mc:AlternateContent {mc}>{choice}</mc:AlternateContent>",
                      f"<q:w xmlns:q='urn:q'>{link}</q:w>",
                      f"<mc:AlternateContent {mc}><mc:Choice Requires='a'/><mc:Fallback>{link}</mc:Fallback></mc:AlternateContent>",
                      f"<q:w xmlns:q='urn:q'><!--c--><mc:AlternateContent {mc}>{choice}</mc:AlternateContent></q:w>",
                      "<q:w xmlns:q='urn:q'><a:hlinkHover r:id='rId1'/></q:w>",
                      "<q:w xmlns:q='urn:q'><a:hlinkMouseOver r:id='rId1'/></q:w>",
                      f"<q:extLst xmlns:q='urn:q'>{link}</q:extLst>",
                      f"<extLst>{link}</extLst>",
                      f"<a:extLst><a:ext uri='x'/></a:extLst><q:w xmlns:q='urn:q'>{link}</q:w>",
                      f"<q:w xmlns:q='urn:q'>{link}</q:w><a:extLst><a:ext uri='x'/></a:extLst>"):
            self.refused_with("<p:cNvPr id='2' name='x'/>", f"<p:cNvPr id='2' name='x'>{inner}</p:cNvPr>")

    def test_neg_link_beside_the_name_of_the_shape_refused(self):
        link = "<a:hlinkClick r:id='rId1'/>"
        self.refused_with("</p:nvPr>", link + "</p:nvPr>")
        self.refused_with("</p:nvSpPr>", link + "</p:nvSpPr>")
        self.refused_with("</p:nvSpPr>", f"<q:w xmlns:q='urn:q'>{link}</q:w></p:nvSpPr>")

    def test_link_in_an_extension_list_of_the_name_does_not_refuse(self):
        named = "<p:cNvPr id='2' name='x'/>"
        for tag in ("a", "p"):
            for inner in ("<a:hlinkClick r:id='rId1'/>", "<q:w xmlns:q='urn:q'><a:hlinkHover r:id='rId1'/></q:w>"):
                data = f"<{tag}:extLst><{tag}:ext uri='x'>{inner}</{tag}:ext></{tag}:extLst>"
                shapes = (title() + body(para("one"))).replace(named, f"<p:cNvPr id='2' name='x'>{data}</p:cNvPr>")
                self.assertEqual(shapes.count("hlink"), 2)
                for kind in (ET.Element, PptxElement):
                    with self.subTest(data, kind=kind):
                        self.edited(Deck(shapes, kind=kind), set_title(1, "x"), set_bullet(1, "one", "y"))

    def test_extension_link_does_not_refuse(self):
        named, plain = "<p:cNvPr id='2' name='x'/>", "</p:nvPr>"
        data = "<p:extLst><p:ext uri='x'><a:hlinkClick r:id='rId1'/></p:ext></p:extLst></p:nvPr>"
        head, points = title().replace(plain, data), body(para("one"), para("two")).replace(plain, data)
        self.assertIn("hlinkClick", head)
        self.assertIn("hlinkClick", points)
        for kind in (ET.Element, PptxElement):
            deck = self.edited(Deck(head + points, kind=kind), set_title(1, "x"), set_bullet(1, "one", "y"))
            self.assertEqual(sum(node.tag == A + "hlinkClick" for node in deck.tree(1).iter()), 2)
        linked = head.replace(named, "<p:cNvPr id='2' name='x'><a:hlinkClick r:id='rId1'/></p:cNvPr>")
        self.assertNotEqual(linked, head)
        self.refused("target_not_plain", Deck(linked), set_title(1, "x"))  # beside it a link of the shape still counts

    def test_comment_inside_a_text_is_not_read(self):
        for split in ("o<!--comment-->ne", "o<?pi comment?>ne", "<!--c-->one", "one<!--c-->"):
            old = para(f"<a:r><a:t>{split}</a:t></a:r>")
            for kind in (ET.Element, PptxElement):
                with self.subTest(split):
                    self.refused("target_not_unique", Deck(body(para("one"), old), kind=kind), set_bullet(1, "one", "x"))
                    self.refused("target_not_plain", Deck(body(old), kind=kind), set_bullet(1, "one", "x"))
        self.refused("target_not_plain", Deck(body(para("o", "<!--comment-->", "ne"))), set_bullet(1, "one", "x"))
        blank = Deck(body(para("<a:r><a:t>a<!--c--> <!--c-->b</a:t></a:r>")))
        self.refused("target_not_plain", blank, set_bullet(1, "a b", "x"))
        self.refused("target_missing", blank, set_bullet(1, "ab", "x"))

    def test_hidden_text_is_not_part_of_a_bullet(self):
        hidden = "<a:extLst><a:ext><a:t>no</a:t></a:ext></a:extLst>"
        twins = (
            para("one", props=f"<a:pPr>{hidden}</a:pPr>"),
            para(run("one", f"<a:rPr>{hidden}</a:rPr>")),
            para("one", end=f"<a:endParaRPr>{hidden}</a:endParaRPr>"),
            para("one", "<a:math><a:r><a:t>no</a:t></a:r></a:math>"),
            para("one", "<a:math><a:t>no</a:t></a:math>"),
            para(f"<a:fld><a:pPr>{hidden}</a:pPr><a:t>one</a:t></a:fld>"),
        )
        for old in twins:
            with self.subTest(old):
                deck = Deck(body(para("one"), old))
                self.refused("target_not_unique", deck, set_bullet(1, "one", "x"))
                for text in ("oneno", "noone"):
                    self.refused("target_missing", deck, set_bullet(1, text, "x"))

    def test_stray_text_is_not_part_of_a_bullet(self):
        stray = Deck(body(para("one"), para(run("o") + "ne"), para("two")))
        self.refused("target_not_plain", stray, set_bullet(1, "o", "x"))
        self.edited(stray, set_bullet(1, "one", "x"))
        self.edited(Deck(body("<a:p>\n <a:r> <a:t>one</a:t>\t</a:r>\r\n</a:p>\n", para("two"))), set_bullet(1, "one", "x"))

    def test_stray_text_refused(self):
        self.not_plain(para("a", "<a:r/>KEEP"), para("<a:r>KEEP</a:r>"), para("<a:br>KEEP</a:br>"), "<a:p>KEEP</a:p>")
        self.refused("target_not_plain", Deck(body(para("a", "<a:r>KEEP</a:r>"))), set_bullet(1, "a", "x"))
        deck = Deck(title(para("a", "<a:r>KEEP</a:r>")), kind=PptxElement)
        self.refused("target_not_plain", deck, set_title(1, "x"))
        self.edited(Deck(title("<a:p>\n <a:r> <a:t>a</a:t>\t</a:r>\r\n</a:p>")), set_title(1, "x"))

    def test_properties_in_the_wrong_place_refused(self):
        self.not_plain("<a:p><a:r/><a:pPr/></a:p>", "<a:p><a:endParaRPr/><a:r/></a:p>")

    def test_title_and_cell_of_one_paragraph_only(self):
        self.refused("target_not_plain", Deck(title(para("a"), para("b"))), set_title(1, "x"))
        self.refused("target_not_plain", Deck(table([cell(para("a"), para("b"))])), set_cell(1, 1, 1, 1, "x"))
        self.refused("target_not_plain", Deck(table(["<a:tc/>"])), set_cell(1, 1, 1, 1, "x"))
        bare = title().replace("p:txBody", "p:other")
        self.refused("target_not_plain", Deck(bare), set_title(1, "x"))

    def test_target_that_is_not_directly_on_the_slide_refused(self):
        self.refused("target_not_plain", Deck(group(title())), set_title(1, "x"))
        self.refused("target_not_plain", Deck(group(body(para("one")))), set_bullet(1, "one", "x"))
        self.refused("target_not_plain", Deck(group(table([cell(para("a"))]))), set_cell(1, 1, 1, 1, "x"))

    def test_bullet_outside_a_content_placeholder_refused(self):
        others = [holder(mark, para("one")) for mark in ("", '<p:ph type="subTitle"/>', '<p:ph type="ftr"/>')]
        for inner in (title(para("one")), table([cell(para("one"))]), *others):
            self.refused("target_not_plain", Deck(inner), set_bullet(1, "one", "x"))
        self.edited(Deck(holder('<p:ph type="body"/>', para("one"))), set_bullet(1, "one", "x"))

    def test_merged_cell_refused(self):
        for props in ("gridSpan='2'", "rowSpan='2'", "hMerge='1'", "vMerge='true'"):
            self.refused("merged_cell", Deck(table([cell(para("a"), props=props)])), set_cell(1, 1, 1, 1, "x"))
        plain = "gridSpan='1' rowSpan='1' hMerge='0' vMerge='false'"
        self.edited(Deck(table([cell(para("a"), props=plain)])), set_cell(1, 1, 1, 1, "x"))

    def test_cell_covered_by_another_one_refused_without_a_mark_of_its_own(self):
        kinds = {  # the format of the cell in row 2, column 2 of 4 x 4 -> the places it covers
            "gridSpan='2'": [(2, 3)],
            "rowSpan='2'": [(3, 2)],
            "rowSpan='0' gridSpan='2'": [(2, 3)],
            "gridSpan='2' rowSpan='2'": [(2, 3), (3, 2), (3, 3)],
            "gridSpan='x'": [(2, 3), (2, 4)],
            "rowSpan=''": [(3, 2), (4, 2)],
            f"gridSpan='{'9' * 5000}'": [(2, 3), (2, 4)],
        }
        places = [(row, column) for row in range(1, 5) for column in range(1, 5)]
        for props, covered in kinds.items():
            cells = [cell(para("a"), props=props if place == (2, 2) else "") for place in places]
            grid = [cells[n : n + 4] for n in (0, 4, 8, 12)]
            for place in places:
                with self.subTest(props[:30], place=place):
                    if place in [(2, 2), *covered]:
                        self.refused("merged_cell", Deck(table(*grid)), set_cell(1, 1, *place, "x"))
                    else:
                        self.edited(Deck(table(*grid)), set_cell(1, 1, *place, "x"))
        rows = [[cell(para("a"), props="rowSpan='2'")], [cell(para("b")), cell(para("c"))]]  # the first row is shorter
        self.refused("merged_cell", Deck(table(*rows)), set_cell(1, 1, 2, 1, "x"))
        self.edited(Deck(table(*rows)), set_cell(1, 1, 2, 2, "x"))


class TextTests(Case):
    def test_title_bullet_and_cell_get_the_text(self):
        for kind in (ET.Element, PptxElement):
            deck = Deck(FULL, kind=kind)
            self.edited(deck, set_title(1, "a\nb\tc"), set_bullet(1, "one", "0\r1\r\n2"), set_bullet(1, "0\r\n1\r2", "3"))
            self.edited(deck, set_cell(1, 1, 1, 2, "new"), set_cell(1, 1, 1, 1, ""))
            self.assertEqual(texts(deck), ["a\nb\tc", "3", "two", "", "new"])
            self.edited(deck, set_cell(1, 1, 1, 1, "again"))
            self.assertEqual(texts(deck)[3], "again")
            self.assertTrue(all(type(node) is kind for node in deck.tree(1).iter()))

    def test_format_of_the_first_run_and_the_level_stay(self):
        bold, end = '<a:rPr b="1"><a:latin typeface="F"/></a:rPr>', '<a:endParaRPr lang="tr"/>'
        level = '<a:pPr lvl="2"><a:buNone/></a:pPr>'
        old = para(run("a", bold), run("b", "<a:rPr i='1'/>"), props=level, end=end)
        deck = self.edited(Deck(body(old)), set_bullet(1, "ab", "x\ny"))
        made = para(run("x", bold), f"<a:br>{bold}</a:br>", run("y", bold), props=level, end=end)
        self.assertEqual(shape(deck.tree(1)), shape(Deck(body(made)).tree(1)))

    def test_format_of_the_paragraph_end_when_there_is_no_run(self):
        end = '<a:endParaRPr lang="tr"><a:latin typeface="F"/></a:endParaRPr>'
        deck = self.edited(Deck(title(para(end=end))), set_title(1, "x"))
        made = para(run("x", end.replace("endParaRPr", "rPr")), end=end)
        self.assertEqual(shape(deck.tree(1)), shape(Deck(title(made)).tree(1)))

    def test_run_without_format_gets_none(self):
        deck = self.edited(Deck(title(para("a", end='<a:endParaRPr b="1"/>'))), set_title(1, "x"))
        self.assertEqual(shape(deck.tree(1)), shape(Deck(title(para("x", end='<a:endParaRPr b="1"/>'))).tree(1)))

    def test_centred_title(self):
        deck = self.edited(Deck(holder('<p:ph type="ctrTitle"/>', para("a"))), set_title(1, "x"))
        self.assertEqual(texts(deck), ["x"])

    def test_empty_text_element_after_loading_again(self):
        deck = Deck(title(para("<a:r><a:t/></a:r>")) + body("<a:p/>", para("a")) + table([cell(para("<a:r><a:t/></a:r>"))]))
        self.edited(deck, set_title(1, "x"), set_bullet(1, "a", "y"), set_cell(1, 1, 1, 1, "z"))
        self.assertEqual(texts(deck), ["x", "", "y", "z"])

    def test_tables_are_counted_in_the_order_of_the_slide(self):
        deck = Deck(table([cell(para("a"))]) + group(table([cell(para("b"))])) + table([cell(para("c"))], [cell(para("d"))]))
        self.edited(deck, set_cell(1, 3, 2, 1, "x"))
        self.assertEqual(texts(deck), ["a", "b", "c", "x"])

    def test_neg_a_kept_format_is_not_written_for_a_second_line(self):
        for look in ("<a:rPr bmk='b'/>", "<a:rPr><a:extLst><a:ext uri='u'/></a:extLst></a:rPr>"):
            for odd in (para(run("a", look)), para(end=look.replace("a:rPr", "a:endParaRPr"))):
                with self.subTest(odd):
                    deck = Deck(title(odd) + table([cell(odd)]))
                    self.refused("target_not_plain", deck, set_title(1, "x\ny"))
                    self.refused("target_not_plain", deck, set_cell(1, 1, 1, 1, "x\ny"))
                    self.assertEqual(texts(self.edited(deck, set_title(1, "x")))[0], "x")

    def test_neg_a_bookmark_or_an_extension_list_is_not_lost_with_a_later_run(self):
        for look in ("<a:rPr bmk='b'/>", "<a:rPr bmk=''/>", "<a:rPr><a:extLst/></a:rPr>",
                     "<a:rPr><a:ln><a:extLst><a:ext uri='u'/></a:extLst></a:ln></a:rPr>"):
            for odd in (para(run("a"), run("b", look)), para(run("a", look), run("b", look)),
                        para(run("a"), f"<a:br>{look}</a:br>", run("b")), para(f"<a:br>{look}</a:br>", run("a"))):
                with self.subTest(odd):
                    deck = Deck(title(odd) + table([cell(odd)]))
                    self.refused("target_not_plain", deck, set_title(1, "x"))
                    self.refused("target_not_plain", deck, set_cell(1, 1, 1, 1, "x"))

    def test_what_the_paragraph_end_has_is_not_copied(self):
        lists = "<a:ln><a:extLst><a:ext uri='u'/></a:extLst></a:ln><a:extLst><a:ext uri='v'/></a:extLst>"
        end = f"<a:endParaRPr b='1' bmk='b'>{lists}</a:endParaRPr>"
        deck = self.edited(Deck(title(para(end=end))), set_title(1, "x"))
        style = next(deck.tree(1).iter(A + "r")).find(A + "rPr")
        self.assertEqual((dict(style.attrib), [node.tag for node in style.iter()]), ({"b": "1"}, [A + "rPr", A + "ln"]))
        kept = next(deck.tree(1).iter(A + "endParaRPr"))
        self.assertEqual(ET.tostring(kept), ET.tostring(next(Deck(title(para(end=end))).tree(1).iter(A + "endParaRPr"))))

    def test_a_kept_format_stays_as_it_was(self):
        mark = "<a:pPr><a:buBlip><a:blip r:embed='rId2'/></a:buBlip><a:extLst><a:ext uri='p'/></a:extLst></a:pPr>"
        look = "<a:rPr bmk='b'><a:extLst><a:ext uri='u'/></a:extLst></a:rPr>"
        for words, new in ((run("a", look), "x"), (run("a"), "x\ny")):
            deck = self.edited(Deck(title() + body(para(words, props=mark))), set_bullet(1, "a", new))
            found = ET.tostring(deck.tree(1), encoding="unicode")
            wanted = ET.tostring(Deck(title() + body(para(words, props=mark))).tree(1), encoding="unicode")
            for tag in ("buBlip", "extLst"):
                self.assertEqual(found.count(f":{tag}>"), wanted.count(f":{tag}>"))
            self.assertEqual(found.count('bmk="b"'), wanted.count('bmk="b"'))


class LayoutRuleTests(Case):
    """The layout of a new slide when none is of type "obj"; tests.test_pptx_verify holds the comparer to the same."""

    TWO = (holder('<p:ph type="title"/>'), holder('<p:ph type="body" idx="1"/>'))

    def deck(self, *layouts, kinds=()):
        """A deck whose layouts hold these shapes; "tx" is the type of a layout that is not named in kinds."""
        deck = Deck(title(para("a")), layouts=())
        for number, shapes in enumerate(layouts):
            element = parse(slide_xml("".join(shapes), root="sldLayout"))
            element.set("type", kinds[number] if number < len(kinds) else "tx")
            deck.slide_layouts.append(SimpleNamespace(element=element))
        return deck

    def taken(self, deck):
        self.edited(deck, add(0, "x", "b"))
        return deck.slide_layouts.index(deck.used[0])

    def missing(self, deck):
        before = state(deck)
        self.assertEqual(apply_steps(deck, [add(0, "x")]), Refused("layout_missing"))
        self.assertEqual(state(deck), before)

    def test_other_layout_is_found(self):
        """A deck as Google writes it: no layout is of type "obj", the usual one is called "tx"."""
        head, text = self.TWO
        first = (holder('<p:ph type="ctrTitle"/>'), holder('<p:ph type="subTitle" idx="1"/>'))
        two = (*self.TWO, holder('<p:ph type="body" idx="2"/>'))
        number = holder('<p:ph type="sldNum" idx="12"/>')
        deck = self.deck((*first, number), (head, number), two, (head, text, number), (text, number),
                         kinds=("title", "titleOnly", "twoColTx", "tx", "blank"))
        self.assertEqual(self.taken(deck), 3)
        self.missing(self.deck((head, number), two, (text, number), kinds=("titleOnly", "twoColTx", "blank")))

    def test_neg_a_layout_with_two_bodies_is_not_taken(self):
        second = holder('<p:ph type="body" idx="2"/>')
        self.missing(self.deck((*self.TWO, second)))
        self.assertEqual(self.taken(self.deck((*self.TWO, second), self.TWO)), 1)

    def test_neg_a_layout_that_does_not_fit_is_not_taken(self):
        head, text = self.TWO
        for shapes in ((), (head,), (text,), (head, *self.TWO), (*self.TWO, holder('<p:ph type="ctrTitle" idx="3"/>')),
                       (*self.TWO, holder('<p:ph idx="3"/>')), (*self.TWO, holder('<p:ph type="new" idx="3"/>')),
                       (head, text.replace("p:sp>", "p:pic>").replace("nvSpPr", "nvPicPr")),
                       (head, text.replace('"1"', '"-1"')), (head, text.replace('"1"', '"01"')),
                       (head, text.replace('"1"', '"12345678901"')), (head, text.replace('"1"', '""'))):
            with self.subTest("".join(shapes)[-120:]):
                self.missing(self.deck(shapes))
                self.assertEqual(self.taken(self.deck(shapes, self.TWO)), 1)

    def test_neg_a_layout_that_can_be_read_in_two_ways_does_not_fit(self):
        good, mark = slide_xml("".join(self.TWO), root="sldLayout"), '<p:nvPr><p:ph type="title"/></p:nvPr>'
        for odd in (good.replace("<p:cSld>", "<p:cSld><p:spTree/>"), good.replace("</p:cSld>", "<p:spTree/></p:cSld>"),
                    good.replace("<p:cSld>", "<p:cSld/><p:cSld>"), good.replace("</p:cSld>", "</p:cSld><p:cSld/>"),
                    good.replace("sldLayout", "sldMaster"), good.replace("p:sldLayout", "a:sldLayout"),
                    good.replace(mark, "<p:nvPr/>" + mark), good.replace(mark, mark + "<p:nvPr/>"),
                    good.replace("<p:spPr/>", "<p:spPr><p:nvPr/></p:spPr>"),
                    good.replace(mark, mark.replace("</p:nvPr>", '<p:ph type="ftr"/></p:nvPr>')),
                    good.replace("p:cSld", "p:x"), good.replace("p:spTree", "p:x")):
            with self.subTest(odd[-700:]):
                self.assertNotEqual(odd, good)
                deck = self.deck((), self.TWO)
                deck.slide_layouts[0].element = parse(odd)
                self.assertEqual(self.taken(deck), 1)
                for kind in ("tx", "obj"):
                    deck = self.deck((), self.TWO)
                    deck.slide_layouts[0].element = parse(odd)
                    deck.slide_layouts[0].element.set("type", kind)
                    if kind == "obj" and "<p:sldLayout" in odd:
                        self.missing(deck)
                    else:  # any other root is no layout, whatever type it gives
                        self.assertEqual(self.taken(deck), 1)

    def test_a_layout_that_is_named_again_is_read_once(self):
        deck = self.deck((), self.TWO)
        deck.slide_layouts[:] = deck.slide_layouts[:1] * 50 + deck.slide_layouts[1:] * 50
        with mock.patch.object(pptx_edit, "_fits", wraps=pptx_edit._fits) as fits:
            self.edited(deck, add(0, "x", "b"), add(0, "y", "b"))
        self.assertEqual(fits.call_count, 2)
        with mock.patch.object(pptx_edit, "MAX_LAYOUTS", 100):
            again = self.deck(self.TWO)
            again.slide_layouts *= 100  # each counts, though it is not read again
            self.missing(again)

    def test_neg_a_layout_with_too_many_placeholders_is_not_taken(self):
        self.assertEqual(pptx_edit.MAX_COPIED, pptx_verify.MAX_PLACES)
        more = [holder(f'<p:ph type="pic" idx="{number}"/>') for number in range(2, pptx_edit.MAX_COPIED + 1)]
        self.assertEqual(self.taken(self.deck((*self.TWO, *more[:-1]))), 0)
        self.missing(self.deck((*self.TWO, *more)))

    def test_neg_no_layout_is_taken_when_not_all_were_looked_at(self):
        with mock.patch.object(pptx_edit, "MAX_LAYOUTS", 2):
            self.missing(self.deck(self.TWO, self.TWO))
            self.missing(self.deck(self.TWO, (), self.TWO))
            self.assertEqual(self.taken(self.deck(self.TWO)), 0)
            self.assertEqual(self.taken(self.deck(self.TWO, self.TWO, kinds=("tx", "obj"))), 1)

    def test_the_first_that_fits_is_taken_unless_one_is_of_the_usual_type(self):
        self.assertEqual(self.taken(self.deck((), self.TWO, self.TWO)), 1)
        self.assertEqual(self.taken(self.deck(self.TWO, (), self.TWO, kinds=("tx", "obj", "obj"))), 1)

    def test_what_may_stand_beside_the_two(self):
        rest = [holder(f'<p:ph type="{kind}" idx="{number}"/>') for number, kind in enumerate(
            ("dt", "ftr", "sldNum", "subTitle", "hdr", "chart", "tbl", "clipArt", "dgm", "media", "pic"), 10)]
        off = [holder(f'<p:ph type="{kind}" idx="x"/>') for kind in ("dt", "ftr", "sldNum")] * 40
        opening = (holder('<p:ph type="ctrTitle"/>'), holder('<p:ph idx="1"/>'))
        for shapes in ((*self.TWO, *rest), (*self.TWO, *off), (*self.TWO, holder("")), opening):
            self.assertEqual(self.taken(self.deck(shapes)), 0)


class OrderTests(Case):
    def deck(self, count=3, **more):
        return Deck(*(title(para(name)) for name in "abcdefgh"[:count]), **more)

    def test_add_slide(self):
        for after, order in ((0, "xabc"), (2, "abxc"), (3, "abcx")):
            deck = self.edited(self.deck(), add(after, "x", "1", "2\n3", "4"))
            self.assertEqual(heads(deck), list(order))
            self.assertEqual(texts(deck, after + 1), ["x", "1", "2\n3", "4"])
            self.assertEqual(names(deck), ["slide1.xml", "slide2.xml", "slide3.xml", "slide4.xml"])
        self.assertEqual(texts(self.edited(self.deck(), add(0, "x"))), ["x", ""])

    def test_add_uses_the_first_content_layout(self):
        deck = self.deck(layouts=("title", "obj", "obj"))
        self.edited(deck, add(0, "x"))
        self.assertEqual([deck.slide_layouts.index(layout) for layout in deck.used], [1])

    def test_add_looks_at_the_layouts_of_every_master(self):
        for first, place in ((("title", "blank"), (1, 1)), (("title", "obj"), (0, 1))):
            deck = self.deck(layouts=first)
            deck.add_master("blank", "obj")
            self.edited(deck, add(0, "x"))
            self.assertIs(deck.used[0], deck.slide_masters[place[0]].slide_layouts[place[1]])

    def test_add_looks_for_a_layout_once_and_no_further_than_needed(self):
        deck, seen = self.deck(layouts=("title", "blank")), []

        class Layouts(list):
            def __iter__(self):
                for layout in list.__iter__(self):
                    seen.append(layout.element.get("type"))
                    yield layout

        deck.add_master("title", "obj", "obj")
        deck.add_master("obj")
        for master in deck.slide_masters:
            master.slide_layouts = Layouts(master.slide_layouts)
        self.edited(deck, add(0, "x"), add(0, "y"))
        self.assertEqual(seen, ["title", "blank", "title", "obj"])
        with mock.patch.object(pptx_edit, "MAX_LAYOUTS", 4):
            self.edited(deck, add(0, "x"))
        seen.clear()
        with mock.patch.object(pptx_edit, "MAX_LAYOUTS", 3):
            self.refused_plain("layout_missing", deck, add(0, "x"))
        self.assertEqual(seen, ["title", "blank", "title"])

    def test_first_slide_of_a_deck_without_a_slide_list(self):
        deck = self.edited(Deck(ids=""), add(0, "x", "1"), add(1, "y"), set_title(1, "z"))
        self.assertEqual((heads(deck), names(deck)), (["z", "y"], ["slide1.xml", "slide2.xml"]))
        deck = Deck(ids="")
        for step, reason in ((set_title(2, "x"), "slide_missing"), (delete(1), "slide_needed")):
            self.refused_unlisted(reason, deck, add(0, "x"), step)
        self.refused_plain("slide_missing", deck, add(1, "x"))
        self.edited(Deck(), add(0, "x"))

    def test_library_error_leaves_a_deck_without_a_slide_list(self):
        deck = Deck(ids="")
        make = deck.add_slide

        def broken(layout):
            make(layout)
            raise RuntimeError("secret")

        deck.add_slide = broken
        self.refused_unlisted("edit_failed", deck, add(0, "x"))

    def refused_unlisted(self, reason, deck, *steps):
        """The deck is as before, but for the list that the library made: it stays, empty."""
        before = state(deck)[:3]
        self.assertEqual(apply_steps(deck, list(steps)), Refused(reason))
        self.assertEqual(state(deck)[:3], before)
        held = [(node.tag, len(node)) for node in deck.element]
        self.assertEqual(held, [(P + "sldMasterIdLst", 0), (P + "sldIdLst", 0)])

    def test_deck_without_a_slide_list_can_be_edited_after_a_refusal(self):
        class Holding(Deck):
            held = None

            @property
            def ids(self):  # as the library: its slides object keeps the list it saw first
                self.held = self.element.find(P + "sldIdLst") if self.held is None else self.held
                return [] if self.held is None else self.held

        deck = Holding(ids="")
        self.refused_unlisted("slide_missing", deck, add(0, "x"), delete(2))
        self.edited(deck, add(0, "y", "1"), add(1, "z"))
        self.assertIs(deck.element.find(P + "sldIdLst"), deck.held)
        self.assertEqual((heads(deck), names(deck)), (["y", "z"], ["slide1.xml", "slide2.xml"]))

    def test_refused_add_leaves_no_link_when_its_id_was_named_before(self):
        for count in (1, 2, 3):
            deck = self.deck(1)
            for _ in range(count):
                deck.element.append(deck.element.makeelement(P + "x", {RID: "rId2"}))
            self.refused_plain("slide_missing", deck, add(0, "x"), delete(9))
            self.assertEqual(set(deck.part.rels), {"rId1"})

    def test_add_without_a_fitting_layout_refused(self):
        self.refused_plain("layout_missing", self.deck(layouts=("title", "blank")), add(0, "x"))
        one, two = Deck.NEW.split("</p:sp>")[0] + "</p:sp>", holder('<p:ph idx="1"/>', "<a:p/>")
        for new in (one, two, one + two + two):
            with mock.patch.object(Deck, "NEW", new):
                self.refused_plain("layout_missing", self.deck(), add(0, "x", "b"))

    def refused_plain(self, reason, deck, *steps):
        before = state(deck)
        self.assertEqual(apply_steps(deck, list(steps)), Refused(reason))
        self.assertEqual(state(deck), before)

    def test_delete_slide(self):
        deck = self.edited(self.deck(), delete(1), delete(2))
        self.assertEqual((heads(deck), names(deck)), (["b"], ["slide1.xml"]))
        self.assertEqual(len(deck.part.rels), 1)

    def test_last_slide_is_not_deleted(self):
        self.refused("slide_needed", self.deck(1), delete(1))
        self.refused("slide_needed", self.deck(2), delete(1), delete(1))

    def test_move_slide(self):
        for start, to, order in ((1, 3, "bca"), (3, 1, "cab"), (2, 2, "abc"), (1, 2, "bac")):
            deck = self.edited(self.deck(), move(start, to))
            self.assertEqual((heads(deck), names(deck)), (list(order), ["slide1.xml", "slide2.xml", "slide3.xml"]))

    def test_added_slide_deleted_again_leaves_the_deck_as_it_was(self):
        deck = self.deck()
        before = state(deck)
        self.edited(deck, add(1, "x"), delete(2))
        self.assertEqual(state(deck), before)

    def test_later_steps_see_earlier_ones(self):
        deck = self.edited(self.deck(), delete(1), add(0, "x", "b"), set_title(2, "y"), set_bullet(1, "b", "z"), move(1, 3))
        self.assertEqual((heads(deck), texts(deck, 3)), (["y", "c", "x"], ["x", "z"]))

    def test_added_slide_after_a_deletion_gets_a_free_name(self):
        deck = self.edited(self.deck(), delete(1))
        self.edited(deck, add(2, "x"), delete(1), add(0, "y"))
        self.assertEqual((heads(deck), names(deck)), (["y", "c", "x"], ["slide1.xml", "slide2.xml", "slide3.xml"]))

    def test_sections_and_custom_shows_refuse_a_new_order(self):
        for lists in ("<p:custShowLst><p:custShow/></p:custShowLst>", "<p:extLst><x:section xmlns:x='u'/></p:extLst>"):
            for step in (add(0, "x"), delete(1), move(1, 2)):
                self.refused_plain("slides_grouped", self.deck(lists=lists), step)
            self.edited(self.deck(lists=lists + "<!--c-->"), set_title(1, "x"), move(1, 1))
        self.edited(self.deck(lists="<!--c-->"), move(1, 2))

    def test_slide_outside_the_list_refused(self):
        others = ("slides/slide9.xml", "Slides/slide1.xml", "SLIDES/SLIDE1.XML", "slides/a/x.xml", "slides/picture.png")
        for name in (*(f"/ppt/{other}" for other in others), "/PPT/slides/slide1.xml"):
            deck = self.deck()
            deck.part.link("slide", Part(name))
            for step in (add(0, "x"), delete(1), move(1, 2)):
                with self.subTest(name, step=step):
                    self.refused_plain("slide_not_listed", deck, step)
            self.edited(deck, set_title(1, "x"))
        deck = self.deck()
        deck.part.link("other", Part("/ppt/other/slide1.xml"))
        self.edited(deck, move(1, 2))

    def test_comments_in_the_slide_list_are_kept(self):
        for place in (0, 1, 3):
            for note in (ET.Comment("x"), ET.ProcessingInstruction("x")):
                deck = self.deck()
                deck.ids.insert(place, note)
                self.refused_plain("slide_missing", deck, add(0, "x"), delete(9))
                self.edited(deck, set_title(1, "a"), add(3, "d"), move(1, 2), delete(1))
                self.assertEqual((heads(deck), names(deck)), (["a", "c", "d"], [f"slide{n}.xml" for n in (1, 2, 3)]))
                self.assertEqual(sum(node is note for node in deck.ids), 1)

    def test_slide_part_that_stands_elsewhere_refuses_a_new_order(self):
        usual = "/ppt/slides/slide1.xml"
        others = ["/ppt/other/slide1.xml", "/ppt/slides/a/slide1.xml", "/ppt/slides/first.xml", "/ppt/slides/slide.xml"]
        others += ["/a" + usual, usual + "x", usual + "\n", usual.replace(".", "x"), usual.replace("1", "\u0661")]
        for name in others:
            deck = self.deck()
            deck.parts()[0].partname = name
            for step in (add(0, "x"), delete(1), delete(2), move(1, 2)):
                with self.subTest(name, step=step):
                    self.refused_plain("slide_misplaced", deck, step)
            self.edited(deck, set_title(1, "x"), move(2, 2))
            self.assertEqual(deck.parts()[0].partname, name)

    def test_slide_that_another_part_links_to_is_not_deleted(self):
        deck = self.deck()
        deck.parts()[2].link("slide", deck.parts()[0])
        deck.parts()[2].link("hyperlink", None, external=True)
        self.refused("slide_in_use", deck, delete(1))
        self.edited(deck, move(1, 2), delete(3), delete(2))

    def test_slide_with_a_second_link_of_the_presentation_is_not_deleted(self):
        for kind in ("slide", "other"):
            deck = self.deck()
            deck.part.link(kind, deck.parts()[0])
            deck.part.link("hyperlink", None, external=True)
            self.refused("slide_in_use", deck, delete(1))
            self.edited(deck, delete(2), move(1, 2), set_title(1, "x"))
            self.assertEqual(len({part.partname for part in deck.part.package.iter_parts()}), 3)

    def test_slide_with_a_link_of_the_package_is_not_deleted(self):
        deck = self.deck()
        deck.part.outside = [SimpleNamespace(reltype="x", target_part=deck.parts()[0], is_external=False)]
        self.refused("slide_in_use", deck, delete(1))
        self.edited(deck, delete(2))

    def test_slide_whose_link_is_used_elsewhere_in_the_presentation_is_not_deleted(self):
        for name in ("id", "embed"):
            deck = self.deck()
            deck.element.append(deck.element.makeelement(P + "x", {f"{{{REL}}}{name}": deck.ids[0].get(RID)}))
            self.refused("slide_in_use", deck, delete(1))
            self.edited(deck, delete(2), move(1, 2))

    def test_slide_that_kept_parts_reach_by_its_notes_is_not_deleted(self):
        for back in (True, False):
            for whole in (True, False):
                deck = self.deck()
                one, notes = deck.parts()[0], Part("/ppt/notesSlides/notesSlide1.xml")
                one.link("notesSlide", notes)
                (deck.part if whole else deck.parts()[1]).link("notesSlide", notes)
                if back:
                    notes.link("slide", one)
                    self.refused("slide_in_use", deck, delete(1))
                else:
                    self.edited(deck, delete(1))

    def test_text_step_alone_keeps_other_part_names(self):
        deck = self.deck()
        for part, number in zip(deck.parts(), (7, 3, 12)):
            part.partname = f"/ppt/slides/slide{number}.xml"
        self.edited(deck, set_title(1, "x"), move(2, 2))
        self.assertEqual((heads(deck), names(deck)), (["x", "b", "c"], ["slide7.xml", "slide3.xml", "slide12.xml"]))

    def test_new_order_compares_each_slide_a_few_times_only(self):
        deck, calls = Deck(*[title()] * 100), []

        def same(one, other):
            calls.append(1)
            return one is other

        with mock.patch.object(pptx_edit._Slide, "__eq__", same):
            self.edited(deck, move(1, 100), delete(1))
        self.assertLess(len(calls), 1000)

    def test_slide_with_notes_and_a_link_to_itself_is_deleted(self):
        deck = self.deck()
        one, notes = deck.parts()[0], Part("/ppt/notesSlides/notesSlide1.xml")
        one.link("notesSlide", notes)
        notes.link("slide", one)
        one.link("slide", one)
        self.edited(deck, delete(1))
        other = self.deck()
        chart = Part("/ppt/charts/chart1.xml")
        other.parts()[0].link("chart", chart)
        chart.link("slide", other.parts()[0])
        self.refused("slide_in_use", other, delete(1))


class RollbackTests(Case):
    STEPS = [set_title(1, "x"), add(0, "n", "b"), delete(3), move(1, 2)]

    def test_error_inside_a_step(self):
        for name in ("set_title", "add_slide", "check"):
            deck = Deck(FULL, FULL, FULL)
            before = state(deck)
            with mock.patch.object(pptx_edit._Editor, name, side_effect=RuntimeError("secret")):
                self.assertEqual(apply_steps(deck, self.STEPS), Refused("edit_failed"))
            self.assertEqual(state(deck), before)

    def test_error_in_the_library_while_the_slides_are_put_in_place(self):
        for name in ("rename_slide_parts", "drop_rel"):
            for late in (False, True):
                deck = Deck(FULL, FULL, FULL)
                before = state(deck)
                work, calls = getattr(deck.part, name), []

                def broken(value, work=work, calls=calls, late=late):
                    calls.append(value)
                    if len(calls) > 1:
                        return work(value)
                    if late:
                        work(value)
                    raise RuntimeError("secret")

                setattr(deck.part, name, broken)
                self.assertEqual(apply_steps(deck, [*self.STEPS, move(1, 3)]), Refused("edit_failed"))
                self.assertEqual(state(deck), before)

    def test_link_that_comes_back_under_another_id(self):
        deck = Deck(*(title(para(name)) for name in "abcd"))
        self.edited(deck, delete(1))
        drop = deck.part.drop_rel

        def broken(rid):
            deck.part.drop_rel = drop
            drop(rid)
            raise RuntimeError("secret")

        deck.part.drop_rel = broken
        self.assertEqual(apply_steps(deck, [delete(2)]), Refused("edit_failed"))
        self.assertEqual((heads(deck), len(deck.part.rels)), (["b", "c", "d"], 3))
        self.assertEqual({entry.get(RID) for entry in deck.ids}, set(deck.part.rels))

    def test_undo_keeps_the_link_of_an_entry_that_has_a_twin(self):
        deck = Deck(FULL, FULL)
        entry = deck.ids[0]
        entry.set(RID, deck.part.link("slide", deck.parts()[0]))
        before = [entry.get(RID) for entry in deck.ids]
        self.assertEqual(apply_steps(deck, [set_title(1, "x"), add(0, "n"), delete(9)]), Refused("slide_missing"))
        self.assertEqual([entry.get(RID) for entry in deck.ids], before)

    def test_undo_does_not_keep_an_id_that_now_leads_to_another_slide(self):
        deck = Deck(*(title(para(name)) for name in "abc"))
        first, second = list(deck.ids)[:2]
        deck.ids[:] = [second, first, deck.ids[2]]  # the ids run against the order, so undo hands out rId1 first
        before = state(deck)
        drop, calls = deck.part.drop_rel, []

        def broken(rid):
            drop(rid)
            calls.append(rid)
            if len(calls) == 2:
                raise RuntimeError("secret")

        deck.part.drop_rel = broken
        self.assertEqual(apply_steps(deck, [delete(1), delete(1)]), Refused("edit_failed"))
        self.assertEqual((heads(deck), state(deck)), (["b", "a", "c"], before))

    def test_undo_that_fails_does_not_raise(self):
        with mock.patch.object(pptx_edit._Editor, "undo", side_effect=RuntimeError("secret")):
            self.assertEqual(apply_steps(Deck(FULL), [set_title(2, "x")]), Refused("slide_missing"))

    def test_deck_still_works_after_a_refusal(self):
        deck = Deck(FULL, FULL)
        self.assertEqual(apply_steps(deck, [*self.STEPS, delete(9)]), Refused("slide_missing"))
        self.edited(deck, *self.STEPS)
        self.assertEqual(heads(deck), ["x", "n"])


class ProducerTests(Case):
    """A deck as jarvis/studio_pptx.py makes it at its caps, by python-pptx where installed, else the stand-in."""

    BULLETS = [f"{n:02d} ".ljust(500, "ş") for n in range(12)]
    CELLS = 50, 12

    def load(self):
        rows, columns = self.CELLS
        try:
            pptx = importlib.import_module("pptx")
        except ImportError:
            level = '<a:pPr lvl="1"/>'
            grid = table(*([cell(para("c" * 500))] * columns for _ in range(rows)))
            start = holder('<p:ph type="ctrTitle"/>', para("t")) + holder('<p:ph type="subTitle" idx="1"/>', para("s"))
            points = title() + body(*(para(text, props=level) for text in self.BULLETS))
            return Deck(start, *[points] * 98, title() + grid, kind=PptxElement), None
        deck = pptx.Presentation()
        deck.slides.add_slide(deck.slide_layouts[0]).shapes.title.text = "t"
        for _ in range(98):
            slide = deck.slides.add_slide(deck.slide_layouts[1])
            slide.shapes.title.text = "Title"
            slide.placeholders[1].text_frame.text = "\n".join(self.BULLETS)
            for paragraph in slide.placeholders[1].text_frame.paragraphs:
                paragraph.level = 1
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.shapes.title.text = "Title"
        grid = slide.shapes.add_table(rows, columns, 0, 0, 9000, 9000).table
        for place in range(rows * columns):
            grid.cell(place // columns, place % columns).text = "c" * 500
        return self.reload(pptx, deck), pptx

    @staticmethod
    def reload(pptx, deck):
        file = io.BytesIO()
        deck.save(file)
        return pptx.Presentation(file)

    def test_deck_of_the_studio_at_its_caps(self):
        deck, pptx = self.load()
        steps = [set_title(1, "first"), set_bullet(2, self.BULLETS[11], "last"), set_cell(100, 1, 50, 12, "")]
        steps += [add(1, "new", "p", "q"), move(101, 1), delete(5)]
        self.assertEqual(apply_steps(deck, [*steps, delete(101)]), Refused("slide_missing"))
        self.assertEqual(apply_steps(deck, steps), Edited(6))
        if pptx:
            deck = self.reload(pptx, deck)
        ids = deck.part._element.sldIdLst if pptx else deck.ids
        self.assertEqual(len(ids), 100)
        found = []
        for entry in list(ids)[:4]:
            tree = deck.part.related_part(entry.get(RID)).slide.element.find(f"{P}cSld/{P}spTree")
            found.append(["".join(t.text or "" for t in p.iter(A + "t")) for p in tree.iter(A + "p")])
        self.assertEqual((found[0][0], found[0][-1], len(found[0])), ("Title", "", 601))
        self.assertEqual(found[1][0], "first")
        self.assertEqual(found[2], ["new", "p", "q"])
        self.assertEqual(found[3], ["Title", *self.BULLETS[:11], "last"])


class StaticTests(unittest.TestCase):
    def test_module_imports_only_what_it_needs(self):
        text = (ROOT / "jarvis" / "pptx_edit.py").read_text(encoding="utf-8")
        nodes = list(ast.walk(ast.parse(text)))
        found = {alias.name for node in nodes if isinstance(node, ast.Import) for alias in node.names}
        found |= {node.module for node in nodes if isinstance(node, ast.ImportFrom)}
        self.assertEqual(found, {"copy", "re", "dataclasses"})
        called = {node.func.id for node in nodes if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
        self.assertFalse(called & {"open", "exec", "eval", "__import__", "print"})

    def test_results_carry_only_closed_reasons(self):
        self.assertEqual((Refused("x").reason, Edited(1).steps), ("x", 1))
        self.assertEqual(apply_steps(None, [{"op": "secret"}]), Refused("unknown_step"))


if __name__ == "__main__":
    unittest.main()
