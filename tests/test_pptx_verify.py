"""PPTXVERIFY1: a .pptx after an edit is the original with exactly these steps, or it is not.

Every deck is built by hand in memory; no file, clock or PowerPoint library is used.
"""
from __future__ import annotations

import io
import re
import tracemalloc
import unittest
import zipfile
from unittest import mock

from jarvis import pptx_edit, pptx_verify
from jarvis.pptx_verify import MATCH, MISMATCH, Refused, compare_decks

PKG = "http://schemas.openxmlformats.org/package/2006/"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CT = "application/vnd.openxmlformats-officedocument.presentationml."
NS = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="' + REL + '" '
      'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"')
MC = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'


def run(text: str, look: str = "") -> str:
    return f"<a:r>{look}<a:t>{text}</a:t></a:r>"


def para(*runs: str) -> str:
    return "<a:p>" + "".join(one if one.startswith("<") else run(one) for one in runs) + "</a:p>"


def shape(ph: str, *paras: str, name: str = "S", more: str = "", number: int = 2, lock: str = "<p:cNvSpPr/>") -> str:
    ph = f"<p:ph {ph}/>" if ph else ""
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="{number}" name="{name}"{more}/>{lock}<p:nvPr>{ph}</p:nvPr></p:nvSpPr><p:spPr/>'
            f'<p:txBody><a:bodyPr/><a:lstStyle/>{"".join(paras)}</p:txBody></p:sp>')


def table(*rows: list[str]) -> str:
    cells = "".join("<a:tr>" + "".join(row) + "</a:tr>" for row in rows)
    return f"<p:graphicFrame><a:graphic><a:graphicData><a:tbl>{cells}</a:tbl></a:graphicData></a:graphic></p:graphicFrame>"


def cell(text: str, more: str = "") -> str:
    return f"<a:tc{more}><a:txBody><a:bodyPr/>{para(text)}</a:txBody></a:tc>"


def tree(kind: str, *shapes: str, more: str = "", after: str = "") -> str:
    return (f'<p:{kind} {NS} {more}><p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/>'
            f'</p:nvGrpSpPr><p:grpSpPr/>{"".join(shapes)}</p:spTree></p:cSld>{after}</p:{kind}>')


def rels(*rows: tuple[str, str, str]) -> str:
    body = "".join(f'<Relationship Id="{i}" Type="{REL}/{kind}" Target="{to}"/>' for i, kind, to in rows)
    return f'<Relationships xmlns="{PKG}relationships">{body}</Relationships>'


BOLD = '<a:rPr b="1"/>'
PIC = '<p:pic><p:blipFill><a:blip r:embed="rId2"/></p:blipFill></p:pic>'
ONE = [shape('type="title"', para(run("Plan", BOLD))), shape('idx="1"', para("Alpha"), para(""), para("Beta")), PIC]
TWO = [shape('type="title"', para("Numbers")), table([cell("a"), cell("b")], [cell("c"), cell("d", ' hMerge="1"')])]
THREE = [shape('type="title"', para("End")), shape('type="sldNum" idx="12"', para("3"))]
LAYOUT = rels(("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml"))
COLOURS = "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"
LAYOUTS = '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'


class Deck:
    """Parts by name; slides are (id, relationship id, member name)."""

    def __init__(self) -> None:
        self.rows = [(256, "rId11", "slide1"), (257, "rId12", "slide2"), (258, "rId13", "slide3")]
        self.extra = ""
        self.plain: dict[str, str | bytes] = {
            "_rels/.rels": rels(("rId1", "officeDocument", "ppt/presentation.xml")),
            "ppt/slides/slide1.xml": tree("sld", *ONE),
            "ppt/slides/_rels/slide1.xml.rels": rels(("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml"),
                                                     ("rId2", "image", "../media/image1.png")),
            "ppt/slides/slide2.xml": tree("sld", *TWO), "ppt/slides/_rels/slide2.xml.rels": LAYOUT,
            "ppt/slides/slide3.xml": tree("sld", *THREE), "ppt/slides/_rels/slide3.xml.rels": LAYOUT,
            "ppt/slideLayouts/slideLayout1.xml": tree("sldLayout", shape('type="title"', para("T")),
                                                      shape('idx="1"', para("B")), shape('type="dt" idx="10"', para("D")),
                                                      more='type="obj"'),
            "ppt/slideMasters/slideMaster1.xml": tree("sldMaster", after=LAYOUTS),
            "ppt/slideMasters/_rels/slideMaster1.xml.rels": LAYOUT,
            "ppt/media/image1.png": b"\x89PNG one",
        }
        self.links = [("rId90", "slideMaster", "slideMasters/slideMaster1.xml")]

    def swap(self, name: str, old: str, new: str) -> Deck:
        text = self.plain[name]
        assert isinstance(text, str) and old in text, old
        self.plain[name] = text.replace(old, new, 1)
        return self

    def raw(self) -> bytes:
        ids = "".join(f'<p:sldId id="{n}" r:id="{r}"/>' for n, r, _ in self.rows)
        kinds = "".join(f'<Override PartName="/{name}" ContentType="{CT}{name.split("/")[1][:-1]}+xml"/>'
                        for name in self.plain if name.startswith("ppt/slide") and name.endswith(".xml"))
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as box:
            box.writestr("[Content_Types].xml", (
                f'<Types xmlns="{PKG}content-types"><Default Extension="rels" ContentType="application/vnd.'
                f'openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
                f'<Default Extension="png" ContentType="image/png"/><Override PartName="/ppt/presentation.xml" '
                f'ContentType="{CT}presentation.main+xml"/>{kinds}</Types>'))
            box.writestr("ppt/presentation.xml",
                         f'<p:presentation {NS}><p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId90"/></p:sldMasterIdLst>'
                         f'<p:sldIdLst>{ids}</p:sldIdLst><p:sldSz cx="9" cy="5"/>{self.extra}</p:presentation>')
            box.writestr("ppt/_rels/presentation.xml.rels", rels(
                *((r, "slide", f"slides/{name}.xml") for _, r, name in self.rows), *self.links))
            for name, data in self.plain.items():
                box.writestr(name, data)
        return out.getvalue()

    def drop(self, at: int) -> Deck:
        name = self.rows.pop(at)[2]
        del self.plain[f"ppt/slides/{name}.xml"], self.plain[f"ppt/slides/_rels/{name}.xml.rels"]
        if name == "slide1":
            del self.plain["ppt/media/image1.png"]
        return self

    def new(self, at: int, *shapes: str, number: int = 300, links: str = LAYOUT, after: str = COLOURS) -> Deck:
        self.rows.insert(at, (number, "rId30", "slide9"))
        self.plain["ppt/slides/slide9.xml"] = tree("sld", *shapes, after=after)
        self.plain["ppt/slides/_rels/slide9.xml.rels"] = links
        return self


S1, S2, S3 = (f"ppt/slides/slide{n}.xml" for n in (1, 2, 3))
RAW = Deck().raw()
TITLE = {"op": "set_title", "slide": 1, "text": "New"}
BULLET = {"op": "set_bullet", "slide": 1, "bullet": "Beta", "text": "Gamma"}
CELL = {"op": "set_cell", "slide": 2, "table": 1, "row": 2, "column": 1, "text": "x"}
ADD = {"op": "add_slide", "after": 1, "title": "Fresh", "bullets": ["one", "two"]}


def fresh(title: str, *paras: str) -> list[str]:
    """The shapes of an added slide as the library writes them."""
    lock = '<p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>'
    return [shape('type="title"', para(title), name="Title 1", lock=lock),
            shape('idx="1"', *paras, name="Content Placeholder 2", number=3, lock=lock)]


FRESH = fresh("Fresh", para("one"), para("two"))


class Case(unittest.TestCase):
    def says(self, want: str, result: Deck | bytes, *steps: dict, original: Deck | bytes = RAW) -> None:
        first, last = (one.raw() if isinstance(one, Deck) else one for one in (original, result))
        got = compare_decks(first, list(steps), last)
        self.assertEqual(want, got.reason if isinstance(got, Refused) else got)


class MismatchTests(Case):
    def test_missing_change_fails(self) -> None:
        for step in (TITLE, BULLET, CELL, ADD, {"op": "delete_slide", "slide": 2}, {"op": "move_slide", "slide": 1, "to": 3}):
            with self.subTest(step["op"]):
                self.says(MISMATCH, RAW, step)
        self.says(MISMATCH, Deck().swap(S1, "Plan", "New"), TITLE, BULLET)
        self.says(MISMATCH, Deck().swap(S1, "Plan", "Newer"), TITLE)

    def test_extra_change_fails(self) -> None:
        for name, old, new in (
                (S1, "Alpha", "Alpha!"), (S1, 'b="1"', 'b="0"'), (S1, "<p:pic>", "<!--x--><p:pic>"),
                (S1, "<p:pic>", "<?x y?><p:pic>"), (S2, ">b<", ">B<"), (S3, "<p:spPr/>", "<p:spPr><a:noFill/></p:spPr>"),
                ("ppt/slideLayouts/slideLayout1.xml", ">B<", ">C<"), (S1, "<p:pic>", "loose text<p:pic>")):
            with self.subTest(new=new):
                self.says(MISMATCH, Deck().swap(S1, "Plan", "New").swap(name, old, new), TITLE)
                self.says(MISMATCH, Deck().swap(name, old, new))

    def test_extra_change_of_the_presentation_part_fails(self) -> None:
        deck = Deck()
        deck.extra = "<p:defaultTextStyle/>"
        self.says(MISMATCH, deck)

    def test_extra_change_of_a_slide_id_fails(self) -> None:
        deck = Deck()
        deck.rows[1] = (299, *deck.rows[1][1:])
        self.says(MISMATCH, deck)

    def test_moved_slide_list_fails(self) -> None:
        deck = Deck().raw()
        with zipfile.ZipFile(io.BytesIO(deck)) as box:
            show = box.read("ppt/presentation.xml").decode()
        size = '<p:sldSz cx="9" cy="5"/>'
        self.says(MISMATCH, rewrite(deck, "ppt/presentation.xml", show.replace(size, "").replace("<p:sldIdLst>", size + "<p:sldIdLst>")))

    def test_lost_slide_fails(self) -> None:
        self.says(MISMATCH, Deck().drop(2))
        self.says(MISMATCH, Deck().drop(2).swap(S1, "Plan", "New"), TITLE)
        self.says(MISMATCH, Deck().drop(2), {"op": "delete_slide", "slide": 2})

    def test_deleted_slide_left_in_the_file_fails(self) -> None:
        delete = {"op": "delete_slide", "slide": 2}
        linked = Deck()
        linked.links.append(("rId12", "slide", "slides/slide2.xml"))
        del linked.rows[1]
        self.says(MISMATCH, linked, delete)
        loose = Deck()
        del loose.rows[1]
        self.says(MISMATCH, loose, delete)

    def test_picture_of_a_deleted_slide_left_in_the_file_fails(self) -> None:
        deck = Deck().drop(0)
        deck.plain["ppt/media/image1.png"] = b"\x89PNG one"
        self.says(MISMATCH, deck, {"op": "delete_slide", "slide": 1})

    def test_lost_picture_fails(self) -> None:
        self.says(MISMATCH, Deck().swap(S1, PIC, "").swap(S1, "Plan", "New"), TITLE)
        gone = Deck().swap(S1, PIC, "")
        gone.plain["ppt/slides/_rels/slide1.xml.rels"] = LAYOUT
        del gone.plain["ppt/media/image1.png"]
        self.says(MISMATCH, gone)

    def test_other_picture_fails(self) -> None:
        deck = Deck()
        deck.plain["ppt/media/image1.png"] = b"\x89PNG two"
        self.says(MISMATCH, deck)

    def test_one_picture_for_two_fails(self) -> None:
        def two(second: str, other: bytes = b"\x89PNG two") -> Deck:
            deck = Deck()
            deck.plain["ppt/slides/_rels/slide1.xml.rels"] = rels(
                ("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml"), ("rId2", "image", "../media/image1.png"),
                ("rId3", "image", f"../media/{second}.png"))
            deck.plain["ppt/media/image2.png"] = other
            return deck
        self.says(MISMATCH, two("image1"), original=two("image2"))
        self.says(MISMATCH, two("image2"), original=two("image1"))
        self.says(MISMATCH, two("image2", b"\x89PNG one"), original=two("image1", b"\x89PNG one"))

    def test_other_kind_of_part_or_link_fails(self) -> None:
        raw = Deck().raw()
        with zipfile.ZipFile(io.BytesIO(raw)) as box:
            kinds = box.read("[Content_Types].xml").decode()
        self.says(MISMATCH, rewrite(raw, "[Content_Types].xml", kinds.replace("image/png", "image/jpeg")))
        for old, new in (("/image", "/chart"), ("image1.png", "image1.png#x")):
            self.says(MISMATCH, Deck().swap("ppt/slides/_rels/slide1.xml.rels", old, new))

    def test_member_that_nothing_links_to_fails(self) -> None:
        deck = Deck()
        deck.plain["ppt/media/image7.png"] = b"\x89PNG x"
        self.says(MISMATCH, deck)

    def test_changed_text_around_a_line_break_fails(self) -> None:
        old = Deck().swap(S1, para("Beta"), para("Be", "<a:br/>", "ta"))
        self.says(MISMATCH, Deck().swap(S1, para("Beta"), para("Beta", "<a:br/>")), original=old)
        self.says(MISMATCH, Deck().swap(S1, "Alpha", "A").swap(S1, para("Beta"), para("Be", "ta", "<a:br/>")), original=old)

    def test_changed_text_of_a_field_fails(self) -> None:
        number = '<a:fld id="{1}" type="slidenum"><a:rPr/><a:t>3</a:t></a:fld>'
        old = Deck().swap(S1, para("Beta"), para("Be", number))
        self.says(MATCH, old, original=old)
        for new in (number.replace(">3<", ">4<"), number.replace("slidenum", "datetime"), run("3"), ""):
            with self.subTest(new):
                self.says(MISMATCH, Deck().swap(S1, para("Beta"), para("Be", new) if new else para("Be")), original=old)

    def test_relationships_file_that_the_original_lacks_fails(self) -> None:
        page = tree("notes")
        for name in ("ppt/media/_rels/image1.png.rels", "ppt/slideLayouts/_rels/notes1.xml.rels",
                     "ppt/media/_rels/image9.png.rels", "ppt/_rels/slides.rels"):
            for step, text in ((None, "Plan"), (TITLE, "New")):
                with self.subTest(name=name, step=step):
                    old, new = Deck(), Deck().swap(S1, "Plan", text)
                    for deck in (old, new):  # a part of XML that links to nothing
                        deck.plain["ppt/slideLayouts/notes1.xml"] = page
                        deck.links.append(("rId70", "notesMaster", "slideLayouts/notes1.xml"))
                    steps = [step] if step else []
                    self.says(MATCH, new, *steps, original=old)
                    new.plain[name] = rels()
                    self.says(MISMATCH, new, *steps, original=old)
                    new.plain[name] = rels(("rId1", "image", "/ppt/media/image1.png"))
                    self.says(MISMATCH, new, *steps, original=old)

    def test_slide_id_in_another_spelling_fails(self) -> None:
        for number in ("0300", "+300", " 300", "300 ", "3_00", "\u0663\u0660\u0660", "3e2", ""):
            with self.subTest(number):
                self.says(MISMATCH, Deck().new(1, *FRESH, number=number), ADD)
                twice = Deck().new(1, *FRESH)
                twice.rows[2] = (number, *twice.rows[2][1:])
                self.says(MISMATCH, twice, ADD)
                old = Deck()
                old.rows[1] = (number, *old.rows[1][1:])
                self.says(MISMATCH, old)
                self.says(pptx_verify.NO_ORIGINAL, old, original=old)
                self.says(pptx_verify.NO_ORIGINAL, old, ADD, original=old)

    def test_odd_run_or_line_break_is_not_joined_away(self) -> None:
        odd = ('<a:r x="1"><a:t>Alpha</a:t></a:r>', "<a:r>y<a:t>Alpha</a:t></a:r>", "<a:fld><a:t>Alpha</a:t></a:fld>",
               "<a:r><!--x--><a:t>Alpha</a:t></a:r>",
               "<a:r><a:t>Alpha</a:t><a:t>Alpha</a:t></a:r>", run("Alpha") + "<a:br><a:x/></a:br>")
        for one in odd:
            with self.subTest(one):
                self.says(MISMATCH, Deck().swap(S1, run("Alpha"), one))
        self.says(MISMATCH, Deck().swap(S1, run("Alpha"), run("Alpha") + "<a:br/>"),
                  original=Deck().swap(S1, run("Alpha"), run("Alpha") + "<a:br><a:x/></a:br>"))

    def test_changed_white_space_of_a_text_fails(self) -> None:
        self.says(MISMATCH, Deck().swap(S1, "Alpha", "  "), original=Deck().swap(S1, "Alpha", " "))

    def test_line_break_or_text_with_an_extra_fails(self) -> None:
        for one in ('<a:br x="1"/>', "<a:br>junk</a:br>", '<a:br x="1"><a:rPr/></a:br>', "<a:br>junk<a:rPr/></a:br>",
                    "<break><format/></break>", "<a:break/>"):
            with self.subTest(one):
                self.says(MISMATCH, Deck().swap(S1, "</a:r></a:p>", f"</a:r>{one}</a:p>"),
                          original=Deck().swap(S1, "</a:r></a:p>", "</a:r><a:br/></a:p>"))
        for one in ('<a:r><a:t x="1">Alpha</a:t></a:r>', '<a:r><a:t xml:space="odd">Alpha</a:t></a:r>',
                    '<a:r><a:t xml:space="preserve" x="1">Alpha</a:t></a:r>', '<a:r><a:t xml:lang="tr">Alpha</a:t></a:r>',
                    '<run text="Alpha"><format/></run>'):
            with self.subTest(one):
                self.says(MISMATCH, Deck().swap(S1, run("Alpha"), one))
        self.says(MISMATCH, Deck().swap(S1, run("Alpha"), '<a:r><a:t xml:space="preserve">Alpha</a:t></a:r>'))

    def test_part_that_is_xml_on_one_side_only_fails(self) -> None:
        self.says(MISMATCH, picture("xml", "image/x", 'b="2" a="1"'), original=picture("bin", "image/x"))
        self.says(MISMATCH, picture("bin", "image/x", 'b="2" a="1"'), original=picture("xml", "image/x"))
        self.says(MISMATCH, picture("bin", "image/x", 'b="2" a="1"'), original=picture("bin", "image/x"))

    def test_custom_show_that_would_play_another_slide_fails(self) -> None:
        show = ('<p:custShowLst><p:custShow name="A" id="0"><p:sldLst><p:sld r:id="rId11"/></p:sldLst></p:custShow>'
                '</p:custShowLst>')
        for extra in (show, ""):
            old, good, bad = Deck(), *(Deck().swap(S1, "Plan", "New") for _ in range(2))
            old.extra = good.extra = bad.extra = extra
            bad.rows[:2] = [(256, "rId12", "slide1"), (257, "rId11", "slide2")]
            self.says(MATCH, good, TITLE, original=old)
            self.says(MISMATCH, bad, TITLE, original=old)

    def test_drawing_as_text_is_compared_byte_for_byte(self) -> None:
        def with_(text: str, at: str = "x='1'") -> bytes:
            return rewrite(picture("svg", "image/svg+xml"), "ppt/media/image1.svg", f"<svg><text {at}>{text}</text></svg>")
        old = with_("<tspan>A</tspan> <tspan>B</tspan>")
        self.says(MATCH, old, original=old)
        self.says(MISMATCH, with_("<tspan>A</tspan><tspan>B</tspan>"), original=old)
        self.says(MISMATCH, with_("<tspan>A</tspan> <tspan>B</tspan>", 'x="1"'), original=old)

    def test_loose_text_between_two_runs_fails(self) -> None:
        self.says(MISMATCH, Deck().swap(S1, para("Alpha"), "<a:p>" + run("Alpha") + "loose</a:p>"))
        self.says(MISMATCH, Deck().swap(S1, run("Alpha"), run("Al") + "loose" + run("pha")),
                  original=Deck().swap(S1, run("Alpha"), run("Al") + run("pha")))

    def test_two_equal_pictures_made_one_fails(self) -> None:
        def two(second: str) -> Deck:
            deck = Deck()
            deck.plain["ppt/slides/_rels/slide3.xml.rels"] = rels(
                ("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml"), ("rId2", "image", f"../media/{second}.png"))
            deck.plain[f"ppt/media/{second}.png"] = b"\x89PNG one"
            return deck
        self.says(MISMATCH, two("image1"), original=two("image2"))
        self.says(MISMATCH, two("image2"), original=two("image1"))


def picture(ending: str, kind: str, attrs: str = 'a="1" b="2"') -> bytes:
    """A deck whose picture is a small XML text in a part of this ending and content type."""
    deck = Deck().swap("ppt/slides/_rels/slide1.xml.rels", "image1.png", "image1." + ending)
    del deck.plain["ppt/media/image1.png"]
    deck.plain["ppt/media/image1." + ending] = f"<x {attrs}/>"
    raw = deck.raw()
    with zipfile.ZipFile(io.BytesIO(raw)) as box:
        kinds = box.read("[Content_Types].xml").decode()
    row = f'<Override PartName="/ppt/media/image1.{ending}" ContentType="{kind}"/></Types>'
    return rewrite(raw, "[Content_Types].xml", kinds.replace("</Types>", row))


def rewrite(raw: bytes, name: str, data: str | bytes | None) -> bytes:
    """The same file with one member replaced, or left out."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as old, zipfile.ZipFile(out, "w") as new:
        for one in old.namelist():
            if one != name:
                new.writestr(one, old.read(one))
            elif data is not None:
                new.writestr(one, data)
    return out.getvalue()


class AddedSlideTests(Case):
    def test_only_the_text_of_the_step_passes(self) -> None:
        self.says(MATCH, Deck().new(1, *FRESH), ADD)
        self.says(MATCH, Deck().new(0, *fresh("T", "<a:p/>")), {"op": "add_slide", "after": 0, "title": "T", "bullets": []})
        lines = para("a", "<a:br/>", "b")
        self.says(MATCH, Deck().new(1, *fresh("Fresh", lines)), {**ADD, "bullets": ["a\nb"]})
        extra = shape('type="dt" idx="10"', para(), number=4)
        for shapes in (FRESH[:1], FRESH[1:], FRESH[::-1], [*FRESH, FRESH[1].replace('id="3"', 'id="4"')], [*FRESH, extra],
                       fresh("Fresh", para("one"), para("2")), fresh("Fresh", para("one")), fresh("Other", para("one"), para("two"))):
            with self.subTest(str(shapes)[:300]):
                self.says(MISMATCH, Deck().new(1, *shapes), ADD)

    def test_no_number_or_name_may_differ(self) -> None:
        def with_(old: str, new: str) -> Deck:
            return Deck().new(1, *FRESH).swap("ppt/slides/slide9.xml", old, new)
        self.says(MISMATCH, with_('id="3"', 'id="17"'), ADD)
        self.says(MISMATCH, with_("Placeholder 2", "Placeholder 16"), ADD)
        for old, new in (('id="3"', 'id="2"'), ('id="3"', 'id="1"'), ('id="3"', 'id="x"'), ('id="3" ', ""), ("Title 1", "Title one"),
                         ("Title 1", "Secret words 1"), ("Title 1", "Picture Placeholder 1"), ("Title 1", "Subtitle 1"),
                         ("Title 1", "Vertical Text Placeholder 1"), ("Title 1", "Title 1 more"), (' name="Title 1"', ""),
                         ('id="1" name=""', 'id="1" name="Title 1"'), ('noGrp="1"', 'noGrp="0"')):
            with self.subTest(new=new, old=old):
                self.says(MISMATCH, with_(old, new), ADD)

    def test_names_come_from_the_kind_and_direction_of_the_place(self) -> None:
        layout, new = "ppt/slideLayouts/slideLayout1.xml", "ppt/slides/slide9.xml"
        old = Deck().swap(layout, '<p:ph idx="1"/>', '<p:ph type="body" orient="vert" idx="1"/>')
        more = shape('type="subTitle" idx="2"', para("S")) + shape('type="pic" idx="3"', para("P")) + "</p:spTree>"
        old.swap(layout, "</p:spTree>", more)
        lock = '<p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>'
        image = shape('type="pic" idx="3"', name="Picture Placeholder 4", number=5, lock=lock)
        image = image[:image.index("<p:txBody>")] + "</p:sp>"
        shapes = [FRESH[0], shape('type="body" orient="vert" idx="1"', para("one"), para("two"),
                                  name="Vertical Text Placeholder 2", number=3, lock=lock),
                  shape('type="subTitle" idx="2"', "<a:p/>", name="Subtitle 3", number=4, lock=lock), image]

        def result(old_name: str = "Title 1", new_name: str = "Title 1") -> Deck:
            deck = Deck()
            deck.plain[layout] = old.plain[layout]
            return deck.new(1, *shapes).swap(new, f'name="{old_name}"', f'name="{new_name}"')
        self.says(MATCH, result(), ADD, original=old)
        for pair in (("Vertical Text Placeholder 2", "Text Placeholder 2"), ("Subtitle 3", "Title 3"),
                     ("Picture Placeholder 4", "Content Placeholder 4"), ("Picture Placeholder 4", "Picture Placeholder 5")):
            with self.subTest(pair):
                self.says(MISMATCH, result(*pair), ADD, original=old)

    def test_places_are_counted_before_a_shape_is_built(self) -> None:
        deck = Deck().swap("ppt/slideLayouts/slideLayout1.xml", "</p:spTree>", "".join(
            shape(f'type="pic" idx="{n}"') for n in range(20, 21 + pptx_verify.MAX_PLACES)) + "</p:spTree>")
        with mock.patch.object(pptx_verify, "_new_shape") as build:
            self.says(pptx_verify.NO_LAYOUT, RAW, ADD, original=deck)
        build.assert_not_called()
        for cap, want in ((2, MATCH), (1, pptx_verify.NO_LAYOUT)):
            with mock.patch.object(pptx_verify, "MAX_PLACES", cap):
                self.says(want, Deck().new(1, *FRESH), ADD)

    def test_layout_that_masters_share_is_read_once(self) -> None:
        deck = Deck().swap("ppt/slideLayouts/slideLayout1.xml", 'type="obj"', 'type="blank"')
        deck.swap("ppt/slideLayouts/slideLayout1.xml", "</p:spTree>", shape('type="body" idx="2"') + "</p:spTree>")
        more = ""
        for n in range(2, 6):
            deck.plain[f"ppt/slideMasters/slideMaster{n}.xml"] = tree("sldMaster", after=LAYOUTS)
            deck.plain[f"ppt/slideMasters/_rels/slideMaster{n}.xml.rels"] = LAYOUT
            deck.links.append((f"rId9{n}", "slideMaster", f"slideMasters/slideMaster{n}.xml"))
            more += f'<p:sldMasterId id="{2147483700 + n}" r:id="rId9{n}"/>'
        raw = deck.raw()
        with zipfile.ZipFile(io.BytesIO(raw)) as box:
            main = box.read("ppt/presentation.xml").decode()
        raw = rewrite(raw, "ppt/presentation.xml", main.replace("</p:sldMasterIdLst>", more + "</p:sldMasterIdLst>"))
        read: list[bytes] = []
        real = pptx_verify._Reader
        with mock.patch.object(pptx_verify, "_Reader", side_effect=lambda blob, *more: read.append(blob) or real(blob, *more)):
            self.says(pptx_verify.NO_LAYOUT, raw, ADD, original=raw)
        self.assertEqual(sum(b"<p:sldMaster " in blob for blob in read), 5)
        self.assertEqual(sum(b"<p:sldLayout " in blob for blob in read), 1)

    def test_spot_of_a_link_is_not_a_piece_of_its_type(self) -> None:
        rels_of = "ppt/slides/_rels/slide1.xml.rels"
        old = Deck().swap(rels_of, "image1.png", "image1.png#x")
        self.says(MATCH, old, original=old)
        self.says(MISMATCH, Deck().swap(rels_of, "/image\"", "/image#x\""), original=old)

    def test_only_ascii_letters_of_a_part_name_are_alike(self) -> None:
        for name, says in (("ppt/_rels/presentation.xml.rels", "unverifiable:result"), ("[Content_Types].xml", MISMATCH)):
            with zipfile.ZipFile(io.BytesIO(RAW)) as box:
                text = box.read(name).decode()
            self.assertIn("slides/slide1.xml", text)
            for letter, expected in (("S", MATCH), ("\u017f", says)):
                new = rewrite(RAW, name, text.replace("slides/slide1.xml", letter + "lides/slide1.xml"))
                self.says(expected, new)
        name = "ppt/slides/_rels/slide2.xml.rels"
        for letter, expected in (("S", MATCH), ("\u017f", "unverifiable:result")):
            self.says(expected, Deck().swap(name, "slideLayouts/", letter + "lideLayouts/"))

    def test_relationship_id_of_the_original_on_the_new_slide_fails(self) -> None:
        steps = (ADD, {"op": "delete_slide", "slide": 1})
        deck = Deck().drop(0).new(0, *FRESH)
        self.says(MATCH, deck, *steps)
        for link in ("rId11", "rId12", "rId90"):
            deck.rows[0] = (300, link, "slide9")
            with self.subTest(link):
                self.assertNotEqual(MATCH, compare_decks(RAW, list(steps), deck.raw()))

    def test_layout_that_does_not_foretell_the_slide_is_refused(self) -> None:
        name = "ppt/slideLayouts/slideLayout1.xml"
        for old, new in ((shape('type="title"', para("T")), ""),
                         ("</p:spTree>", shape('type="body" idx="2"') + "</p:spTree>"),
                         ("</p:spTree>", '<p:pic><p:nvPicPr><p:nvPr><p:ph type="pic" idx="3"/></p:nvPr></p:nvPicPr></p:pic></p:spTree>')):
            with self.subTest(new=new):
                for kind in ("obj", "title"):  # of the usual type or not
                    self.says(pptx_verify.NO_LAYOUT, RAW, ADD, original=Deck().swap(name, old, new).swap(name, 'type="obj"', f'type="{kind}"'))
        self.says(pptx_verify.NO_LAYOUT, RAW, ADD, original=Deck().swap("ppt/slideMasters/slideMaster1.xml", LAYOUTS, ""))

    def test_place_that_the_layout_lacks_fails(self) -> None:
        self.says(MISMATCH, Deck().new(1, FRESH[0], FRESH[1].replace('idx="1"', 'idx="7"')), ADD)
        self.says(MISMATCH, Deck().new(1, *FRESH, shape("", para(), number=9)), ADD)

    def test_anything_else_on_it_fails(self) -> None:
        self.says(MISMATCH, Deck().new(1, *FRESH, "<p:pic/>"), ADD)
        self.says(MISMATCH, Deck().new(1, FRESH[0], FRESH[1].replace(' id="3"', ' id="3" hidden="1"')), ADD)
        self.says(MISMATCH, Deck().new(1, *FRESH, "stray"), ADD)
        self.says(MISMATCH, Deck().new(1, *FRESH, after=COLOURS + "<p:timing/>"), ADD)

    def test_id_out_of_range_fails(self) -> None:
        for number in (255, 2 ** 31, "x"):
            self.says(MISMATCH, Deck().new(1, *FRESH, number=number), ADD)

    def test_number_of_a_placeholder_is_read_in_plain_digits_only(self) -> None:
        layout = "ppt/slideLayouts/slideLayout1.xml"
        for number in ("01", "+1", " 1", "1 ", "\u0661", "1_0", "-1", "x", ""):
            with self.subTest(number):
                ph = f'idx="{number}"'
                result = Deck().new(1, FRESH[0], FRESH[1].replace('idx="1"', ph))
                self.says(MISMATCH, result, ADD)
                old = Deck().swap(layout, 'idx="1"', ph)
                for text in (ph, 'idx="1"'):  # as written, and as a library would write it
                    result = Deck().swap(layout, 'idx="1"', ph).new(1, FRESH[0], FRESH[1].replace('idx="1"', text))
                    self.says(pptx_verify.NO_ORIGINAL, result, ADD, original=old)
                self.says(MATCH, old, original=old)  # nothing is added, so nobody reads the number
        for number in ("10", "4294967295"):
            old, new = (Deck().swap(layout, 'idx="1"', f'idx="{number}"') for _ in range(2))
            self.says(MATCH, new.new(1, FRESH[0], FRESH[1].replace('idx="1"', f'idx="{number}"')), ADD, original=old)

    def test_links_other_than_one_layout_fail(self) -> None:
        lay = ("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml")
        for links in (rels(lay, ("rId2", "image", "../media/image1.png")), rels(("rId1", "image", "../media/image1.png"))):
            self.says(MISMATCH, Deck().new(1, *FRESH, links=links), ADD)

    def test_layout_that_is_not_of_the_original_fails(self) -> None:
        deck = Deck().new(1, *FRESH, links=rels(("rId1", "slideLayout", "../slideLayouts/slideLayout2.xml")))
        deck.plain["ppt/slideLayouts/slideLayout2.xml"] = deck.plain["ppt/slideLayouts/slideLayout1.xml"]
        self.says(MISMATCH, deck, ADD)

    def test_other_content_type_fails(self) -> None:
        raw = Deck().new(1, *FRESH).raw()
        with zipfile.ZipFile(io.BytesIO(raw)) as box:
            kinds = box.read("[Content_Types].xml").decode()
        at = kinds.index("slide9.xml")
        self.says(MISMATCH, rewrite(raw, "[Content_Types].xml", kinds[:at] + kinds[at:].replace("slide+xml", "notes+xml", 1)), ADD)

    def test_part_of_the_original_as_added_slide_fails(self) -> None:
        # The old slide 3 is also linked from slide 2, so the "new" slide would be an old part.
        def linked() -> Deck:
            deck = Deck()
            deck.plain["ppt/slides/_rels/slide2.xml.rels"] = rels(
                ("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml"), ("rId5", "slide", "slide9.xml"))
            deck.plain["ppt/slides/slide9.xml"] = tree("sld", *FRESH, after=COLOURS)
            deck.plain["ppt/slides/_rels/slide9.xml.rels"] = LAYOUT
            return deck
        self.says(MISMATCH, linked().new(1, *FRESH), ADD, original=linked())

    def test_shape_without_a_place_fails_though_the_layout_has_one_too(self) -> None:
        def deck() -> Deck:
            return Deck().swap("ppt/slideLayouts/slideLayout1.xml", "</p:spTree>", shape("", para("art")) + "</p:spTree>")
        self.says(MATCH, deck().new(1, *FRESH), ADD, original=deck())
        self.says(MISMATCH, deck().new(1, *FRESH, shape("", para(), number=9)), ADD, original=deck())


class MatchTests(Case):
    def test_correct_edit_passes(self) -> None:
        deck = Deck().swap(S1, "Plan", "New").swap(S1, "Beta", "Gamma").swap(S2, ">c<", ">x<").new(1, *FRESH)
        self.says(MATCH, deck, TITLE, BULLET, CELL, ADD)
        self.says(MATCH, RAW)

    def test_correct_delete_and_move_pass(self) -> None:
        self.says(MATCH, Deck().drop(1), {"op": "delete_slide", "slide": 2})
        deck = Deck()
        deck.rows = [deck.rows[1], deck.rows[2], deck.rows[0]]
        self.says(MATCH, deck, {"op": "move_slide", "slide": 1, "to": 3})
        self.says(MATCH, RAW, ADD, {"op": "delete_slide", "slide": 2})

    def test_slide_numbers_are_those_of_the_moment(self) -> None:
        deck = Deck().drop(0).swap(S2, "Numbers", "New")
        self.says(MATCH, deck, {"op": "delete_slide", "slide": 1}, TITLE)

    def test_renamed_slides_pass_and_renamed_relationships_do_not(self) -> None:
        deck = Deck().drop(0)
        step = {"op": "delete_slide", "slide": 1}
        names = ("ppt/slides/{}.xml", "ppt/slides/_rels/{}.xml.rels")
        for new, old in (("slide1", "slide2"), ("slide2", "slide3")):
            for name in names:
                deck.plain[name.format(new)] = deck.plain.pop(name.format(old))
        deck.rows = [(257, "rId12", "slide1"), (258, "rId13", "slide2")]
        self.says(MATCH, deck, step)
        deck.rows = [(257, "rId1", "slide1"), (258, "rId2", "slide2")]
        self.says(MISMATCH, deck, step)
        deck.rows = [(257, "rId12", "slide1"), (258, "rId13", "other")]
        for name in names:
            deck.plain[name.format("other")] = deck.plain.pop(name.format("slide2"))
        self.says(MISMATCH, deck, step)

    def test_attribute_order_says_nothing_and_the_cut_of_the_runs_does(self) -> None:
        self.says(MISMATCH, Deck().swap(S1, run("Plan", BOLD), run("Pl", BOLD) + run("", BOLD) + run("an", BOLD)))
        self.says(MATCH, Deck().swap(S2, 'id="1" name=""', 'name="" id="1"'))
        self.says(MISMATCH, Deck().swap(S1, run("Plan", BOLD), run("Pl", BOLD) + run("an")))

    def test_blank_text_between_elements_may_go_but_not_where_it_is_kept(self) -> None:
        for name in (S1, "ppt/slideLayouts/slideLayout1.xml"):
            for start, want in (("<p:spPr>", MATCH), ('<p:spPr xml:space="preserve">', MISMATCH),
                                ('<p:spPr xml:space="preserve"><p:x xml:space="default">', MATCH)):
                end = "</p:x></p:spPr>" if "<p:x " in start else "</p:spPr>"
                with self.subTest(name=name, start=start):
                    self.says(want, Deck().swap(name, "<p:spPr/>", f"{start}<p:y/><p:z/>{end}"),
                              original=Deck().swap(name, "<p:spPr/>", f"{start}<p:y/>\n <p:z/>{end}"))

    def test_blank_text_beside_a_comment_in_a_text_counts(self) -> None:
        self.says(MISMATCH, Deck().swap(S1, "<a:t>Alpha</a:t>", "<a:t><!--x--></a:t>"),
                  original=Deck().swap(S1, "<a:t>Alpha</a:t>", "<a:t> <!--x--></a:t>"))

    def test_blank_text_beside_a_comment_alone_counts(self) -> None:
        old, new = (Deck().swap(S1, "<p:pic>", f"<p:x>{blank}<!--x--></p:x><p:pic>") for blank in ("  ", ""))
        self.says(MATCH, old, original=old)
        self.says(MISMATCH, new, original=old)

    def test_declaration_that_repeats_the_one_in_force_may_go(self) -> None:
        again = '<p:pic xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        self.says(MATCH, RAW, original=Deck().swap(S1, "<p:pic>", again))
        self.says(MISMATCH, RAW, original=Deck().swap(S1, "<p:pic>", '<p:pic xmlns:q="urn:q">'))

    def test_line_breaks_and_end_format(self) -> None:
        old = Deck().swap(S1, para("Beta"), para("Beta", "tail", "<a:endParaRPr/>"))
        new = Deck().swap(S1, para("Beta"), para("x", "<a:br/>", "y", "<a:endParaRPr/>"))
        for text in ("x\ny", "x\r\ny", "x\ry"):
            self.says(MATCH, new, {**BULLET, "bullet": "Betatail", "text": text}, original=old)
        empty = Deck().swap(S1, run("Plan", BOLD), '<a:endParaRPr b="1"/>')
        self.says(MATCH, Deck().swap(S1, run("Plan", BOLD), run("New", BOLD) + '<a:endParaRPr b="1"/>'), TITLE, original=empty)

    def test_new_text_takes_the_first_format(self) -> None:
        old = Deck().swap(S1, run("Plan", BOLD), run("Pl", BOLD) + run("an"))
        self.says(MATCH, Deck().swap(S1, "Plan", "New"), TITLE, original=old)
        self.says(MISMATCH, Deck().swap(S1, run("Plan", BOLD), run("New")), TITLE, original=old)

    def test_shape_without_text_is_passed_over(self) -> None:
        old, new = (Deck().swap(S1, "Plan", t).swap(S1, "<p:pic>", "<p:sp><p:nvSpPr/></p:sp><p:pic>") for t in ("Plan", "New"))
        self.says(MATCH, new, TITLE, original=old)

    def test_title_of_two_paragraphs_is_refused(self) -> None:
        old = Deck().swap(S1, para(run("Plan", BOLD)), para(run("Plan", BOLD)) + para("more"))
        self.says(pptx_verify.NO_TARGET, Deck().swap(S1, "Plan", "New"), TITLE, original=old)

    def test_bullet_outside_a_placeholder_of_the_slide_is_refused(self) -> None:
        inner = shape('idx="1"', para("grouped"))
        group = f'<p:grpSp><p:nvGrpSpPr><p:cNvPr id="5" name="g"/></p:nvGrpSpPr>{inner}</p:grpSp>'
        deck = Deck().swap(S3, "</p:spTree>", shape("", para("free")) + group + "</p:spTree>")
        for text in ("free", "grouped", "End", "3"):
            with self.subTest(text):
                self.says(pptx_verify.NO_TARGET, deck, {**BULLET, "slide": 3, "bullet": text}, original=deck)

    def test_two_titles_are_refused(self) -> None:
        for second in (shape('type="title"', para()), shape('type="ctrTitle"', para("Plan"))):
            old = Deck().swap(S1, ONE[0], ONE[0] + second)
            self.says(pptx_verify.NO_TARGET, old, TITLE, original=old)

    def test_a_title_in_a_group_is_refused(self) -> None:
        old = Deck().swap(S1, ONE[0], f"<p:grpSp>{ONE[0]}</p:grpSp>")
        self.says(pptx_verify.NO_TARGET, old, TITLE, original=old)

    def test_deck_without_a_slide_list(self) -> None:
        with zipfile.ZipFile(io.BytesIO(RAW)) as box:
            show = box.read("ppt/presentation.xml").decode()
        cut = show[:show.index("<p:sldIdLst>")] + show[show.index("</p:sldIdLst>") + len("</p:sldIdLst>"):]
        bare = rewrite(RAW, "ppt/presentation.xml", cut)
        self.says(MATCH, bare, original=bare)
        empty = Deck().drop(0).drop(0).drop(0)
        first = empty.raw()
        with zipfile.ZipFile(io.BytesIO(first)) as box:
            show = box.read("ppt/presentation.xml").decode()
        first = rewrite(first, "ppt/presentation.xml", show.replace("<p:sldIdLst></p:sldIdLst>", ""))
        self.says(MATCH, empty.new(0, *FRESH), {**ADD, "after": 0}, original=first)
        self.says(MISMATCH, bare)

    def test_member_loose_in_the_original_may_stay_or_go(self) -> None:
        old = Deck()
        old.plain["ppt/media/image7.png"] = b"\x89PNG x"
        self.says(MATCH, old, original=old)
        self.says(MATCH, RAW, original=old)

    def test_empty_relationships_file_of_the_original_may_stay_or_go(self) -> None:
        old, new = Deck(), Deck().swap(S1, "Plan", "New")
        for deck in (old, new):
            deck.plain["ppt/media/_rels/image1.png.rels"] = rels()
        self.says(MATCH, new, TITLE, original=old)
        self.says(MATCH, Deck().swap(S1, "Plan", "New"), TITLE, original=old)

    def test_first_run_gives_the_format_even_without_text(self) -> None:
        italic = '<a:rPr i="1"/>'
        for rest in ("Plan", ""):
            old = Deck().swap(S1, run("Plan", BOLD), run("", italic) + run(rest, BOLD))
            self.says(MATCH, Deck().swap(S1, run("Plan", BOLD), run("New", italic)), TITLE, original=old)
            self.says(MISMATCH, Deck().swap(S1, "Plan", "New"), TITLE, original=old)

    def test_xml_part_the_library_does_not_read_is_compared_byte_for_byte(self) -> None:
        for ending, kind in (("xml", "image/x"), ("bin", "application/x+xml"), ("bin", "application/xml ; charset=utf-8")):
            with self.subTest(ending=ending, kind=kind):
                self.says(MISMATCH, picture(ending, kind, 'b="2" a="1"'), original=picture(ending, kind))
                self.says(MISMATCH, picture(ending, kind, 'a="1" b="3"'), original=picture(ending, kind))

    def test_a_slide_is_read_once_for_many_steps(self) -> None:
        steps = [{**BULLET, "bullet": old, "text": new} for old, new in [("Beta", "Gamma"), ("Gamma", "Beta")] * 20]
        with mock.patch.object(pptx_verify, "_says", wraps=pptx_verify._says) as says:
            self.says(MATCH, RAW, *steps)
        self.assertEqual(4, says.call_count)  # each paragraph of slide 1 once

    def test_a_shared_part_is_read_once(self) -> None:
        name = "ppt/slideLayouts/slideLayout1.xml"
        links = rels(*((f"rId{n}", "slideLayout", "../slideLayouts/slideLayout1.xml") for n in range(1, 9)))
        old, new = Deck(), Deck().swap(name, 'id="1" name=""', 'name="" id="1"')
        for deck in (old, new):
            deck.plain["ppt/slides/_rels/slide3.xml.rels"] = links
        for n in range(20, 25):
            new.rows.append((300 + n, f"rId{n}", f"slide{n}"))
            new.plain[f"ppt/slides/slide{n}.xml"] = tree("sld", *FRESH, after=COLOURS)
            new.plain[f"ppt/slides/_rels/slide{n}.xml.rels"] = LAYOUT
        with mock.patch.object(pptx_verify, "_Reader", wraps=pptx_verify._Reader) as reader:
            self.says(MATCH, new, *({**ADD, "after": n} for n in range(3, 8)), original=old)
        blobs = [call.args[0].decode() for call in reader.call_args_list]
        self.assertEqual(1, blobs.count(str(new.plain[name])))
        self.assertLessEqual(blobs.count(str(old.plain[name])), 2)  # to compare, and once for all added slides


class NotCheckedTests(Case):
    def test_every_plain_format_is_followed(self) -> None:
        colour = ('<a:schemeClr val="tx1"><a:lumMod val="65000"/><a:lumOff val="35000"/><a:alpha val="5"/></a:schemeClr>')
        fill = f"<a:solidFill>{colour}</a:solidFill>"
        inner = (f'<a:ln w="9" cap="flat" cmpd="sng" algn="ctr">{fill}<a:prstDash val="solid"/><a:miter lim="8"/><a:headEnd type="none" '
                 f'w="med" len="med"/></a:ln><a:gradFill flip="none" rotWithShape="1"><a:gsLst><a:gs pos="0"><a:srgbClr val="FF0000"/>'
                 f'</a:gs></a:gsLst><a:lin ang="5" scaled="1"/><a:tileRect/></a:gradFill><a:effectLst><a:outerShdw blurRad="3" dist="3" '
                 f'dir="2" algn="tl" rotWithShape="0"><a:prstClr val="black"/></a:outerShdw></a:effectLst><a:highlight><a:srgbClr '
                 f'val="FFFF00"/></a:highlight><a:uLnTx/><a:uFillTx/><a:latin typeface="Arial" panose="020B" pitchFamily="34" '
                 f'charset="0"/><a:ea typeface="+mn-ea"/><a:cs typeface="Arial"/><a:sym typeface="A"/>')
        attrs = ('kumimoji="0" lang="tr-TR" altLang="en-US" sz="2400" b="1" i="1" u="sng" strike="noStrike" kern="1200" cap="none" '
                 'spc="0" normalizeH="0" baseline="0" noProof="0" dirty="0" err="1" smtClean="0"')
        start = (f'<a:pPr marL="1" marR="0" lvl="1" indent="-1" algn="l" defTabSz="9" rtl="0" eaLnBrk="1" fontAlgn="auto" '
                 f'latinLnBrk="0" hangingPunct="1"><a:lnSpc><a:spcPct val="90000"/></a:lnSpc><a:spcBef><a:spcPts val="1"/></a:spcBef>'
                 f'<a:spcAft><a:spcPts val="0"/></a:spcAft><a:buClr>{colour}</a:buClr><a:buSzPct val="9"/><a:buFont typeface="A"/>'
                 f'<a:buChar char="-"/><a:tabLst><a:tab pos="1" algn="l"/></a:tabLst><a:defRPr sz="1">{fill}</a:defRPr></a:pPr>')
        look, end = f"<a:rPr {attrs}>{inner}</a:rPr>", f"<a:endParaRPr {attrs}>{inner}</a:endParaRPr>"
        for step, name, old, text in ((TITLE, S1, para(run("Plan", BOLD)), "New"), (BULLET, S1, para("Beta"), "Gamma"),
                                      (CELL, S2, para("c"), "x")):
            with self.subTest(step["op"]):
                before = Deck().swap(name, old, para(start, run("Be", look), run("ta", BOLD), end))
                self.says(MATCH, Deck().swap(name, old, para(start, run(text, look), end)), step, original=before)
                self.says(MISMATCH, Deck().swap(name, old, para(start, run(text, BOLD), end)), step, original=before)

    def binary(self, head: str = "", body: str = "") -> Deck:
        """Slide 1 in a member that the check of the zip does not take for XML."""
        deck = Deck()
        deck.plain["ppt/slides/slide1.bin"] = head + tree("sld", *ONE, body)
        deck.plain["ppt/slides/_rels/slide1.bin.rels"] = deck.plain.pop("ppt/slides/_rels/slide1.xml.rels")
        del deck.plain[S1]
        return deck

    @staticmethod
    def as_binary(deck: Deck) -> bytes:
        raw = deck.raw()
        with zipfile.ZipFile(io.BytesIO(raw)) as box:
            links = box.read("ppt/_rels/presentation.xml.rels").decode()
            kinds = box.read("[Content_Types].xml").decode()
        raw = rewrite(raw, "ppt/_rels/presentation.xml.rels", links.replace("slide1.xml", "slide1.bin"))
        return rewrite(raw, "[Content_Types].xml", kinds.replace(
            "<Default ", '<Default Extension="bin" ContentType="application/octet-stream"/><Default ', 1))

    def test_doctype_is_refused_wherever_xml_is_read(self) -> None:
        plain = self.as_binary(self.binary())
        self.says(MATCH, plain, original=plain)
        for head, body in (('<!DOCTYPE p:sld [<!ENTITY e "Alpha">]>', shape("", para(run("&e;")))),
                           ("<!DOCTYPE p:sld>", ""), ('<!DOCTYPE p:sld SYSTEM "x.dtd">', ""),
                           ('<?xml version="1.0"?>\n<!-- x --><!DOCTYPE p:sld []>', "")):
            with self.subTest(head):
                bad = self.as_binary(self.binary(head, body))
                self.says(pptx_verify.BAD_XML, bad, TITLE, original=bad)
                self.says(pptx_verify.BAD_XML, bad, TITLE, original=plain)
                self.says(MISMATCH, bad, original=plain)  # not read at all: the bytes differ

    def test_doctype_in_any_part_is_refused_without_the_gate(self) -> None:
        with mock.patch.object(pptx_verify.office_zip, "check", return_value="pptx"):
            for name in ("[Content_Types].xml", "ppt/presentation.xml", "ppt/_rels/presentation.xml.rels", S1):
                with self.subTest(name), zipfile.ZipFile(io.BytesIO(RAW)) as box:
                    bad = rewrite(RAW, name, "<!DOCTYPE x>" + box.read(name).decode())
                    self.says(pptx_verify.BAD_XML, bad)
                    self.says(pptx_verify.BAD_XML, RAW, original=bad)

    def test_long_namespace_is_refused_before_the_part_is_parsed(self) -> None:
        good, bad = "u" * 256, "u" * 257
        forms = ('<x xmlns:k="{}"/>', "<x xmlns:k='{}'/>", '<x xmlns="{}"/>', '<x\n\txmlns:k\r\n = \n"{}"/>',
                 '<x a="1" xmlns:\u00e9="{}"/>')
        for form in forms:
            for code in ("utf-8", "utf-16", "utf-16-le", "utf-16-be"):
                with self.subTest(form, code=code):
                    last, over = (form.format(uri).encode(code) for uri in (good, bad))
                    self.assertEqual(len(pptx_verify._Reader(last, [99]).top.kids), 1)
                    with mock.patch.object(pptx_verify.expat, "ParserCreate") as parser:
                        with self.assertRaisesRegex(pptx_verify._Stop, pptx_verify.BAD_XML):
                            pptx_verify._Reader(over, [99])
                    parser.assert_not_called()
        for uri in ("&#117;", "u&#x1F600;", "\u0436", "u" * 251 + "\U0001F600", "\u20ac"):  # would widen every name
            with self.subTest(uri[:6]), self.assertRaisesRegex(pptx_verify._Stop, pptx_verify.BAD_XML):
                pptx_verify._Reader(f"<x xmlns:k='{uri}'/>".encode("cp1252" if uri == "\u20ac" else "utf-8"), [99])
        plain, crafted = (self.as_binary(self.binary(body=f'<x xmlns:k="{uri}"/>')) for uri in (good, bad))
        self.says(MATCH, plain, TITLE, {**TITLE, "text": "Plan"}, original=plain)
        self.says(pptx_verify.BAD_XML, crafted, TITLE, original=crafted)

    def test_neg_a_declaration_behind_what_looks_like_one_is_refused(self) -> None:
        bad = '<x xmlns:k="\u00e9"/>'
        for before in ("", ' xmlnsVersion="\u00e9" ', "<!-- ' > <x -->", "<!-->-->", "<?a ' \" <x ?>", "<![CDATA[ <x a='>]]>", "it's ",
                       '<y a=">" b=\'"<\'/>', '<y a="&#233; xmlns:k=\'\u00e9\'"/>', "<y></y >"):
            for code in ("utf-8", "utf-16", "utf-16-le", "utf-16-be"):
                with self.subTest(before, code=code):
                    self.assertTrue(pptx_verify._has_bad_namespace(f"<t>{before}{bad}</t>".encode(code)))
                    self.assertTrue(pptx_verify._has_bad_namespace(f"<t a='>' {bad[3:-2]}>{before}</t>".encode(code)))
        for kind in ('<!DOCTYPE x [<!ENTITY a "<!--">]>', "<!DOCTYPE x>"):  # what one holds is not looked into
            self.assertTrue(pptx_verify._has_bad_namespace((kind + bad).encode()))

    def test_number_scan_does_not_hold_all_matches(self) -> None:
        bad = b' xmlns:k="&#233;"/>'
        for what, filler in (("values", b' a=""'), ("words", b" a")):
            for end, found in ((bad, True), (b" b='" + bad[:-2] + b"'/>", False)):
                with self.subTest(what, found=found):
                    blob = b"<x" + filler * 40_000 + end
                    tracemalloc.start()
                    try:
                        self.assertIs(pptx_verify._has_bad_namespace(blob), found)
                        peak = tracemalloc.get_traced_memory()[1]
                    finally:
                        tracemalloc.stop()
                    self.assertLess(peak, 4 * len(blob))  # a list of them all takes over six times the blob

    def test_xmlns_in_slide_text_is_text(self) -> None:
        looks = ('set xmlnsVersion="\u00e9" here', "a xmlns:k='\u0436' b", ' xmlns="' + "u" * 300 + '"')
        for look in looks:
            with self.subTest(look[:20]):
                deck = Deck().swap(S1, para("Alpha"), para(look))
                self.says(MATCH, deck.swap(S1, "Plan", "New"), TITLE, original=Deck().swap(S1, para("Alpha"), para(look)))
                self.says(MATCH, Deck().swap(S1, "Plan", look), {**TITLE, "text": look})
        for look in ("<!-- xmlns:k='\u00e9' -->", "<!-- xmlns:k='\u00e9'", "<?a xmlns:k='\u00e9' ?>", "<![CDATA[ xmlns:k='\u00e9' <]]>",
                     "<y a=\" xmlns:k='\u00e9'\"/>", '<y xmlnsX="\u00e9" x:xmlns="\u00e9"/>', '</y> xmlns:k="\u00e9"'):
            with self.subTest(look):
                self.assertFalse(pptx_verify._has_bad_namespace(f"<t>{look}</t>".encode()))

    def test_large_part_is_refused_before_it_is_parsed(self) -> None:
        with mock.patch.object(pptx_verify, "MAX_PART", 50):
            self.assertEqual(pptx_verify._Reader(b"<x>" + b" " * 43 + b"</x>", [99]).top.kids[0].tag, "x")
            with mock.patch.object(pptx_verify.expat, "ParserCreate") as parser:
                with self.assertRaisesRegex(pptx_verify._Stop, pptx_verify.BAD_XML):
                    pptx_verify._Reader(b"<x>" + b" " * 44 + b"</x>", [99])
            parser.assert_not_called()
        self.assertEqual(pptx_verify.MAX_PART, 8 * 1024 * 1024)
        for name in ("[Content_Types].xml", "ppt/presentation.xml", "ppt/_rels/presentation.xml.rels", S1):
            with self.subTest(name), zipfile.ZipFile(io.BytesIO(RAW)) as box:
                size = max(len(box.read(one)) for one in box.namelist())
                with mock.patch.object(pptx_verify, "MAX_PART", size):
                    self.says(MATCH, RAW, TITLE, {**TITLE, "text": "Plan"})
                    large = rewrite(RAW, name, box.read(name).decode() + " " * size)
                    self.says(pptx_verify.BAD_XML, large, TITLE, original=large)

    def test_names_of_a_tag_beyond_the_count_are_not_copied(self) -> None:
        reader = pptx_verify._Reader(b"<x/>", [9])
        reader.left[0] = 1
        with self.assertRaisesRegex(pptx_verify._Stop, pptx_verify.BAD_XML):
            reader.start("y", {"a": "", "b": ""})
        self.assertNotIn("a", reader.short)

    def test_depth_of_the_xml_is_limited(self) -> None:
        def deep(more: int) -> bytes:  # p:sld, p:cSld and p:spTree are open around it
            return self.as_binary(self.binary(body="<x>" * more + "</x>" * more))

        plain, last, over = (deep(more) for more in (0, pptx_verify.MAX_DEPTH - 3, pptx_verify.MAX_DEPTH - 2))
        self.says(MATCH, last, TITLE, {**TITLE, "text": "Plan"}, original=last)
        self.says(MISMATCH, last, TITLE, original=plain)
        self.says(pptx_verify.BAD_XML, over, TITLE, original=plain)
        self.says(pptx_verify.BAD_XML, over, TITLE, original=over)

    def test_all_that_is_kept_counts(self) -> None:
        for one in ("<x/>", "<!--x-->", "<?x y?>", '<x xmlns:q="u"/>', '<x q="1"/>', "<x>words</x>"):
            with self.subTest(one), mock.patch.object(pptx_verify, "MAX_NODES", 2000):
                few, many = (Deck().swap(S1, "<p:pic>", one * times + "<p:pic>") for times in (100, 2000))
                self.says(MISMATCH, few, original=RAW)
                self.says(MATCH, few, {**TITLE, "text": "Plan"}, original=few)
                self.says(pptx_verify.BAD_XML, many, original=RAW)
                self.says(pptx_verify.BAD_XML, RAW, TITLE, original=many)

    def test_one_count_holds_for_the_whole_deck(self) -> None:
        def spread(*names: str) -> Deck:
            deck = Deck()
            for name in names:
                deck.swap(name, "<p:spPr/>", "<p:spPr/>" + "<!--x-->" * 700)
            return deck

        steps = [{"op": "set_title", "slide": n, "text": "New"} for n in (1, 2, 3)]
        with mock.patch.object(pptx_verify, "MAX_NODES", 2000):
            for name in (S1, S2, S3):
                self.says(MISMATCH, RAW, *steps, original=spread(name))
            self.says(pptx_verify.BAD_XML, RAW, *steps, original=spread(S1, S2, S3))

    def test_border_of_the_count(self) -> None:
        blob = b'<x xmlns="u" a="1" b="2"><!--c--><?d e?><f/></x>'  # x, u, a, b, c, d, f
        self.assertEqual("x", pptx_verify._Reader(blob, [7]).top.kids[0].tag.split()[-1])
        with self.assertRaises(pptx_verify._Stop):
            pptx_verify._Reader(blob, [6])

    def test_words_in_a_row_of_the_types_are_refused(self) -> None:
        with zipfile.ZipFile(io.BytesIO(RAW)) as box:
            text = box.read("[Content_Types].xml").decode()
        png = '<Default Extension="png" ContentType="image/png"/>'
        self.assertIn(png, text)
        bad = rewrite(RAW, "[Content_Types].xml", text.replace(png, png[:-2] + ">words</Default>"))
        self.says(pptx_verify.NO_RESULT, bad)
        self.refused(pptx_verify.NO_ORIGINAL, original=bad)

    def test_namespace_on_the_replaced_run_is_refused(self) -> None:
        self.replaced('<a:r xmlns:n="urn:n"><a:t>Beta</a:t></a:r>')

    def test_two_texts_in_the_replaced_run_are_refused(self) -> None:
        self.replaced("<a:r><a:t>Be</a:t><a:t>ta</a:t></a:r>")

    def refused(self, reason: str, *steps: object, original: object = RAW) -> None:
        self.assertEqual(Refused(reason), compare_decks(original, list(steps), RAW), str(steps)[:80])

    def test_unreadable_result_is_not_checked(self) -> None:
        for raw in (b"", b"no zip", RAW[:-40], None, "text", bytearray(RAW)):
            self.assertEqual(Refused(pptx_verify.NO_RESULT), compare_decks(RAW, [], raw))
            self.assertEqual(Refused(pptx_verify.NO_ORIGINAL), compare_decks(raw, [], RAW))
        self.says(pptx_verify.NO_RESULT, Deck().swap(S1, "</p:sld>", ""))
        self.says(pptx_verify.NO_RESULT, rewrite(RAW, "ppt/slideLayouts/slideLayout1.xml", None))

    def test_what_the_gate_refuses_is_not_checked(self) -> None:
        with mock.patch.object(pptx_verify.office_zip, "check", return_value=pptx_verify.office_zip.Refused("x")):
            self.says(pptx_verify.NO_ORIGINAL, RAW)

    def test_steps_of_another_form_are_refused(self) -> None:
        class Text(str):
            pass
        bad: list[object] = [
            None, "set_title", {}, {"op": "erase", "slide": 1}, {"op": ["set_title"]}, {"op": "delete_slide"},
            {"op": "delete_slide", "slide": 1, "x": 1}, {"op": "delete_slide", "slide": 0}, {"op": "delete_slide", "slide": True},
            {"op": "delete_slide", "slide": 1.0}, {"op": "delete_slide", "slide": "1"}, {**TITLE, "text": None},
            {**TITLE, "text": Text("x")}, {**BULLET, "bullet": 2}, {**ADD, "after": -1}, {**ADD, "bullets": "one"},
            {**ADD, "bullets": [1]}, {**ADD, "bullets": ("one",)}]
        for step in bad:
            with self.subTest(str(step)[:60]):
                self.refused(pptx_verify.BAD_STEPS, step)
        for steps in (None, {}, "", iter([]), {"op": "delete_slide", "slide": 1}):
            self.assertEqual(Refused(pptx_verify.BAD_STEPS), compare_decks(RAW, steps, RAW))

    def test_the_form_is_refused_before_any_file_is_read(self) -> None:
        for step in (None, {}, {"op": ["set_title"]}, {"op": "erase"}, {**ADD, "bullets": [1]}):
            with self.subTest(str(step)[:60]), self.assertRaises(pptx_verify._Stop):
                pptx_verify._plan([step])

    def test_text_that_xml_cannot_hold_is_refused(self) -> None:
        for text in ("a\0", "\x0b", "\ud800", "\ufffe", "\uffff"):
            self.refused(pptx_verify.BAD_STEPS, {**TITLE, "text": text})
            self.refused(pptx_verify.BAD_STEPS, {**ADD, "bullets": [text]})

    def test_only_a_cell_may_be_emptied(self) -> None:
        for step in ({**TITLE, "text": ""}, {**BULLET, "text": ""}, {**BULLET, "bullet": ""}, {**ADD, "title": ""},
                     {**ADD, "bullets": ["one", ""]}):
            self.refused(pptx_verify.BAD_STEPS, step)
        self.says(MATCH, Deck().swap(S2, ">c<", "><"), {**CELL, "text": ""})
        self.says(MATCH, Deck().swap(S1, ">Beta<", "> <"), {**BULLET, "text": " "})

    def test_the_former_steps_are_refused(self) -> None:
        for step in ({"op": "title", "slide": 1, "text": "New"}, {"op": "bullet", "slide": 1, "bullet": 2, "text": "x"},
                     {"op": "cell", "slide": 2, "table": 1, "row": 2, "col": 1, "text": "x"}, {"op": "delete", "slide": 1},
                     {"op": "add", "after": 1, "title": "Fresh", "bullets": ["one"]}, {"op": "move", "slide": 1, "to": 2},
                     {"op": "set_cell", "slide": 2, "table": 1, "row": 2, "col": 1, "text": "x"}):
            with self.subTest(str(step)):
                self.refused(pptx_verify.BAD_STEPS, step)

    def test_caps(self) -> None:
        for name, cap, steps in (("MAX_STEPS", 1, [TITLE, TITLE]), ("MAX_TEXT", 2, [TITLE]), ("MAX_BULLETS", 1, [ADD]),
                                 ("MAX_TOTAL", 5, [TITLE, TITLE]), ("MAX_LINES", 2, [ADD])):
            with self.subTest(name), mock.patch.object(pptx_verify, name, cap):
                self.refused(pptx_verify.BAD_STEPS, *steps)
            with self.subTest(name), mock.patch.object(pptx_verify, name, cap + 1):
                self.assertEqual(MISMATCH, compare_decks(RAW, steps, RAW))

    def test_the_only_slide_cannot_be_deleted(self) -> None:
        one, none = Deck().drop(2).drop(1), Deck().drop(2).drop(1).drop(0)
        self.says(pptx_verify.NO_TARGET, none, {"op": "delete_slide", "slide": 1}, original=one)

    def test_place_that_is_not_there_is_refused(self) -> None:
        for step in ({**TITLE, "slide": 4}, {**CELL, "table": 2}, {**CELL, "row": 3}, {**CELL, "column": 3},
                     {**CELL, "slide": 1}, {**ADD, "after": 4}, {"op": "delete_slide", "slide": 4}, {"op": "move_slide", "slide": 1, "to": 4},
                     {"op": "move_slide", "slide": 4, "to": 1}):
            with self.subTest(str(step)):
                self.refused(pptx_verify.NO_TARGET, step)

    def test_table_in_a_group_or_slide_without_shapes_is_refused(self) -> None:
        start, end = "<p:graphicFrame>", "</p:graphicFrame>"
        self.refused(pptx_verify.NO_TARGET, CELL,
                     original=Deck().swap(S2, start, "<p:grpSp>" + start).swap(S2, end, end + "</p:grpSp>").raw())
        bare = Deck()
        bare.plain[S1] = f"<p:sld {NS}><p:cSld/></p:sld>"
        self.refused(pptx_verify.NO_TARGET, TITLE, original=bare.raw())

    def test_merged_cell_is_refused(self) -> None:
        self.refused(pptx_verify.NO_TARGET, {**CELL, "column": 2})
        for more in ('vMerge="1"', 'hMerge="true"', 'gridSpan="2"', 'rowSpan="2"'):
            with self.subTest(more):
                self.refused(pptx_verify.NO_TARGET, {**CELL, "column": 2}, original=Deck().swap(S2, 'hMerge="1"', more).raw())
        old, new = (Deck().swap(S2, 'hMerge="1"', 'hMerge="0" gridSpan="1"').swap(S2, ">d<", t) for t in (">d<", ">x<"))
        self.says(MATCH, new, {**CELL, "column": 2}, original=old)
        self.refused(pptx_verify.NO_TARGET, CELL, original=Deck().swap(S2, cell("c"), "<a:tc/>").raw())

    def test_slide_without_title_or_paragraph_is_refused(self) -> None:
        self.refused(pptx_verify.NO_TARGET, TITLE, original=Deck().swap(S1, ONE[0], "").raw())
        self.refused(pptx_verify.NO_TARGET, TITLE, original=Deck().swap(S1, ONE[0], shape('type="title"')).raw())

    def test_text_that_is_not_there_once_is_refused(self) -> None:
        for text in ("Gone", "beta", "Bet", "Beta ", "2"):
            self.refused(pptx_verify.NO_BULLET, {**BULLET, "bullet": text})
        for twice in (Deck().swap(S1, para("Alpha"), para("Beta")), Deck().swap(S1, "</p:spTree>", shape("", para("Beta")) + "</p:spTree>"),
                      Deck().swap(S1, "Plan", "Beta")):
            self.refused(pptx_verify.NO_BULLET, BULLET, original=twice.raw())
        # the moment of the step counts
        self.refused(pptx_verify.NO_BULLET, {**BULLET, "text": "Alpha"}, {**BULLET, "bullet": "Alpha"})
        self.refused(pptx_verify.NO_BULLET, BULLET, BULLET)

    def test_field_in_the_replaced_text_is_refused(self) -> None:
        fld = '<a:fld id="{1}" type="slidenum"><a:t>3</a:t></a:fld>'
        self.refused(pptx_verify.NO_TARGET, {**BULLET, "bullet": "3"}, original=Deck().swap(S1, para("Beta"), para(fld)).raw())
        self.refused(pptx_verify.NO_TARGET, TITLE, original=Deck().swap(S1, para(run("Plan", BOLD)), para(fld)).raw())

    def replaced(self, *parts: str) -> None:
        """A title, a bullet and a cell of these parts are not replaced, though the result shows just the new text."""
        odd = para(*parts)
        for step, name, old, text in ((TITLE, S1, para(run("Plan", BOLD)), "New"), (BULLET, S1, para("Beta"), "Gamma"),
                                      (CELL, S2, para("c"), "x")):
            with self.subTest(step["op"], odd=odd):
                self.says(pptx_verify.NO_TARGET, Deck().swap(name, old, para(text)), step, original=Deck().swap(name, old, odd))

    def test_link_in_the_replaced_text_is_refused(self) -> None:
        jump = '<a:{} r:id="{}" action="ppaction://hlink{}"/>'
        for tag in ("hlinkClick", "hlinkMouseOver"):
            for link in (jump.format(tag, "", "showjump?jump=nextslide"), jump.format(tag, "rId7", "sldjump")):
                look = f"<a:rPr>{link}</a:rPr>"
                self.replaced("Be", run("ta", look))                             # a later run
                self.replaced(run("Be", look), "ta")
                self.replaced(run("Beta", look))
                self.replaced("Beta", run("", look))                             # a run without text
                self.replaced(f"<a:pPr><a:defRPr>{link}</a:defRPr></a:pPr>", "Beta")
                self.replaced(f"<a:pPr>{link}</a:pPr>", "Beta")
                self.replaced("Beta", f"<a:endParaRPr>{link}</a:endParaRPr>")
                self.replaced("Be", run("ta", f"<a:rPr><a:ln><a:solidFill>{link}</a:solidFill></a:ln></a:rPr>"))

    def test_link_on_a_line_break_is_refused(self) -> None:
        link = '<a:br><a:rPr><a:{} r:id="" action="ppaction://hlinkshowjump?jump=nextslide"/></a:rPr></a:br>'
        for tag in ("hlinkClick", "hlinkMouseOver"):
            odd = para("Be", link.format(tag), "ta")
            for step, name, old, text in ((TITLE, S1, para(run("Plan", BOLD)), "New"), (CELL, S2, para("c"), "x"),
                                          ({**BULLET, "bullet": "Be\nta"}, S1, para("Beta"), "Gamma")):
                with self.subTest(step["op"], tag=tag):
                    self.says(pptx_verify.NO_TARGET, Deck().swap(name, old, para(text)), step,
                              original=Deck().swap(name, old, odd))

    def test_anything_unknown_in_the_replaced_text_is_refused(self) -> None:
        for inner in ("<a:extLst><a:ext uri='x'/></a:extLst>", "<a:blipFill><a:blip r:embed='rId2'/></a:blipFill>",
                      "<a:solidFill><a:srgbClr val='FF0000'><a:x/></a:srgbClr></a:solidFill>", "<p:latin typeface='A'/>",
                      "<a:latin typeface='A' x='1'/>", "<!--x-->", "<?x y?>", "<x:hlinkClick xmlns:x='urn:x'/>", "<a:rPr/>"):
            self.replaced("Be", run("ta", f"<a:rPr>{inner}</a:rPr>"))
            self.replaced(f"<a:pPr><a:defRPr>{inner}</a:defRPr></a:pPr>", "Beta")
            self.replaced("Beta", f"<a:endParaRPr>{inner}</a:endParaRPr>")
        for attr in ('x="1"', 'bmk="b"', 'r:id="rId2"', 'xml:lang="en"'):
            self.replaced("Be", run("ta", f"<a:rPr {attr}/>"))
            self.replaced(f"<a:pPr {attr}/>", "Beta")
            self.replaced("Beta", f"<a:endParaRPr {attr}/>")
        dot = "<a:buBlip><a:blip r:embed='rId2'/></a:buBlip>"  # kept only where the edit leaves it: KeptFormatTests
        self.replaced(f"<a:pPr><a:defRPr>{dot}</a:defRPr></a:pPr>", "Beta")
        self.replaced(f"<a:pPr><a:buFont typeface='A'>{dot}</a:buFont></a:pPr>", "Beta")
        self.replaced(run("Beta", f"<a:rPr>{dot}</a:rPr>"))
        for look in ("<a:rPr bmk='b'/>", "<a:rPr><a:extLst/></a:rPr>"):
            odd = para("Be", f"<a:br>{look}</a:br>", "ta")
            for step, name, old, text in ((TITLE, S1, para(run("Plan", BOLD)), "New"), (CELL, S2, para("c"), "x"),
                                          ({**BULLET, "bullet": "Be\nta"}, S1, para("Beta"), "Gamma")):
                with self.subTest(step["op"], look=look):
                    self.says(pptx_verify.NO_TARGET, Deck().swap(name, old, para(text)), step,
                              original=Deck().swap(name, old, odd))

    def test_fill_overlay_in_the_replaced_text_is_refused(self) -> None:
        fill = '<a:fillOverlay blend="over"><a:solidFill><a:srgbClr val="FF0000"/></a:solidFill></a:fillOverlay>'
        for inner in (f"<a:effectLst>{fill}</a:effectLst>", fill):
            self.replaced(run("Beta", f"<a:rPr>{inner}</a:rPr>"))
            self.replaced("Be", run("ta", f"<a:rPr>{inner}</a:rPr>"))
            self.replaced(f"<a:pPr><a:defRPr>{inner}</a:defRPr></a:pPr>", "Beta")
            self.replaced("Beta", f"<a:endParaRPr>{inner}</a:endParaRPr>")
            with self.subTest("in another paragraph it stays", inner=inner):
                old = Deck().swap(S1, run("Alpha"), run("Alpha", f"<a:rPr>{inner}</a:rPr>"))
                new = Deck().swap(S1, run("Alpha"), run("Alpha", f"<a:rPr>{inner}</a:rPr>"))
                self.says(MATCH, new.swap(S1, "Beta", "Gamma"), BULLET, original=old)
                self.says(MISMATCH, Deck().swap(S1, "Beta", "Gamma"), BULLET, original=old)

    def test_loose_text_in_a_format_is_refused(self) -> None:
        for inner in ("loose", '<a:latin typeface="A">x</a:latin>'):
            for odd in (para("Be", run("ta", f"<a:rPr>{inner}</a:rPr>")), para("Beta", f"<a:endParaRPr>{inner}</a:endParaRPr>")):
                with self.subTest(odd=odd):
                    self.refused(pptx_verify.NO_TARGET, CELL, original=Deck().swap(S2, para("c"), odd).raw())

    def test_attribute_on_the_replaced_paragraph_is_refused(self) -> None:
        odd = '<a:p x="1">' + run("Beta") + "</a:p>"
        self.refused(pptx_verify.NO_TARGET, BULLET, original=Deck().swap(S1, para("Beta"), odd).raw())

    def test_link_in_another_paragraph_stays(self) -> None:
        link = para(run("Alpha", '<a:rPr><a:hlinkClick r:id="" action="ppaction://hlinkshowjump?jump=nextslide"/></a:rPr>'))
        old, new, lost = (Deck().swap(S1, "Beta", text) for text in ("Beta", "Gamma", "Gamma"))
        for deck in (old, new):
            deck.swap(S1, para("Alpha"), link)
        self.says(MATCH, new, BULLET, original=old)
        self.says(MISMATCH, lost, BULLET, original=old)

    def test_loose_text_in_the_replaced_paragraph_is_refused(self) -> None:
        for step, name, old in ((TITLE, S1, para(run("Plan", BOLD))), (BULLET, S1, para("Beta")), (CELL, S2, para("c"))):
            with self.subTest(step["op"]):
                self.says(pptx_verify.NO_TARGET, RAW, step, original=Deck().swap(name, old, "<a:p>Beta</a:p>"))

    def test_loose_text_between_the_replaced_runs_is_refused(self) -> None:
        deck = Deck().swap(S1, run("Beta"), run("Be") + "loose" + run("ta"))
        self.says(pptx_verify.NO_TARGET, RAW, {**BULLET, "bullet": "Belooseta"}, original=deck)
        self.says(pptx_verify.NO_TARGET, RAW, BULLET, original=deck)
        deck = Deck().swap(S1, run("Plan", BOLD), run("Pl", BOLD) + "loose" + run("an", BOLD))
        self.says(pptx_verify.NO_TARGET, RAW, TITLE, original=deck)

    def test_bullet_beside_text_that_is_not_in_a_run_field_or_break_is_refused(self) -> None:
        ext = '<a:extLst><a:ext uri="u">{}</a:ext></a:extLst>'
        forms = {
            "format of a run": run("Beta", f"<a:rPr>{ext.format('<x>note</x>')}</a:rPr>"),
            "text element there": run("Beta", f"<a:rPr>{ext.format('<a:t>note</a:t>')}</a:rPr>"),
            "format of the paragraph": f"<a:pPr>{ext.format('note')}</a:pPr>" + run("Beta"),
            "format of the end": run("Beta") + f"<a:endParaRPr>{ext.format('<x>note</x>')}</a:endParaRPr>",
            "format of a field": f'<a:fld id="1" type="x"><a:rPr>{ext.format("note")}</a:rPr><a:t>Beta</a:t></a:fld>',
            "choice": run("Be") + f"<mc:AlternateContent {MC}><mc:Choice>{run('ta')}</mc:Choice></mc:AlternateContent>",
            "unknown element": run("Beta") + "<x>note</x>",
            "loose": run("Beta") + "note",
            "loose in a run": "<a:r>note<a:t>Beta</a:t></a:r>",
            "text without a run": run("Be") + "<a:t>ta</a:t>",
            "break in a run": "<a:r><a:t>Beta</a:t><a:br/></a:r>",
            "text in a break": run("Beta") + "<a:br>note</a:br>",
        }
        for name, words in forms.items():
            with self.subTest(name):
                old = Deck().swap(S1, para("Alpha"), f"<a:p>{words}</a:p>")
                new = Deck().swap(S1, para("Alpha"), f"<a:p>{words}</a:p>").swap(S1, para("Beta"), para("Gamma"))
                self.says(pptx_verify.NO_TARGET, new, BULLET, original=old)

    def test_bullet_beside_empty_extension_data_is_found(self) -> None:
        words = '<a:p><a:r><a:rPr><a:extLst>\n<a:ext uri="u"><x v="Beta"/><a:t/></a:ext></a:extLst></a:rPr><a:t>One</a:t></a:r></a:p>'
        old, new = (Deck().swap(S1, para("Alpha"), words).swap(S1, para("Beta"), para(text)) for text in ("Beta", "Gamma"))
        self.says(MATCH, new, BULLET, original=old)

    def test_paragraph_format_that_is_not_first_is_refused(self) -> None:
        self.replaced("Beta", '<a:pPr lvl="1"/>')
        self.replaced("<a:pPr/>", '<a:pPr lvl="1"/>', "Beta")

    def test_end_format_that_is_not_last_is_refused(self) -> None:
        self.replaced('<a:endParaRPr lang="en"/>', "Beta")
        self.replaced("Beta", '<a:endParaRPr lang="en"/>', "<a:endParaRPr/>")

    def test_deleted_slide_with_a_link_to_it_is_refused(self) -> None:
        deck = Deck()
        deck.plain["ppt/slides/_rels/slide3.xml.rels"] = rels(
            ("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml"), ("rId5", "slide", "slide2.xml"))
        after = Deck()
        after.plain |= deck.plain
        del after.rows[1]
        self.says(pptx_verify.NO_TARGET, after, {"op": "delete_slide", "slide": 2}, original=deck)

    def test_sections_and_custom_shows_are_refused(self) -> None:
        for tag in ("p:custShowLst", 'x:sectionLst xmlns:x="urn:x"'):
            deck = Deck()
            deck.extra = f"<p:extLst><{tag}/></p:extLst>"
            for step in (ADD, {"op": "delete_slide", "slide": 2}, {"op": "move_slide", "slide": 1, "to": 2}):
                self.refused(pptx_verify.SECTIONS, step, original=deck.raw())
            self.says(MATCH, deck, original=deck)

    def test_element_inside_a_text_fails(self) -> None:
        split = Deck().swap(S1, "Alpha", "Al<!--x-->pha").raw()
        self.says(MISMATCH, split)
        self.refused(pptx_verify.NO_TARGET, BULLET, original=split)
        old, new = (Deck().swap(S1, "Alpha", "<a:x/>" + blank) for blank in (" ", ""))
        self.says(MISMATCH, new, original=old)  # blank text beside an element counts here

    def test_text_in_a_text_is_refused(self) -> None:
        nested = Deck().swap(S1, para("Alpha"), para("Alpha", para("inner"))).raw()
        self.refused(pptx_verify.NO_TARGET, BULLET, original=nested)

    def test_content_type_row_twice_is_refused(self) -> None:
        with zipfile.ZipFile(io.BytesIO(RAW)) as box:
            rows = box.read("[Content_Types].xml").decode()
        png = '<Default Extension="png" ContentType="image/png"/>'
        self.assertIn(png, rows)
        twice = rewrite(RAW, "[Content_Types].xml", rows.replace(png, png * 2))
        self.refused(pptx_verify.NO_ORIGINAL, original=twice)
        with mock.patch.object(pptx_verify.office_zip, "check", return_value="pptx"):  # the own guard, alone
            self.refused(pptx_verify.NO_ORIGINAL, original=twice)

    def test_one_slide_or_id_twice_is_refused(self) -> None:
        rows = Deck().rows
        for row in ((256, "rId14", "slide3"), (258, "rId14", "slide1"), (258, "rId11", "slide3")):
            deck = Deck()
            deck.rows = [*rows[:2], row]
            self.says(pptx_verify.NO_RESULT, deck)
        twice = rels(("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml"), ("rId1", "image", "../media/image1.png"))
        deck = Deck()
        deck.plain["ppt/slides/_rels/slide1.xml.rels"] = twice
        self.says(pptx_verify.NO_RESULT, deck)

    def test_foreign_row_in_the_slide_list_is_refused(self) -> None:
        with zipfile.ZipFile(io.BytesIO(RAW)) as box:
            show = box.read("ppt/presentation.xml").decode()
        self.says(pptx_verify.NO_RESULT, rewrite(RAW, "ppt/presentation.xml", show.replace("<p:sldId ", "<p:x ", 1)))

    def test_slide_list_with_an_extra_fails(self) -> None:
        with zipfile.ZipFile(io.BytesIO(RAW)) as box:
            show = box.read("ppt/presentation.xml").decode()
        for new in ('<p:sldIdLst x="1">', "<p:sldIdLst>junk"):
            with self.subTest(new):
                self.says(MISMATCH, rewrite(RAW, "ppt/presentation.xml", show.replace("<p:sldIdLst>", new)))

    def test_slide_link_of_another_type_is_refused(self) -> None:
        name = "ppt/_rels/presentation.xml.rels"
        raw = Deck().new(1, *FRESH).raw()
        for deck, steps, target in ((RAW, [], "slide1"), (raw, [ADD], "slide9")):
            with zipfile.ZipFile(io.BytesIO(deck)) as box:
                links = box.read(name).decode()
            for new in (f'/notesSlide" Target="slides/{target}.xml"', f'/image" Target="slides/{target}.xml"',
                        f'/Slide" Target="slides/{target}.xml"', f'/slide/x" Target="slides/{target}.xml"',
                        f'/slide" Target="slides/{target}.xml#x"'):
                with self.subTest(new):
                    row = f'/slide" Target="slides/{target}.xml"'
                    self.assertIn(row, links)
                    odd = rewrite(deck, name, links.replace(row, new))
                    self.says(pptx_verify.NO_RESULT, odd, *steps)
                    self.says(pptx_verify.NO_ORIGINAL, RAW, original=odd)

    def test_odd_run_is_not_replaced(self) -> None:
        old = Deck().swap(S1, run("Alpha"), '<a:r x="1"><a:t>Alpha</a:t></a:r>')
        self.refused(pptx_verify.NO_TARGET, {**BULLET, "bullet": "Alpha"}, original=old.raw())
        new = Deck().swap(S1, run("Alpha"), '<a:r x="1"><a:t>Alpha</a:t></a:r>').swap(S1, "Beta", "Gamma")
        self.says(MATCH, new, BULLET, original=old)

    def test_field_in_another_bullet_stays(self) -> None:
        old = Deck().swap(S1, run("Alpha"), '<a:fld id="{1}" type="datetime"><a:t>Alpha</a:t></a:fld>')
        new = Deck().swap(S1, run("Alpha"), '<a:fld id="{1}" type="datetime"><a:t>Alpha</a:t></a:fld>')
        self.says(MATCH, new.swap(S1, "Beta", "Gamma"), BULLET, original=old)


class PrefixTests(Case):
    def deck(self, uri: str, attrs: str = 'mc:Ignorable="n"', prefix: str = "n") -> Deck:
        return Deck().swap(S1, "<p:sld ", f'<p:sld {MC} xmlns:{prefix}="{uri}" {attrs} ')

    def test_a_prefix_and_its_namespace_are_compared(self) -> None:
        self.says(MISMATCH, self.deck("urn:1", 'mc:Ignorable="k"', "k"), original=self.deck("urn:1"))
        self.says(MISMATCH, self.deck("urn:2"), original=self.deck("urn:1"))
        choice = '<mc:Choice {} xmlns:{}="{}" Requires="{}"/><p:pic>'
        one, same, other = (Deck().swap(S1, "<p:pic>", choice.format(MC, p, u, p)) for p, u in (
            ("n", "urn:1"), ("k", "urn:1"), ("n", "urn:2")))
        self.says(MISMATCH, same, original=one)
        self.says(MISMATCH, other, original=one)
        xsi = 'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:type="{}:t"'
        self.says(MISMATCH, self.deck("urn:2", xsi.format("n")), original=self.deck("urn:1", xsi.format("n")))

    def test_two_prefixes_of_one_namespace_are_told_apart(self) -> None:
        both = '<p:x xmlns:k="urn:1" xmlns:n="urn:1">{}</p:x><p:pic>'
        for one, other in (("<k:y/>", "<n:y/>"), ('<p:y k:a="1"/>', '<p:y n:a="1"/>'),
                           ('<k:v n:v="1"/>', '<n:v k:v="1"/>'), ('<n:v k:v="1"/>', '<k:v n:v="1"/>'),
                           ('<k:v n:a="1" k:b="1"/>', '<n:v k:a="1" k:b="1"/>'),
                           ('<p:y k:a="1" n:b="1"/>', '<p:y n:a="1" k:b="1"/>')):
            old, new = (Deck().swap(S1, "<p:pic>", both.format(kid)) for kid in (one, other))
            self.says(MATCH, old, original=old)
            self.says(MISMATCH, new, original=old)
        old, new = (Deck().swap(S1, "<p:pic>", both.format(kid)) for kid in (
            '<k:v n:v="1" k:a="2"/>', '<k:v k:a="2" n:v="1"/>'))
        self.says(MATCH, new, original=old)  # the order of attributes says nothing
        # behind the element with the two there is one again
        after = Deck().swap(S1, "<p:pic>", both.format("") + "<p:z/>")
        self.says(MATCH, after, original=after)
        # the second prefix of the texts ends with its element, so a written run needs none told
        name = f'<p:x xmlns:k="{pptx_verify._A.strip()}"/><p:sp>'
        self.says(MATCH, Deck().swap(S1, "<p:sp>", name).swap(S1, "Beta", "Gamma"), BULLET,
                  original=Deck().swap(S1, "<p:sp>", name))
        # an inner element takes one of the two away and gives it back
        inner = '<p:x xmlns:k="urn:1" xmlns:n="urn:1"><p:y xmlns:k="urn:2"/>{}</p:x><p:pic>'
        old, new = (Deck().swap(S1, "<p:pic>", inner.format(kid)) for kid in ("<k:y/>", "<n:y/>"))
        self.says(MISMATCH, new, original=old)

    def test_requires_of_another_element_is_plain_text(self) -> None:
        self.says(MISMATCH, Deck().swap(S1, "<p:pic>", '<p:x Requires="zz"/><p:pic>'))
        self.says(MISMATCH, Deck().swap(S1, "<p:pic>", f'<mc:Choice {MC} other="zz"/><p:pic>'))
        self.says(MISMATCH, self.deck("http://www.w3.org/2001/XMLSchema-instance", 'n:type="zz"'))

    def test_unknown_prefix_fails(self) -> None:
        self.says(MISMATCH, self.deck("urn:1", 'mc:Ignorable="zz"'))
        ended = f'<p:x xmlns:zz="urn:1"/><mc:Choice {MC} Requires="zz"/><p:pic>'
        self.says(MISMATCH, Deck().swap(S1, "<p:pic>", ended))

    def test_a_type_without_a_prefix_is_of_the_default_namespace(self) -> None:
        one, two = (Deck().swap(S1, "<p:pic>", f'<x xmlns="{uri}" xmlns:i="http://www.w3.org/2001/XMLSchema-instance" '
                                               'i:type="T"/><p:pic>') for uri in ("urn:one", "urn:two"))
        self.says(MATCH, one, original=one)
        self.says(MISMATCH, two, original=one)
        # the element names stay the same, only what the bare value means is another
        one, two = (Deck().swap(S1, "<p:sld ", f'<p:sld xmlns="{uri}" xmlns:i="http://www.w3.org/2001/XMLSchema-instance" '
                                               'i:type="T" ') for uri in ("urn:one", "urn:two"))
        self.says(MISMATCH, two, original=one)

    def test_default_namespace_taken_away(self) -> None:
        old, new, other = (Deck().swap(S1, "<p:pic>", f'<x xmlns="urn:1"><y xmlns="{uri}" {attrs}/></x><p:pic>')
                           for uri, attrs in (("", 'a="1" b="2"'), ("", 'b="2" a="1"'), ("urn:1", 'a="1" b="2"')))
        self.says(MATCH, new, original=old)
        self.says(MISMATCH, other, original=old)

    def test_namespace_caps(self) -> None:
        self.says(MISMATCH, self.deck("u" * 256))
        self.says(pptx_verify.BAD_XML, self.deck("u" * 257))


class EmptyRunTests(Case):
    """A run without words still holds a format, and that is compared like any other."""

    JUNK = ("<a:rPr><a:junk>other words</a:junk></a:rPr>", '<a:rPr x="other words"/>', "<a:rPr>other words</a:rPr>",
            '<a:rPr><a:hlinkClick r:id="rId99"/></a:rPr>', "<a:rPr><!--other words--></a:rPr>", "<a:rPr><?other words?></a:rPr>",
            '<a:rPr lang="tr-TR"/>', "<a:rPr><a:latin typeface=\"other words\"/></a:rPr>", '<a:rPr xmlns:n="urn:n" n:x="1"/>')

    def test_what_an_empty_run_holds_is_compared(self) -> None:
        layout = "ppt/slideLayouts/slideLayout1.xml"
        for junk in self.JUNK:
            end = run("", junk) + "</a:p>"
            with self.subTest(junk):
                for name in (S1, S2, S3, layout):  # a title each
                    self.says(MISMATCH, Deck().swap(name, "</a:p>", end))
                    self.says(MISMATCH, RAW, original=Deck().swap(name, "</a:p>", end))
                self.says(MISMATCH, Deck().swap(S1, "Plan", "New").swap(S1, "</a:p>", end), TITLE)
                self.says(MISMATCH, Deck().swap(S2, ">c<", ">x<").swap(S2, f"{run('a')}</a:p>", run("a") + end), CELL)
                self.says(MISMATCH, Deck().new(1, *FRESH).swap("ppt/slides/slide9.xml", "</a:p>", end), ADD)
                self.says(MISMATCH, Deck().new(1, *FRESH).swap("ppt/slides/slide9.xml", "<a:p>", "<a:p>" + run("", junk)), ADD)
                same = Deck().swap(S1, "</a:p>", end)
                self.says(MATCH, same, original=same)

    def test_empty_run_with_an_extra_is_compared(self) -> None:
        for one in ('<a:r x="1"><a:t/></a:r>', "<a:r>words<a:t/></a:r>", '<a:r><a:t x="1"/></a:r>', "<a:r><a:junk/><a:t/></a:r>",
                    '<a:r><a:rPr b="1"/><a:rPr/><a:t/></a:r>', "<a:r/>"):
            with self.subTest(one):
                self.says(MISMATCH, Deck().swap(S1, run("Alpha"), run("Alpha") + one))


class EditorStepTests(Case):
    def test_all_steps_together(self) -> None:
        steps = [{"op": "set_title", "slide": 1, "text": "Yeni Ba\u015fl\u0131k"},
                 {"op": "set_bullet", "slide": 1, "bullet": "Beta", "text": "De\u011fi\u015fen madde"},
                 {"op": "set_cell", "slide": 2, "table": 1, "row": 1, "column": 2, "text": "yeni"},
                 {"op": "add_slide", "after": 2, "title": "Sonu\u00e7", "bullets": ["Bedel 1.300.000 TL", "Bitti"]},
                 {"op": "delete_slide", "slide": 4}, {"op": "move_slide", "slide": 3, "to": 1}]
        deck = Deck().swap(S1, "Plan", "Yeni Ba\u015fl\u0131k").swap(S1, "Beta", "De\u011fi\u015fen madde").swap(S2, ">b<", ">yeni<")
        deck.drop(2).new(0, *fresh("Sonu\u00e7", para("Bedel 1.300.000 TL"), para("Bitti")))
        self.says(MATCH, deck, *steps)
        self.says(MISMATCH, RAW, *steps)
        for n in range(len(steps)):
            with self.subTest(left_out=steps[n]["op"]):
                got = compare_decks(RAW, steps[:n] + steps[n + 1:], deck.raw())
                self.assertNotEqual(MATCH, got)

    def saved(self, deck: Deck) -> Deck:
        """The deck with the names the library gives on save: slide1, slide2 ... in list order, every old id kept."""
        parts = [[deck.plain.pop(f"ppt/slides/{end}") for end in (f"{name}.xml", f"_rels/{name}.xml.rels")]
                 for _, _, name in deck.rows]
        for n, (slide, links) in enumerate(parts, 1):
            deck.plain[f"ppt/slides/slide{n}.xml"], deck.plain[f"ppt/slides/_rels/slide{n}.xml.rels"] = slide, links
        deck.rows = [((259, "rId14") if name == "slide9" else (number, link)) + (f"slide{n}",)
                     for n, (number, link, name) in enumerate(deck.rows, 1)]
        return deck

    def test_each_of_the_six_steps_alone_matches_as_the_library_saves_it(self) -> None:
        moved = Deck()
        moved.rows = [moved.rows[1], moved.rows[2], moved.rows[0]]
        pairs = [(TITLE, Deck().swap(S1, "Plan", "New")), (BULLET, Deck().swap(S1, "Beta", "Gamma")),
                 (CELL, Deck().swap(S2, ">c<", ">x<")), (ADD, Deck().new(1, *FRESH)),
                 ({"op": "delete_slide", "slide": 2}, Deck().drop(1)), ({"op": "move_slide", "slide": 1, "to": 3}, moved)]
        results = [self.saved(deck).raw() for _, deck in pairs]
        for n, (step, _) in enumerate(pairs):
            for m, result in enumerate([*results, RAW]):
                with self.subTest(step["op"], result=m):
                    self.says(MATCH if n == m else MISMATCH, result, step)

    def test_the_six_steps_together_match_as_the_library_saves_them(self) -> None:
        steps = [TITLE, BULLET, CELL, ADD, {"op": "delete_slide", "slide": 4}, {"op": "move_slide", "slide": 3, "to": 1}]
        deck = Deck().swap(S1, "Plan", "New").swap(S1, "Beta", "Gamma").swap(S2, ">c<", ">x<").drop(2).new(1, *FRESH)
        deck.rows.insert(0, deck.rows.pop(2))
        self.says(MATCH, self.saved(deck), *steps)
        self.assertEqual([(257, "rId12", "slide1"), (256, "rId11", "slide2"), (259, "rId14", "slide3")], deck.rows)
        for n in range(len(steps)):
            with self.subTest(left_out=steps[n]["op"]):
                self.assertNotEqual(MATCH, compare_decks(RAW, steps[:n] + steps[n + 1:], deck.raw()))

    def test_steps_on_an_added_slide_are_followed(self) -> None:
        self.says(MATCH, Deck().new(1, *fresh("New", para("one"), para("two"))), ADD, {**TITLE, "slide": 2})
        change = {"op": "set_bullet", "slide": 2, "bullet": "two", "text": "2"}
        self.says(MATCH, Deck().new(1, *fresh("Fresh", para("one"), para("2"))), ADD, change)
        self.says(MISMATCH, Deck().new(1, *FRESH), ADD, change)
        self.says(MATCH, Deck().new(0, *FRESH), ADD, {"op": "move_slide", "slide": 2, "to": 1})
        self.says(pptx_verify.NO_BULLET, RAW, {**ADD, "bullets": ["one", "one"]}, {**change, "bullet": "one"})
        self.says(pptx_verify.NO_TARGET, RAW, ADD, {**CELL, "slide": 2})

    def test_junk_in_a_manifest_is_never_a_match(self) -> None:
        for name in ("[Content_Types].xml", "ppt/_rels/presentation.xml.rels", "ppt/slides/_rels/slide1.xml.rels"):
            with zipfile.ZipFile(io.BytesIO(RAW)) as box:
                text = box.read(name).decode()
            cut = text.rindex("</")
            for junk in ("<!--words-->", "words", "<junk/>", "<?words x?>"):
                with self.subTest(name=name, junk=junk):
                    self.says(pptx_verify.NO_RESULT, rewrite(RAW, name, text[:cut] + junk + text[cut:]))
        with zipfile.ZipFile(io.BytesIO(RAW)) as box:
            text = box.read("[Content_Types].xml").decode()
        for row in ('<Default Extension="words" ContentType="x/y"/>', '<Override PartName="/words.xml" ContentType="x/y"/>'):
            self.says(MISMATCH, rewrite(RAW, "[Content_Types].xml", text.replace("</Types>", row + "</Types>")))


def layout(more: str, *shapes: str) -> str:
    return tree("sldLayout", *shapes, more=more)


def chosen(number: int, *layouts: str) -> tuple[Deck, Deck]:
    """A deck with these layouts, and the same with a slide of ADD that has the one of this number."""
    pair = Deck(), Deck().new(1, *FRESH, links=LAYOUT.replace("slideLayout1.xml", f"slideLayout{number}.xml"))
    for deck in pair:
        ids = "".join(f'<p:sldLayoutId id="{2147483648 + n}" r:id="rId{n}"/>' for n, _ in enumerate(layouts, 1))
        deck.swap("ppt/slideMasters/slideMaster1.xml", LAYOUTS, f"<p:sldLayoutIdLst>{ids}</p:sldLayoutIdLst>")
        deck.plain["ppt/slideMasters/_rels/slideMaster1.xml.rels"] = rels(
            *((f"rId{n}", "slideLayout", f"../slideLayouts/slideLayout{n}.xml") for n, _ in enumerate(layouts, 1)))
        deck.plain |= {f"ppt/slideLayouts/slideLayout{n}.xml": one for n, one in enumerate(layouts, 1)}
    return pair


HEAD, TEXT = shape('type="title"', para("T")), shape('idx="1"', para("B"))
GOOD = layout('type="tx"', HEAD, TEXT)


class LayoutRuleTests(Case):
    """No layout of type "obj": the first with one title and one body counts, and no other."""

    def picks(self, want: str, number: int, *layouts: str) -> None:
        original, result = chosen(number, *layouts)
        self.says(want, result, ADD, original=original)

    def test_neg_a_layout_with_two_bodies_is_not_taken(self) -> None:
        for more in (shape('idx="2"'), shape('type="body" idx="2"')):
            two = layout('type="twoObj"', HEAD, TEXT, more)
            self.picks(pptx_verify.NO_LAYOUT, 1, two)
            self.picks(MISMATCH, 1, two, GOOD)
            self.picks(MATCH, 2, two, GOOD)

    def test_neg_the_comparer_refuses_another_layout_than_the_rule_gives(self) -> None:
        self.picks(MATCH, 1, GOOD, GOOD)
        self.picks(MISMATCH, 2, GOOD, GOOD)

    def test_neg_a_layout_of_the_usual_type_goes_first_wherever_it_stands(self) -> None:
        usual = layout('type="obj"', HEAD, TEXT)
        self.picks(MISMATCH, 1, GOOD, usual)
        self.picks(MATCH, 2, GOOD, usual)
        self.picks(pptx_verify.NO_LAYOUT, 1, GOOD, layout('type="obj"', HEAD))

    def test_layouts_that_do_not_fit_are_passed_over(self) -> None:
        many = [shape(f'type="pic" idx="{n}"') for n in range(2, pptx_verify.MAX_PLACES + 1)]
        for odd in (layout("", TEXT), layout("", HEAD), layout("", HEAD, HEAD, TEXT), layout("", HEAD, TEXT, *many),
                    layout("", HEAD, shape('idx="+1"')), layout("", HEAD, TEXT, shape('type="x" idx="2"')),
                    layout("", HEAD, TEXT, '<p:pic><p:nvPicPr><p:nvPr><p:ph type="pic" idx="3"/></p:nvPr></p:nvPicPr></p:pic>'),
                    tree("sldMaster", HEAD, TEXT)):
            with self.subTest(odd[-300:-200]):
                self.picks(MATCH, 2, odd, GOOD)
                self.picks(pptx_verify.NO_LAYOUT, 1, odd)

    def test_neg_a_layout_that_can_be_read_in_two_ways_does_not_fit(self) -> None:
        mark = '<p:nvPr><p:ph idx="1"/></p:nvPr>'
        two = GOOD.replace("<p:cSld>", "<p:cSld><p:spTree/>"), GOOD.replace("</p:cSld>", "<p:spTree/></p:cSld>")
        for odd in (*two, GOOD.replace("<p:cSld>", "<p:cSld/><p:cSld>"), GOOD.replace("</p:cSld>", "</p:cSld><p:cSld/>"),
                    GOOD.replace("sldLayout", "sldMaster"), GOOD.replace("p:sldLayout", "a:sldLayout"),
                    GOOD.replace(mark, "<p:nvPr/>" + mark), GOOD.replace(mark, mark + "<p:nvPr/>"),
                    GOOD.replace("<p:spPr/>", "<p:spPr><p:nvPr/></p:spPr>"),
                    GOOD.replace(mark, mark.replace("</p:nvPr>", '<p:ph type="ftr"/></p:nvPr>')),
                    GOOD.replace("p:cSld", "p:x"), GOOD.replace("p:spTree", "p:x")):
            with self.subTest(odd[:20] + odd[-500:]):
                self.assertNotEqual(odd, GOOD)
                self.picks(MATCH, 2, odd, GOOD)
                self.picks(MISMATCH, 1, odd, GOOD)
                usual = odd.replace('type="tx"', 'type="obj"')
                named = "<p:sldLayout" in odd  # any other root is no layout, whatever type it gives
                self.picks(pptx_verify.NO_LAYOUT if named else MATCH, 2, usual, GOOD)

    def test_neg_no_more_is_looked_at_than_the_editor_does(self) -> None:
        for name in ("MAX_LAYOUTS", "MAX_PLACEHOLDERS"):
            self.assertEqual(getattr(pptx_edit, name), getattr(pptx_verify, name))
        usual = layout('type="obj"', HEAD, TEXT)
        with mock.patch.object(pptx_verify, "MAX_LAYOUTS", 2):
            self.picks(MATCH, 1, GOOD)
            self.picks(MATCH, 2, GOOD, usual)
            self.picks(pptx_verify.NO_LAYOUT, 1, GOOD, GOOD)
            self.picks(pptx_verify.NO_LAYOUT, 3, GOOD, GOOD, usual)
            for part in ("ppt/slideMasters/slideMaster1.xml", "ppt/presentation.xml"):
                pair = []
                for deck in chosen(1, GOOD):  # the same part named twice counts twice
                    main = zipfile.ZipFile(io.BytesIO(deck.raw())).read(part).decode()
                    pair.append(rewrite(deck.raw(), part, re.sub(r"<p:sld(Layout|Master)Id .*?/>", r"\g<0>\g<0>", main)))
                self.says(pptx_verify.NO_LAYOUT, pair[1], ADD, original=pair[0])
        foot = [shape(f'type="ftr" idx="{n}"') for n in range(10, 13)]
        with mock.patch.object(pptx_verify, "MAX_PLACEHOLDERS", 4):
            for more in ("", 'type="obj"'):
                self.picks(MATCH, 1, layout(more, HEAD, TEXT, *foot[:2]))
                self.picks(pptx_verify.NO_LAYOUT, 1, layout(more, HEAD, TEXT, *foot))

    def test_date_footer_and_number_do_not_count(self) -> None:
        self.picks(MATCH, 1, layout("", HEAD, TEXT, *(shape(f'type="{kind}" idx="1{n}"')
                                                      for n, kind in enumerate(("dt", "ftr", "sldNum")))))


def sum_of(words: str, more: str = "") -> str:
    math = "http://schemas.openxmlformats.org/officeDocument/2006/math"
    return f'<a14:m xmlns:a14="urn:a14" xmlns:m="{math}">{more}<m:r><m:t>{words}</m:t></m:r></a14:m>'


class UnknownParagraphTests(Case):
    """An equation in one paragraph of the text, and the edit of another."""

    def beside(self, want: str, odd: str, said: str, after: str | None = None) -> None:
        """Slide 1 has the odd paragraph and, further on, one that says just this and is edited."""
        first = Deck().swap(S1, para("Alpha"), odd).swap(S1, para("Beta"), para(said))
        last = Deck().swap(S1, para("Alpha"), odd if after is None else after).swap(S1, para("Beta"), para("Gamma"))
        with self.subTest(said=said, odd=odd[:80]):
            self.says(want, last, {**BULLET, "bullet": said}, original=first)

    def test_neg_an_unknown_paragraph_that_changed_is_refused(self) -> None:
        odd = para("Sum ", sum_of("x+1"))
        for after in (para("Sum ", sum_of("x+2")), para("Sum "), para("Sum x+1"), para("Som ", sum_of("x+1")), ""):
            self.beside(MISMATCH, odd, "Beta", after)

    def test_neg_a_bullet_that_the_unknown_paragraph_may_say_is_refused(self) -> None:
        for said in ("Sum x+1", "sum X 1", "Sum", "Sum 1", "Sum x"):
            self.beside(pptx_verify.NO_TARGET, para("Sum ", sum_of("x+1")), said)
        self.beside(pptx_verify.NO_TARGET, para(sum_of("x"), " is ", sum_of("y")), "x is y")
        self.beside(pptx_verify.NO_TARGET, para("Sum ", sum_of("&#x1D465;")), "Sum x")  # an italic x
        self.beside(pptx_verify.NO_TARGET, para(sum_of("x")), "...")
        self.beside(pptx_verify.NO_TARGET, para("Sum ", '<a14:m xmlns:a14="urn:a14">x<a14:b/>y</a14:m>'), "Sum xy")

    def test_neg_an_accent_at_the_start_of_an_equation_counts_with_the_letter_before(self) -> None:
        for before, start, said in (("e", "\u0301", "\xe9"), ("e", "\u0301", "e\u0301"), ("caf\xe9", "x", "cafe\u0301x"),
                                    ("\u1100", "\u1161", "\uac00"), ("a\u0323", "\u0302", "\u1ead"),
                                    ("\u03b9", "\u0308\u0301", "\u0390"), ("s", "s", "\xdf")):
            self.beside(pptx_verify.NO_TARGET, para(before, sum_of(start)), said)

    def test_neg_a_letter_in_an_attribute_of_an_equation_counts(self) -> None:
        for name, value in (("begChr", "a"), ("endChr", "a"), ("sepChr", "&#x1D44E;"), ("chr", "&#xE1;"), ("new", "a")):
            for said in ("Sum axy", "Sum xay", "Sum xya", "Sum axaya"):
                self.beside(pptx_verify.NO_TARGET, para("Sum ", sum_of("xy", f'<m:{name} m:val="{value}"/>')), said)
        self.beside(pptx_verify.NO_TARGET, para("Sum ", '<a14:m xmlns:a14="urn:a14" says="a"/>'), "Sum a")

    def test_neg_an_equation_with_letters_in_attributes_only_is_not_known(self) -> None:
        for more, letter in (('<m:begChr m:val="a"/>', "a"), ('<m:chr m:val="1"/>', "1"),
                             ('<x:y xmlns:x="urn:x" says="b"/>', "b")):
            self.beside(pptx_verify.NO_TARGET, para("Sum ", sum_of("", more)), "Sum " + letter)
            self.beside(MATCH, para("Sum ", sum_of("", more)), "Sum y")

    def test_many_equations_end_in_bounded_time(self) -> None:
        said, one = "b" * 4001, para("Sum ", sum_of("x"))
        with mock.patch.object(pptx_verify, "_within", wraps=pptx_verify._within) as asked:
            self.beside(MATCH, one * 3000, said)  # all alike: one look
        self.assertEqual(asked.call_count, 1)
        many = "".join(para(f"Sum {n} ", sum_of("x")) for n in range(300))
        with mock.patch.object(pptx_verify, "_within", wraps=pptx_verify._within) as asked:
            self.beside(MATCH, many, said)
            self.assertEqual(asked.call_count, 300)
            with mock.patch.object(pptx_verify, "MAX_COMPARED", 100 * len(said)):
                self.beside(pptx_verify.NO_TARGET, many, said)
        self.assertLess(asked.call_count, 400)

    def test_neg_the_letters_compared_are_counted_over_all_steps(self) -> None:
        odd = para("Sum ", sum_of("x"))
        steps = [{**BULLET, "bullet": old, "text": new} for old, new in (("Beta", "Gamma"), ("Gamma", "Delta"))]
        first, last = (Deck().swap(S1, para("Alpha"), odd).swap(S1, para("Beta"), para(text)) for text in ("Beta", "Delta"))
        cost = [len("sum") + len(old) + len("sumx") + 1 for old in ("Beta", "Gamma")]
        with mock.patch.object(pptx_verify, "MAX_COMPARED", sum(cost)):
            self.says(MATCH, last, *steps, original=first)
        with mock.patch.object(pptx_verify, "MAX_COMPARED", sum(cost) - 1):
            self.says(pptx_verify.NO_TARGET, last, *steps, original=first)

    def test_a_setting_of_an_equation_does_not_count(self) -> None:
        for name, value in (("sty", "p"), ("scr", "double-struck"), ("limLoc", "undOvr"), ("jc", "center"), ("type", "lin")):
            self.beside(MATCH, para("Sum ", sum_of("xy", f'<m:{name} m:val="{value}"/>')), f"Sum {value[0]}xy")
        look = '<a:rPr lang="en-US"><a:latin typeface="Cambria Math"/></a:rPr>'
        self.beside(MATCH, para("Sum ", sum_of("xy", look)), "Sum exy")
        word = ('<w:rPr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'  # as Word writes one
                '<w:rFonts w:ascii="Cambria Math" w:hAnsi="Cambria Math"/><w:lang w:val="en-US"/></w:rPr>')
        for said in ("Chair", "Matrix", "Beta"):
            self.beside(MATCH, para(sum_of("x", word)), said)

    def test_a_bullet_beside_an_equation_is_edited(self) -> None:
        for said in ("Beta", "x", "x+1", "Sum 1x", "Sum xy", "Total x+1"):
            self.beside(MATCH, para("Sum ", sum_of("x+1")), said)
        self.beside(MATCH, para("Sum ", sum_of("x"), "<!--y-->", "<?y y?>"), "Sum xy")


EXT = '<a:extLst><a:ext uri="{x}"><x:id xmlns:x="urn:x" val="7"/></a:ext></a:extLst>'
DOT = '<a:pPr lvl="1"><a:buBlip><a:blip r:embed="rId2"/></a:buBlip></a:pPr>'


class KeptFormatTests(Case):
    """What the edit leaves where it is: no loss, and proved to be what it was."""

    def kept(self, want: str, before: tuple[str, str], after: tuple[str, str] | None = None, new: str = "New") -> None:
        """Title, bullet and cell with these formats of the paragraph and of its first run."""
        first, last = before, before if after is None else after
        lines = [run(one, last[1]) for one in new.split("\n")]
        said = para(last[0], "<a:br/>".join(lines)) if last[0] else para("<a:br/>".join(lines))
        for step, name, old, text in ((TITLE, S1, para(run("Plan", BOLD)), "Plan"), (BULLET, S1, para("Beta"), "Beta"),
                                      (CELL, S2, para("c"), "c")):
            parts = [one for one in (first[0], run(text[:1], first[1]), run(text[1:]) if text[1:] else "") if one]
            with self.subTest(step["op"], before=before, after=after):
                self.says(want, Deck().swap(name, old, said), {**step, "text": new},
                          original=Deck().swap(name, old, para(*parts)))

    def test_neg_a_changed_picture_bullet_is_refused(self) -> None:
        for after in (DOT.replace("rId2", "rId1"), '<a:pPr lvl="1"/>', DOT.replace("</a:buBlip>", "<a:x/></a:buBlip>"),
                      DOT.replace(' lvl="1"', "")):
            self.kept(MISMATCH, (DOT, ""), (after, ""))
        self.kept(MISMATCH, ('<a:pPr lvl="1"/>', ""), (DOT, ""))

    def test_neg_a_changed_extension_list_or_bookmark_is_refused(self) -> None:
        for look in (f'<a:rPr b="1">{EXT}</a:rPr>', '<a:rPr b="1" bmk="7"/>'):
            for after in (look.replace("7", "8"), BOLD, look.replace(' b="1"', "")):
                self.kept(MISMATCH, ("", look), ("", after))
            self.kept(MISMATCH, ("", BOLD), ("", look))
        self.kept(MISMATCH, (f"<a:pPr>{EXT}</a:pPr>", ""), (f"<a:pPr>{EXT.replace('7', '8')}</a:pPr>", ""))

    def test_neg_a_link_in_what_is_kept_is_refused(self) -> None:
        for link in ('<a:hlinkClick r:id="rId2"/>', '<a:hlinkMouseOver r:id="rId2"/>', '<a:hlinkHover r:id="rId2"/>',
                     "<a:hlinkHover/>", '<a:hlinkNew r:id="rId2"/>', '<a:snd r:embed="rId2" name="x"/>', "<a:new/>",
                     '<x:hlinkClick xmlns:x="urn:x"/>', '<x:HyperLink xmlns:x="urn:x"/>', "<hlinkHover/>",
                     '<x:y xmlns:x="urn:x" r:id="rId2"/>', '<x:y xmlns:x="urn:x"><a:hlinkHover r:id="rId2"/></x:y>',
                     '<a:blip r:embed="rId2" r:id="rId2"/>', '<x:y xmlns:x="urn:x" r:link="rId2"/>',
                     '<x:y xmlns:x="urn:x" xmlns:s="http://purl.oclc.org/ooxml/officeDocument/relationships" s:id="rId2"/>',
                     '<x:y xmlns:x="urn:x" hlinkClick="rId2"/>', '<x:y xmlns:x="urn:x" href="http://e.x/"/>',
                     '<x:y xmlns:x="urn:x" xmlns:l="http://www.w3.org/1999/xlink" l:href="#a"/>'):
            deep = f'<a:extLst><a:ext uri="x">{link}</a:ext></a:extLst>'
            for look in ((f"<a:pPr>{deep}</a:pPr>", ""), ("", f"<a:rPr>{deep}</a:rPr>"),
                         (f"<a:pPr><a:buBlip>{link}</a:buBlip></a:pPr>", ""),
                         (f'<a:pPr><a:buBlip><a:blip r:embed="rId2">{deep}</a:blip></a:buBlip></a:pPr>', "")):
                self.kept(pptx_verify.NO_TARGET, look)

    def test_neg_words_in_what_is_kept_are_refused(self) -> None:
        deep = '<a:extLst><a:ext uri="x"><a:t>more</a:t></a:ext></a:extLst>'
        self.kept(pptx_verify.NO_TARGET, (f"<a:pPr>{deep}</a:pPr>", ""))
        self.kept(pptx_verify.NO_TARGET, ("", f"<a:rPr>{deep}</a:rPr>"))

    def test_neg_a_kept_format_is_not_written_again(self) -> None:
        self.kept(pptx_verify.NO_TARGET, ("", '<a:rPr bmk="7"/>'), new="a\nb")
        self.kept(pptx_verify.NO_TARGET, ("", f"<a:rPr>{EXT}</a:rPr>"), new="a\nb")

    def test_embed_outside_a_picture_is_refused(self) -> None:
        for odd in ('<p:snd r:embed="rId2" name="x"/>', '<x:y xmlns:x="urn:x" r:embed="rId2"/>',
                    '<x:y xmlns:x="urn:x" r:link="rId2"/>', '<s:svgBlip xmlns:s="urn:s" r:link="rId2"/>'):
            look = f'<a:extLst><a:ext uri="x">{odd}</a:ext></a:extLst>'
            self.kept(pptx_verify.NO_TARGET, (f"<a:pPr>{look}</a:pPr>", ""))
            self.kept(pptx_verify.NO_TARGET, ("", f"<a:rPr>{look}</a:rPr>"))

    def test_a_paragraph_with_a_picture_bullet_is_edited(self) -> None:
        self.kept(MATCH, (DOT, ""))
        self.kept(MATCH, (DOT.replace("</a:pPr>", EXT + "</a:pPr>"), ""))
        drawn = ('<a:lum bright="1"/><a:duotone><a:prstClr val="black"/><a:srgbClr val="FF0000"/></a:duotone><a:extLst>'
                 '<a:ext uri="x"><s:svgBlip xmlns:s="urn:s" r:embed="rId2"/></a:ext></a:extLst>')  # as PowerPoint writes one
        self.kept(MATCH, (DOT.replace('<a:blip r:embed="rId2"/>', f'<a:blip r:embed="rId2">{drawn}</a:blip>'), ""))

    def test_a_run_with_an_extension_list_is_edited(self) -> None:
        for look in (f'<a:rPr b="1">{EXT}</a:rPr>', '<a:rPr b="1" bmk="7"/>', f'<a:rPr bmk="">{EXT}</a:rPr>'):
            self.kept(MATCH, ("", look))


class FolderTargetTests(Case):
    def test_neg_a_target_with_a_slash_at_the_end_is_refused(self) -> None:
        for name, target in (("_rels/.rels", "ppt/presentation.xml"),
                             ("ppt/slides/_rels/slide2.xml.rels", "../slideLayouts/slideLayout1.xml")):
            for end in ("/", "/.", "/x/..", "/#a"):
                odd = Deck().swap(name, target, target + end)
                with self.subTest(name=name, end=end):
                    self.says(pptx_verify.NO_RESULT, odd)
                    self.says(pptx_verify.NO_ORIGINAL, RAW, original=odd)
