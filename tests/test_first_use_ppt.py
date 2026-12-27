"""FUPPT1: whole journeys of a deck: gate, load, edit, save, gate again, comparison, as PPTXDERIVE1 will run them.

The gate, the editor and the comparison are the real ones and work on real package bytes. The PowerPoint library is
the outer edge and is not installed here, so Library stands in for it: it loads what the relationships lead to, drops
blank text between elements, names the slide parts anew and writes every XML part from its tree.
The decks are written by hand in the manner of each program; no file of a user and no network is used.
"""

import hashlib
import io
import posixpath
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree as ET  # nosec B405
from xml.sax.saxutils import escape, quoteattr  # nosec B406

from jarvis import office_zip, pptx_verify
from jarvis.pptx_edit import Edited, Refused, apply_steps
from tests.test_pptx_edit import (
    OWN_TEXT, REL, RID, A, DeckPart, P, PptxElement, add, delete, move, set_bullet, set_cell, set_title,
)

NAME = "Q4 plan.pptx"
PKG = "http://schemas.openxmlformats.org/package/2006/"
OFFICE = "application/vnd.openxmlformats-officedocument."
SHOW = OFFICE + "presentationml."
SPACES = f'xmlns:a="{A[1:-1]}" xmlns:r="{REL}" xmlns:p="{P[1:-1]}"'
HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
AS_XML = tuple(SHOW + kind + "+xml" for kind in (
    "presentation.main", "slide", "slideLayout", "slideMaster", "notesSlide", "notesMaster"))


# --- the library, as far as the editor and the caller use it ---------------------

class Node(PptxElement):
    """An element that keeps the namespace declarations written on it."""

    spaces = ()

    def makeelement(self, tag, attrib):
        return Node(tag, attrib)

    def __deepcopy__(self, memo):
        new = Node(self.tag, dict(self.attrib))
        OWN_TEXT.__set__(new, OWN_TEXT.__get__(self))
        new.tail, new.spaces = self.tail, self.spaces
        new.extend([child.__deepcopy__(memo) for child in self])
        return new


class Builder(ET.TreeBuilder):
    def __init__(self):
        super().__init__(insert_comments=True, insert_pis=True)
        self.waiting, self.found = [], {}

    def start_ns(self, prefix, uri):
        self.waiting.append((prefix or "", uri))

    def start(self, tag, attrs):
        node = super().start(tag, attrs)
        self.found[node], self.waiting = tuple(self.waiting), []
        return node


def read_xml(data):
    builder = Builder()
    parser = ET.XMLParser(target=builder)  # nosec B314
    parser.feed(data)

    def node_of(old):
        new = Node(old.tag, dict(old.attrib))
        new.spaces = builder.found.get(old, ())
        if old.text and not (len(old) and old.text.isspace()):
            OWN_TEXT.__set__(new, old.text)
        new.tail = None if (old.tail or "").isspace() else old.tail
        new.extend([node_of(child) for child in old])
        return new

    return node_of(parser.close())


def write_xml(node, scope=(("xml", "http://www.w3.org/XML/1998/namespace"),)):
    if node.tag is ET.Comment:
        return f"<!--{OWN_TEXT.__get__(node)}-->{escape(node.tail or '')}"
    scope = (*node.spaces, *scope)

    def named(tag, attribute=False):
        if tag[0] != "{":
            return tag
        uri, _, local = tag[1:].partition("}")
        prefix = next(prefix for prefix, its in scope if its == uri and (prefix or not attribute))
        return f"{prefix}:{local}" if prefix else local

    name = named(node.tag)
    spaces = "".join(f" xmlns{':' * bool(prefix)}{prefix}={quoteattr(uri)}" for prefix, uri in node.spaces)
    attrs = "".join(f" {named(key, True)}={quoteattr(value)}" for key, value in node.attrib.items())
    inner = escape(OWN_TEXT.__get__(node) or "") + "".join(write_xml(child, scope) for child in node)
    return f"<{name}{spaces}{attrs}" + (f">{inner}</{name}>" if inner else "/>") + escape(node.tail or "")


def rels_name(partname):
    folder, _, name = partname.rpartition("/")
    return f"{folder}/_rels/{name}.rels".lstrip("/")


class FilePart(DeckPart):
    def __init__(self, partname, kind, data):
        super().__init__(partname, read_xml(data) if kind in AS_XML else None)
        self.kind, self.data = kind, data

    def blob(self):
        root = self.slide.element
        return self.data if root is None else (HEAD + write_xml(root)).encode()


NEW_SLIDE = (f'<p:sld {SPACES}><p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/>'
             "</p:nvGrpSpPr><p:grpSpPr/>%s</p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>")
USUAL = {"type": "obj", "orient": "horz", "sz": "full", "idx": "0"}  # not written
STEMS = {"title": "Title", "ctrTitle": "Title", "subTitle": "Subtitle", "body": "Text Placeholder",
         "obj": "Content Placeholder", "pic": "Picture Placeholder"}


class Library:
    """Stand-in for Presentation(file) and its save()."""

    def __init__(self, raw):
        self.box = zipfile.ZipFile(io.BytesIO(raw))
        types = ET.fromstring(self.box.read("[Content_Types].xml"))  # nosec B314
        self.types = {(row.get("PartName") or row.get("Extension")).lower(): row.get("ContentType") for row in types}
        self.loaded = {}
        self.top = DeckPart("/")
        self._follow(self.top, "_rels/.rels")
        self.part = next(link.target_part for link in self.top.rels.values() if link.reltype.endswith("/officeDocument"))
        self.part.outside = [link for link in self.top.rels.values() if link.target_part is not self.part]
        self.element = self.part.slide.element
        self.slide_masters = [
            SimpleNamespace(slide_layouts=[self._layout(master, row) for row in master.slide.element.iter(P + "sldLayoutId")])
            for master in (self.part.related_part(row.get(RID)) for row in self.element.iter(P + "sldMasterId"))]

    @staticmethod
    def _layout(master, row):
        part = master.related_part(row.get(RID))
        return SimpleNamespace(part=part, element=part.slide.element)

    def _follow(self, part, rels):
        if rels not in self.box.namelist():
            return
        for row in ET.fromstring(self.box.read(rels)):  # nosec B314
            outside = row.get("TargetMode") == "External"
            link = SimpleNamespace(reltype=row.get("Type"), is_external=outside, target_ref=row.get("Target"))
            if not outside:
                link.target_part = self._load(posixpath.normpath(
                    posixpath.join(posixpath.dirname(part.partname), row.get("Target"))))
            part.rels[row.get("Id")] = link

    def _load(self, name):
        if name not in self.loaded:
            kind = self.types.get(name.lower()) or self.types[name.rpartition(".")[2].lower()]
            self.loaded[name] = FilePart(name, kind, self.box.read(name[1:]))
            self._follow(self.loaded[name], rels_name(name))
        return self.loaded[name]

    @property
    def slides(self):
        entries = list(self.element.iter(P + "sldId"))
        self.part.rename_slide_parts([entry.get(RID) for entry in entries])
        return SimpleNamespace(add_slide=self._add_slide)

    def _add_slide(self, layout):
        shapes = ""
        places = [ph for ph in layout.element.iter(P + "ph") if ph.get("type") not in ("dt", "ftr", "sldNum")]
        for number, place in enumerate(places, 2):
            kind = place.get("type", "obj")
            stem = "Vertical " * (place.get("orient") == "vert") + STEMS[kind]
            words = "" if kind == "pic" else "<p:txBody><a:bodyPr/><a:lstStyle/><a:p/></p:txBody>"
            mark = "".join(f' {key}="{place.get(key)}"' for key, usual in USUAL.items() if place.get(key, usual) != usual)
            shapes += (f'<p:sp><p:nvSpPr><p:cNvPr id="{number}" name="{stem} {number - 1}"/><p:cNvSpPr>'
                       f'<a:spLocks noGrp="1"/></p:cNvSpPr><p:nvPr><p:ph{mark}/></p:nvPr></p:nvSpPr><p:spPr/>'
                       f"{words}</p:sp>")
        entries = self.element.find(P + "sldIdLst")
        part = FilePart(f"/ppt/slides/slide{len(entries) + 1}.xml", SHOW + "slide+xml", (NEW_SLIDE % shapes).encode())
        part.link("slideLayout", layout.part)
        number = max(int(entry.get("id")) for entry in entries) + 1
        entries.append(entries.makeelement(P + "sldId", {"id": str(number), RID: self.part.link("slide", part)}))

    def save(self):
        parts = [part for part in self.top.package.iter_parts() if part is not self.top]
        rows = "".join(f'<Default Extension="{end}" ContentType="{kind}"/>' for end, kind in DEFAULTS.items())
        rows += "".join(f'<Override PartName="{part.partname}" ContentType="{part.kind}"/>'
                        for part in parts if DEFAULTS.get(part.partname.rpartition(".")[2]) != part.kind)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as box:
            box.writestr("[Content_Types].xml", f'{HEAD}<Types xmlns="{PKG}content-types">{rows}</Types>')
            for part in (self.top, *parts):
                if part is not self.top:
                    box.writestr(part.partname[1:], part.blob())
                if part.rels:
                    here = posixpath.dirname(part.partname)
                    links = [(rid, link.reltype, posixpath.relpath(link.target_part.partname, here))
                             for rid, link in part.rels.items()]
                    box.writestr(rels_name(part.partname) if part is not self.top else "_rels/.rels", rels(*links))
        return out.getvalue()


# --- the decks -------------------------------------------------------------------

DEFAULTS = {"rels": "application/vnd.openxmlformats-package.relationships+xml", "xml": "application/xml",
            "png": "image/png", "jpeg": "image/jpeg"}


def rels(*rows):
    rows = "".join(f'<Relationship Id="{rid}" Type="{kind if ":" in kind else f"{REL}/{kind}"}" Target="{to}"/>'
                   for rid, kind, to in rows)
    return f'{HEAD}<Relationships xmlns="{PKG}relationships">{rows}</Relationships>'


def sheet(root, shapes, *, attrs="", spaces="", after="", inside=""):
    return (f'{HEAD}<p:{root} {SPACES}{spaces}{attrs}><p:cSld{inside}><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/>'
            f'<p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>{"".join(shapes)}</p:spTree></p:cSld>{after}</p:{root}>')


def place(mark, *paras, number=2, name="Shape", extra=""):
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="{number}" name="{name}">{extra}</p:cNvPr><p:cNvSpPr><a:spLocks noGrp="1"/>'
            f'</p:cNvSpPr><p:nvPr><p:ph{mark}/></p:nvPr></p:nvSpPr><p:spPr/><p:txBody><a:bodyPr><a:normAutofit/></a:bodyPr>'
            f'<a:lstStyle/>{"".join(paras)}</p:txBody></p:sp>')


PLAIN_LOOK = '<a:rPr lang="tr-TR" dirty="0"/>'


def line(*texts, look=PLAIN_LOOK, before="", end='<a:endParaRPr lang="tr-TR" dirty="0"/>'):
    return f'<a:p>{before}{"".join(f"<a:r>{look}<a:t>{text}</a:t></a:r>" for text in texts)}{end}</a:p>'


def grid(*rows, look=PLAIN_LOOK, before="", more=""):
    cells = "".join('<a:tr h="370840">' + "".join(
        f"<a:tc><a:txBody><a:bodyPr/><a:lstStyle/>{line(text, look=look, before=before)}</a:txBody><a:tcPr/></a:tc>"
        for text in row) + f"{more}</a:tr>" for row in rows)
    return ('<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="4" name="Tablo 3"/><p:cNvGraphicFramePr>'
            '<a:graphicFrameLocks noGrp="1"/></p:cNvGraphicFramePr><p:nvPr/></p:nvGraphicFramePr><p:xfrm><a:off x="1" y="1"/>'
            '<a:ext cx="9" cy="9"/></p:xfrm><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/'
            f'table"><a:tbl><a:tblPr firstRow="1"/><a:tblGrid><a:gridCol w="1"/><a:gridCol w="1"/></a:tblGrid>{cells}</a:tbl>'
            "</a:graphicData></a:graphic></p:graphicFrame>")


PICTURE = ('<p:pic><p:nvPicPr><p:cNvPr id="5" name="Resim 4" descr="Grafik"/><p:cNvPicPr><a:picLocks noChangeAspect="1"/>'
           '</p:cNvPicPr><p:nvPr/></p:nvPicPr><p:blipFill><a:blip r:embed="rId2"/><a:stretch><a:fillRect/></a:stretch>'
           '</p:blipFill><p:spPr><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>')
OVERRIDE = "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"
TITLE, BODY = ' type="title"', ' idx="1"'


class Package:
    """The parts of a deck; the methods add a kind of part with its links."""

    def __init__(self, layouts, spaces="", attrs="", after=""):
        self.parts, self.links, self.ids = {}, {"": [], "ppt/presentation.xml": []}, []
        self.spaces, self.attrs, self.after = spaces, attrs, after
        self.layouts, self.masters = [], []
        self.link("", "officeDocument", "ppt/presentation.xml")
        self.master(layouts)

    def master(self, layouts):
        """A master with its layouts; the first one comes with the deck."""
        own = len(self.masters) + 1
        master = f"ppt/slideMasters/slideMaster{own}.xml"
        ids = []
        for number, (kind, shapes) in enumerate(layouts.items(), len(self.layouts) + 1):
            name = f"ppt/slideLayouts/slideLayout{number}.xml"
            self.put(name, SHOW + "slideLayout+xml", sheet("sldLayout", shapes, attrs=f' type="{kind}" preserve="1"',
                                                           after=OVERRIDE))
            self.link(name, "slideMaster", f"../slideMasters/slideMaster{own}.xml")
            ids.append((2147483648 + own + number, self.link(master, "slideLayout", f"../slideLayouts/slideLayout{number}.xml")))
        self.masters.append((2147483648 + own + len(self.layouts),
                             self.link("ppt/presentation.xml", "slideMaster", f"slideMasters/slideMaster{own}.xml")))
        self.layouts += layouts
        rows = "".join(f'<p:sldLayoutId id="{number}" r:id="{rid}"/>' for number, rid in ids)
        self.put(master, SHOW + "slideMaster+xml", sheet(
            "sldMaster", [place(TITLE, line("Click"))], after=f"<p:sldLayoutIdLst>{rows}</p:sldLayoutIdLst>"))
        self.theme(master, 10 + own)

    def put(self, name, kind, data):
        self.parts[name] = (kind, data)

    def link(self, owner, kind, to):
        rows = self.links.setdefault(owner, [])
        rows.append((f"rId{len(rows) + 1}", kind, to))
        return rows[-1][0]

    def theme(self, owner, number):
        self.put(f"ppt/theme/theme{number}.xml", OFFICE + "theme+xml", f'{HEAD}<a:theme {SPACES} name="Office"/>')
        self.link(owner, "theme", f"../theme/theme{number}.xml")

    def slide(self, layout, *shapes, picture=False, notes=None, **more):
        number = len(self.ids) + 1
        name = f"ppt/slides/slide{number}.xml"
        self.put(name, SHOW + "slide+xml", sheet("sld", shapes, **{"after": OVERRIDE, **more}))
        self.link(name, "slideLayout", f"../slideLayouts/slideLayout{self.layouts.index(layout) + 1}.xml")
        if picture:
            self.put("ppt/media/image1.png", "image/png", b"\x89PNG\r\n\x1a\n picture")
            self.link(name, "image", "../media/image1.png")
        if notes is not None:
            note = f"ppt/notesSlides/notesSlide{number}.xml"
            if "ppt/notesMasters/notesMaster1.xml" not in self.parts:
                self.put("ppt/notesMasters/notesMaster1.xml", SHOW + "notesMaster+xml", sheet("notesMaster", []))
                self.theme("ppt/notesMasters/notesMaster1.xml", 2)
                self.notes = self.link("ppt/presentation.xml", "notesMaster", "notesMasters/notesMaster1.xml")
            self.put(note, SHOW + "notesSlide+xml", sheet("notes", [place(' type="body" idx="1"', line(notes))], after=OVERRIDE))
            self.link(note, "notesMaster", "../notesMasters/notesMaster1.xml")
            self.link(note, "slide", f"../slides/slide{number}.xml")
            self.link(name, "notesSlide", f"../notesSlides/notesSlide{number}.xml")
        self.ids.append(self.link("ppt/presentation.xml", "slide", f"slides/slide{number}.xml"))
        return self

    def raw(self):
        notes = f'<p:notesMasterIdLst><p:notesMasterId r:id="{self.notes}"/></p:notesMasterIdLst>' if hasattr(
            self, "notes") else ""
        masters = "".join(f'<p:sldMasterId id="{number}" r:id="{rid}"/>' for number, rid in self.masters)
        ids = "".join(f'<p:sldId id="{256 + n}" r:id="{rid}"/>' for n, rid in enumerate(self.ids))
        show = (f'{HEAD}<p:presentation {SPACES}{self.spaces}{self.attrs}><p:sldMasterIdLst>{masters}'
                f'</p:sldMasterIdLst>{notes}<p:sldIdLst>{ids}</p:sldIdLst><p:sldSz cx="12192000" cy="6858000"/>'
                f'<p:notesSz cx="6858000" cy="9144000"/>{self.after}</p:presentation>')
        parts = {"ppt/presentation.xml": (SHOW + "presentation.main+xml", show), **self.parts}
        rows = "".join(f'<Default Extension="{end}" ContentType="{kind}"/>' for end, kind in DEFAULTS.items())
        rows += "".join(f'<Override PartName="/{name}" ContentType="{kind}"/>'
                        for name, (kind, _) in parts.items() if not name.endswith(".png"))
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as box:
            box.writestr("[Content_Types].xml", f'{HEAD}<Types xmlns="{PKG}content-types">{rows}</Types>')
            for owner, links in self.links.items():
                box.writestr(rels_name("/" + owner) if owner else "_rels/.rels", rels(*links))
            for name, (_, data) in parts.items():
                box.writestr(name, data)
        return out.getvalue()


FOOT = [place(' type="dt" sz="half" idx="10"', line("1.1.2026"), number=8), place(' type="sldNum" sz="quarter" idx="12"',
        '<a:p><a:fld id="{B6F15528-21DE-4FAA-801E-634DDDAF4B2B}" type="slidenum"><a:t>1</a:t></a:fld></a:p>', number=9)]
OBJECT = {"obj": [place(TITLE, line("T")), place(BODY, line("B"), number=3), *FOOT]}
OPENING = {"title": [place(' type="ctrTitle"', line("T")), place(' type="subTitle" idx="1"', line("S"), number=3), *FOOT]}


def powerpoint(layouts=None):
    """As PowerPoint 365 writes it: creation ids, guides, spelling marks, a transition with a fallback."""
    p14 = "http://schemas.microsoft.com/office/powerpoint/2010/main"
    p15 = "http://schemas.microsoft.com/office/powerpoint/2012/main"
    a16 = "http://schemas.microsoft.com/office/drawing/2014/main"
    mc = "http://schemas.openxmlformats.org/markup-compatibility/2006"
    made = (f'<a:extLst><a:ext uri="{{FF2B5EF4-FFF2-40B4-BE49-F238E27FC236}}"><a16:creationId xmlns:a16="{a16}" '
            'id="{0A1B2C3D-0000-4000-8000-000000000001}"/></a:ext></a:extLst>')
    row = made.replace("{FF2B5EF4-FFF2-40B4-BE49-F238E27FC236}", "{0D108BD9-81ED-4DB2-BD59-A6C34878D82A}").replace(
        "a16:creationId", "a16:rowId").replace("{0A1B2C3D-0000-4000-8000-000000000001}", "10000").replace(" id=", " val=")
    fade = (f'<mc:AlternateContent xmlns:mc="{mc}"><mc:Choice xmlns:p14="{p14}" Requires="p14"><p:transition spd="slow" '
            'p14:dur="2000"/></mc:Choice><mc:Fallback><p:transition spd="slow"/></mc:Fallback></mc:AlternateContent>')
    guides = (f'<p:defaultTextStyle><a:defPPr><a:defRPr lang="tr-TR"/></a:defPPr></p:defaultTextStyle><p:extLst><p:ext uri="'
              f'{{EFAFB233-063F-42B5-8137-9DF3F51BA10A}}"><p15:sldGuideLst xmlns:p15="{p15}"/></p:ext></p:extLst>')
    deck = Package(layouts or {**OPENING, **OBJECT}, attrs=' saveSubsetFonts="1" autoCompressPictures="0"', after=guides)
    deck.slide("title", place(' type="ctrTitle"', line("Q4 ", "plan"), extra=made),
               place(' type="subTitle" idx="1"', line("Salih"), number=3))
    deck.slide("obj", place(TITLE, line("Hedefler"), extra=made),
               place(BODY, line("Gelir ", "büyüsün"), line("Gider", before='<a:pPr lvl="1"/>'), line(), number=3),
               PICTURE, picture=True, notes="Kısa anlat", after=OVERRIDE + fade)
    deck.slide("obj", place(TITLE, line("Sayılar")), grid(["Ay", "Ciro"], ["Ekim", "120"], more=row))
    deck.put("docProps/app.xml", OFFICE + "extended-properties+xml", f"{HEAD}<Properties/>")
    deck.link("", "extended-properties", "docProps/app.xml")
    return deck


def libreoffice():
    """As LibreOffice Impress writes it: every format spelled out on every run."""
    look = ('<a:rPr b="0" lang="tr-TR" sz="3200" strike="noStrike" u="none"><a:solidFill><a:srgbClr val="000000"/></a:solidFill>'
            '<a:effectLst/><a:uFillTx/><a:latin typeface="Arial"/></a:rPr>')
    end = look.replace("a:rPr", "a:endParaRPr")
    dot = ('<a:pPr marL="432000" indent="-324000"><a:spcBef><a:spcPts val="1417"/></a:spcBef><a:buClr><a:srgbClr val="000000"/>'
           '</a:buClr><a:buSzPct val="45000"/><a:buFont typeface="Wingdings" charset="2"/><a:buChar char=""/></a:pPr>')
    bare = '<a:pPr indent="0" algn="ctr"><a:buNone/></a:pPr>'

    def text(words, before=bare):
        return line(words, look=look, before=before, end=end)

    deck = Package(OBJECT)
    deck.slide("obj", place(TITLE, text("Plan")), place(BODY, text("Bir", dot), text("İki", dot), number=3))
    deck.slide("obj", place(TITLE, text("Tablo")), grid(["a", "b"], ["c", "d"], look=look, before=bare))
    return deck


def google():
    """As Google Slides exports it: notes on every slide, its own layout kinds, a data part without an ending."""
    more = (' xmlns:mv="urn:schemas-microsoft-com:mac:vml" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
            ' mc:Ignorable="mv" mc:PreserveAttributes="mv:*"')
    first = '<a:pPr marL="0" lvl="0" indent="0" algn="l" rtl="0"><a:spcBef><a:spcPts val="0"/></a:spcBef><a:buNone/></a:pPr>'
    dot = '<a:pPr marL="457200" lvl="0" indent="-342900" algn="l" rtl="0"><a:buSzPts val="1800"/><a:buChar char="●"/></a:pPr>'

    def text(words, before=first):
        return line(words, look='<a:rPr lang="en"/>', before=before, end="<a:endParaRPr/>")

    own = "http://customooxmlschemas.google.com/"
    data = (f'<p:extLst><p:ext uri="{own}"><go:slidesCustomData xmlns:go="{own}" r:id="rId2" roundtripDataSignature="x"/>'
            "</p:ext></p:extLst>")
    deck = Package({"title": OPENING["title"], "tx": [place(TITLE, line("T")), place(' type="body" idx="1"', line("B"))]},
                   spaces=more, attrs=' strictFirstAndLastChars="0"', after=data)
    deck.put("ppt/metadata", "application/binary", b"\x0a\x01data")
    deck.link("ppt/presentation.xml", "http://customschemas.google.com/relationships/presentationmetadata", "metadata")
    deck.slide("tx", place(TITLE, text("Plan"), name="Google Shape;54;p13"),
               place(' type="body" idx="1"', text("One", dot), text("Two", dot), number=3), notes="Say hello", spaces=more)
    deck.slide("tx", place(TITLE, text("Table")), grid(["a", "b"], ["c", "d"], look='<a:rPr lang="en"/>', before=first),
               notes="Say more", spaces=more)
    return deck


# --- the journeys ----------------------------------------------------------------

def derive(raw, steps):
    """The way of PPTXDERIVE1: the reason of a refusal, or the bytes that every module accepted."""
    gate = office_zip.check(raw, NAME)
    if gate != "pptx":
        return gate.reason
    deck = Library(raw)
    done = apply_steps(deck, steps)
    if isinstance(done, Refused):
        return done.reason
    if done != Edited(len(steps)):
        return repr(done)
    out = deck.save()
    gate = office_zip.check(out, NAME)
    if gate != "pptx":
        return "result:" + gate.reason
    verdict = pptx_verify.compare_decks(raw, steps, out)
    return out if verdict == pptx_verify.MATCH else getattr(verdict, "reason", verdict)


def shown(raw):
    """The text of every paragraph of every slide, in the order of the show."""
    deck = Library(raw)
    return [["".join("\n" if node.tag == A + "br" else OWN_TEXT.__get__(node) or ""
                     for node in para.iter() if node.tag in (A + "t", A + "br"))
             for para in deck.part.related_part(entry.get(RID)).slide.element.iter(A + "p")]
            for entry in deck.element.iter(P + "sldId")]


def members(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as box:
        return {name: box.read(name) for name in box.namelist()}


def like(raw, *names):
    """The members whose name holds one of the words, as they are read: name and tree, or bytes."""
    return {name: write_xml(read_xml(data)) if name.endswith(".xml") else data
            for name, data in members(raw).items() if any(word in name for word in names)}


class Case(unittest.TestCase):
    maxDiff = None

    def derived(self, raw, *steps):
        """The new deck. The input is untouched and, but for the slides that a step deletes, no part is lost."""
        before = hashlib.sha256(raw).hexdigest()
        out = derive(raw, list(steps))
        self.assertIsInstance(out, bytes, out)
        self.assertEqual(before, hashlib.sha256(raw).hexdigest())
        if not any(step["op"] == "delete_slide" for step in steps):
            self.assertEqual(set(), members(raw).keys() - members(out).keys())
        return out


class GoodWayTest(Case):
    def test_a_new_title_is_the_only_thing_that_changes(self):
        raw = powerpoint().raw()
        out = self.derived(raw, set_title(1, "Q1 planı"))
        want = shown(raw)
        want[0][0] = "Q1 planı"
        self.assertEqual(want, shown(out))
        self.assertEqual(like(raw, "slide2", "slide3", "Layout", "Master", "media"),
                         like(out, "slide2", "slide3", "Layout", "Master", "media"))

    def test_an_edited_deck_can_be_edited_again(self):
        first = self.derived(powerpoint().raw(), set_title(1, "Bir"), add(1, "Ara", "x"))
        self.assertEqual([["İki", "Salih"], ["Ara", "y"]],
                         shown(self.derived(first, set_title(1, "İki"), set_bullet(2, "x", "y")))[:2])

    def test_odd_letters_arrive_as_they_were_typed(self):
        words = "\u00a0<A> & \"B\"  \u2028 İıŞğ \U0001f600 "
        out = self.derived(powerpoint().raw(), set_title(1, words), set_bullet(2, "Gider", "iki\nsatır"))
        self.assertEqual(words, shown(out)[0][0])
        self.assertEqual("iki\nsatır", shown(out)[1][2])


class ProgramsTest(Case):
    def test_a_powerpoint_deck_takes_every_kind_of_edit(self):
        out = self.derived(powerpoint().raw(), set_bullet(2, "Gelir büyüsün", "Gelir"), set_cell(3, 1, 2, 2, "150"),
                           add(3, "Son", "a", "b"), move(4, 1))
        self.assertEqual([["Son", "a", "b"], ["Q4 plan", "Salih"], ["Hedefler", "Gelir", "Gider", ""],
                          ["Sayılar", "Ay", "Ciro", "Ekim", "150"]], shown(out))

    def test_a_libreoffice_deck_takes_every_kind_of_edit(self):
        out = self.derived(libreoffice().raw(), set_title(1, "Yeni"), set_bullet(1, "İki", "2"), set_cell(2, 1, 1, 2, "B"),
                           add(2, "Son", "x"), move(3, 1), delete(2))
        self.assertEqual([["Son", "x"], ["Tablo", "a", "B", "c", "d"]], shown(out))

    def test_a_google_slides_deck_takes_every_edit_of_its_own_slides(self):
        raw = google().raw()
        out = self.derived(raw, set_title(1, "New"), set_bullet(1, "Two", "2"), set_cell(2, 1, 2, 1, "C"), move(2, 1))
        self.assertEqual([["Table", "a", "b", "C", "d"], ["New", "One", "2"]], shown(out))
        self.assertEqual(like(raw, "ppt/metadata"), like(out, "ppt/metadata"))
        self.assertEqual([["Table", "a", "b", "c", "d"]], shown(self.derived(raw, delete(1))))


class ContentTest(Case):
    def test_the_speaker_notes_stay_with_their_slide(self):
        raw = google().raw()
        out = self.derived(raw, set_title(1, "New"), move(2, 1))
        self.assertEqual(like(raw, "ppt/notesSlides/notes", "notesMaster"), like(out, "ppt/notesSlides/notes", "notesMaster"))
        deck = Library(out)
        notes = [next(link.target_part for link in deck.part.related_part(entry.get(RID)).rels.values()
                      if link.reltype.endswith("/notesSlide")) for entry in deck.element.iter(P + "sldId")]
        self.assertEqual(["Say more", "Say hello"],
                         ["".join(OWN_TEXT.__get__(node) for node in note.slide.element.iter(A + "t")) for note in notes])

    def test_one_cell_changes_and_the_rest_of_the_table_stays(self):
        out = self.derived(powerpoint().raw(), set_cell(3, 1, 2, 2, ""), set_cell(3, 1, 1, 1, "Yıl"), set_cell(3, 1, 2, 2, "7"))
        self.assertEqual(["Sayılar", "Yıl", "Ciro", "Ekim", "7"], shown(out)[2])

    def test_the_picture_stays_when_the_text_beside_it_changes(self):
        raw = powerpoint().raw()
        out = self.derived(raw, set_bullet(2, "Gider", "Maliyet"))
        self.assertEqual(like(raw, "media"), like(out, "media"))
        self.assertIn('descr="Grafik"', members(out)["ppt/slides/slide2.xml"].decode())

    def test_a_deleted_slide_takes_its_notes_and_picture_along(self):
        out = self.derived(powerpoint().raw(), delete(2))
        self.assertEqual([["Q4 plan", "Salih"], ["Sayılar", "Ay", "Ciro", "Ekim", "120"]], shown(out))
        self.assertEqual({}, like(out, "media", "ppt/notesSlides"))


class LayoutsTest(Case):
    def test_a_new_slide_takes_the_title_and_content_layout_of_a_master_with_several(self):
        odd = [place(TITLE + ' orient="horz"', line("T")), place(' orient="vert" idx="1"', line("B"), number=3),
               place(' type="pic" sz="quarter" idx="13"', line("P"), number=4), *FOOT]
        deck = powerpoint({**OPENING, "secHead": [place(TITLE, line("T"))], "obj": odd, "blank": FOOT})
        out = self.derived(deck.raw(), add(1, "Yeni", "a", "b"))
        self.assertEqual(["Yeni", "a", "b"], shown(out)[1])
        self.assertIn("slideLayout3.xml", members(out)["ppt/slides/_rels/slide2.xml.rels"].decode())

    def test_a_new_slide_finds_its_layout_in_the_second_master(self):
        deck = Package(OPENING)
        deck.master(OBJECT)
        deck.slide("title", place(' type="ctrTitle"', line("Plan")))
        self.assertEqual([["Plan"], ["Yeni", "a"]], shown(self.derived(deck.raw(), add(1, "Yeni", "a"))))

    def test_a_deck_without_an_obj_layout_gets_a_slide(self):
        raw = google().raw()  # built by hand in the form of such an export
        out = self.derived(raw, add(1, "Yeni", "a", "b"), set_bullet(2, "b", "c"))
        self.assertEqual([["Plan", "One", "Two"], ["Yeni", "a", "c"], ["Table", "a", "b", "c", "d"]], shown(out))
        new = [name for name in members(out) if name.startswith("ppt/slides/_rels/") and name not in members(raw)]
        self.assertEqual(1, len(new))
        self.assertIn("slideLayout2.xml", members(out)[new[0]].decode())


class KeptFormsTest(Case):
    """Forms that the editor does not know but leaves as they are."""

    MATH = ('<a:p><a:r><a:rPr lang="tr-TR"/><a:t>Alan </a:t></a:r><a14:m xmlns:a14="http://schemas.microsoft.com/office/'
            'drawing/2010/main"><m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"><m:r><m:t>'
            'x+y</m:t></m:r></m:oMath></a14:m></a:p>')

    def deck(self, *paras):
        deck = powerpoint()
        deck.slide("obj", place(TITLE, line("Yeni sayfa")), place(BODY, *paras, number=3))
        return deck.raw()

    def edited(self, raw, old, new):
        """Edits the bullet of the last slide; only its words may be another."""
        out = self.derived(raw, set_bullet(4, old, new))
        name = "ppt/slides/slide4.xml"
        before = members(Library(raw).save())
        self.assertEqual({name}, {part for part, data in members(out).items() if data != before[part]})
        return shown(out)[3], members(out)[name].decode()

    def test_a_bullet_beside_an_equation_is_edited(self):
        raw = self.deck(line("Gelir"), self.MATH)
        words, xml = self.edited(raw, "Gelir", "Ciro")
        self.assertEqual(["Yeni sayfa", "Ciro"], words[:2])
        self.assertIn(">x+y</", xml)
        for guess in ("Alan x+y", "Alan ", "Alan"):
            self.assertIsInstance(derive(raw, [set_bullet(4, guess, "x")]), str)

    def test_a_paragraph_with_a_picture_bullet_is_edited(self):
        dot = '<a:pPr marL="342900"><a:buBlip><a:blip><a:extLst><a:ext uri="{1}"/></a:extLst></a:blip></a:buBlip></a:pPr>'
        words, xml = self.edited(self.deck(line("Gelir", before=dot), line("Gider")), "Gelir", "Ciro")
        self.assertEqual(["Yeni sayfa", "Ciro", "Gider"], words)
        self.assertEqual(1, xml.count("<a:buBlip>"))

    def test_a_run_with_an_extension_list_is_edited(self):
        for look in ('<a:rPr lang="tr-TR"><a:extLst><a:ext uri="{2}"/></a:extLst></a:rPr>', '<a:rPr lang="tr-TR" bmk="_Toc1"/>'):
            raw = self.deck(line("Gelir", look=look))
            words, xml = self.edited(raw, "Gelir", "Ciro")
            self.assertEqual(["Yeni sayfa", "Ciro"], words)
            self.assertEqual(1, xml.count('uri="{2}"') + xml.count('bmk="_Toc1"'))
            self.assertEqual("target_not_plain", derive(raw, [set_bullet(4, "Gelir", "a\nb")]))


class SeveralEditsTest(Case):
    def test_seven_edits_in_one_request_count_the_slides_as_they_are_by_then(self):
        out = self.derived(powerpoint().raw(), set_title(1, "Q1"), set_bullet(2, "Gider", "G"), add(2, "Yeni", "a", "b"),
                           set_bullet(3, "b", "c"), set_cell(4, 1, 1, 1, "M"), move(4, 1), delete(2))
        self.assertEqual([["Sayılar", "M", "Ciro", "Ekim", "120"], ["Hedefler", "Gelir büyüsün", "G", ""],
                          ["Yeni", "a", "c"]], shown(out))

    def test_one_step_that_cannot_be_done_gives_no_deck_at_all(self):
        raw = powerpoint().raw()
        self.assertEqual("target_missing", derive(raw, [set_title(1, "Q1"), set_bullet(2, "yok", "x")]))
        self.assertEqual("Q4 plan", shown(self.derived(raw, set_title(3, "S")))[0][0])


class StopsTest(Case):
    def test_a_deck_that_the_gate_refuses_never_reaches_the_library(self):
        deck = powerpoint()
        deck.put("ppt/vbaProject.bin", "application/vnd.ms-office.vbaProject", b"x")
        deck.link("ppt/presentation.xml", "http://schemas.microsoft.com/office/2006/relationships/vbaProject", "vbaProject.bin")
        with mock.patch(f"{__name__}.Library", side_effect=AssertionError("loaded")):
            self.assertEqual("macro", derive(deck.raw(), [set_title(1, "x")]))

    def test_a_slide_that_another_one_jumps_to_is_not_deleted(self):
        deck = powerpoint()
        jump = deck.link("ppt/slides/slide1.xml", "slide", "slide3.xml")
        kind, text = deck.parts["ppt/slides/slide1.xml"]
        look = f'<a:rPr><a:hlinkClick r:id="{jump}" action="ppaction://hlinksldjump"/></a:rPr>'
        deck.put("ppt/slides/slide1.xml", kind, text.replace(line("Salih"), line("git", look=look)))
        self.assertEqual("slide_in_use", derive(deck.raw(), [delete(3)]))
        self.assertEqual("Sayılar", shown(self.derived(deck.raw(), move(3, 1)))[0][0])

    def test_after_a_restart_in_the_middle_the_same_request_gives_the_same_deck(self):
        steps = [set_title(1, "Q1"), add(1, "Yeni", "a"), delete(3)]
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder, NAME), Path(folder, "yeni.pptx")
            source.write_bytes(powerpoint().raw())
            whole = self.derived(source.read_bytes(), *steps)
            target.write_bytes(whole[:len(whole) // 2])  # it stops while it writes
            self.assertIsInstance(office_zip.check(target.read_bytes(), target.name), office_zip.Refused)
            target.write_bytes(self.derived(source.read_bytes(), *steps))
            self.assertEqual("pptx", office_zip.check(target.read_bytes(), target.name))
            self.assertEqual(members(whole), members(target.read_bytes()))
            self.assertEqual([["Q1", "Salih"], ["Yeni", "a"], ["Sayılar", "Ay", "Ciro", "Ekim", "120"]],
                             shown(target.read_bytes()))


if __name__ == "__main__":
    unittest.main()
