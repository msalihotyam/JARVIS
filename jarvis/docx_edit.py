"""Apply edit steps to a loaded Word document that the caller hands in (V2 AC5, slice DOCXEDIT1).

Pure: no library import, no file, no network, no log. Of the document only document.element.body is changed,
an lxml or ElementTree element; the styles part is only read, for the styles that hide text. Headers, footers,
footnotes and comments are other parts: they are neither read nor changed here, and tracked changes in them are
not seen.

A step is one plain dict with exactly these keys:
  {"op": "replace_text", "find": text, "text": text}             text may be "" to take the words out
  {"op": "add_paragraph", "after": paragraph, "text": text, "format": "same" or "plain"}
  {"op": "delete_paragraph", "paragraph": paragraph}
  {"op": "set_cell", "table": 1, "row": 1, "column": 1, "text": text}
"find" is a piece of text inside one paragraph; "after" and "paragraph" are the whole text of a paragraph.
Each must occur exactly once in the body, tables, content controls and text boxes included; a place that only
looks the same (other blanks, characters that do not show, small letters shown as capitals, an accent in a character
of its own, a symbol, a note number or a list number where the text has a character or a number) counts too. Tables are
counted from 1 in document order; a table inside a table or a text box is not counted. Later steps see
earlier ones. In all texts "\\n" is a line break inside the paragraph and "\\t" a tab.

A replacement takes the format of the first run it touches; every other run keeps its text and format. A new
paragraph with format "same" copies paragraph and character format of the named one, "plain" has none.
Only plain text is edited. A target is refused when the edit would touch a field result, a content control, a
text box, a picture, a note or comment mark, a bookmark or a section end. A paragraph that holds text of
another kind (an equation, a field code, the position of a picture) or hidden text is no target at all; that
text still counts when a name has to be unique. Nor is one with a note mark of its own text, or one with a field in
the code of another field: that is refused as "nested_field". set_cell also refuses a row with a merged cell; the
other steps edit the text in the first cell of a merge like any other.

This editor reads only plain documents. Before the first step the whole body, and what the styles part says
about it, is held against the closed list below. A document with anything else in it is refused as a whole, for
instance with a drop cap or a text frame, a phonetic guide, a paragraph mark that does not show, a paragraph that
ends inside a field, a field that Word will fill anew or whose result it does not show, or text in the later cells
of a merge. See _check(), _hidden_styles(), _Paragraph and _Editor.

apply_steps() never raises. The steps run on a copy of the body, and the result is put in place in one go at
the end, so a refusal, EDIT_FAILED included, leaves the document as it was. After success the body element is
the same object, but paragraphs and tables the caller took from it before are no longer part of it.
"""

import copy
import re
import unicodedata
from dataclasses import dataclass

MAX_STEPS = 200
MAX_TEXT = 20_000  # characters of one text in a step
MAX_TOTAL_CHARS = 500_000  # characters of all texts in one call
MAX_ELEMENTS = 1_000_000  # XML elements in the body
MAX_DEPTH = 200  # nesting of XML elements in the body
MAX_FIELDS = 20  # fields in one another

BAD_DOCUMENT = "bad_input:document"
BAD_STEPS = "bad_input:steps"
BAD_STEP = "bad_input:step"
BAD_TEXT = "bad_input:text"
BAD_FORMAT = "bad_input:format"
BAD_POSITION = "bad_input:position"
UNKNOWN_STEP = "unknown_step"
TOO_MANY_STEPS = "too_many_steps"
TOO_MANY_CHARS = "too_many_chars"
DOCUMENT_TOO_LARGE = "document_too_large"
TRACKED_CHANGES = "tracked_changes"
TARGET_MISSING = "target_missing"
TARGET_NOT_UNIQUE = "target_not_unique"
TARGET_NOT_PLAIN = "target_not_plain"
NESTED_FIELD = "nested_field"
MERGED_CELL = "merged_cell"
PARAGRAPH_NEEDED = "paragraph_needed"
EDIT_FAILED = "edit_failed"

_TEXT_KEYS = {  # op -> its text keys; True when the text may be empty
    "replace_text": {"find": False, "text": True},
    "add_paragraph": {"after": False, "text": False},
    "delete_paragraph": {"paragraph": False},
    "set_cell": {"text": True},
}
_OTHER_KEYS = {"add_paragraph": {"format"}, "set_cell": {"table", "row", "column"}}
_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_BREAKS = re.compile("([\n\t])")
_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_SPACES = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
    "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
    "wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "dgm": "http://schemas.openxmlformats.org/drawingml/2006/diagram",
    "w14": "http://schemas.microsoft.com/office/word/2010/wordml",
    "w15": "http://schemas.microsoft.com/office/word/2012/wordml",
    "wp14": "http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing",
    "wps": "http://schemas.microsoft.com/office/word/2010/wordprocessingShape",
    "wpg": "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup",
    "wpc": "http://schemas.microsoft.com/office/word/2010/wordprocessingCanvas",
    "a14": "http://schemas.microsoft.com/office/drawing/2010/main",
    "a16": "http://schemas.microsoft.com/office/drawing/2014/main",
    "asvg": "http://schemas.microsoft.com/office/drawing/2016/SVG/main",
    "v": "urn:schemas-microsoft-com:vml",
    "o": "urn:schemas-microsoft-com:office:office",
    "w10": "urn:schemas-microsoft-com:office:word",
}
_W, _W14, _M = (f"{{{_SPACES[prefix]}}}" for prefix in ("w", "w14", "m"))
_STYLES = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"
_BLANK = " \t\r\n"  # what XML calls white space; a no-break space is text


def _w(names):
    """The tags of these element names; a name without a prefix is one of w."""
    parts = (name.rpartition(":") for name in names.split())
    return frozenset(f"{{{_SPACES[prefix or 'w']}}}{name}" for prefix, _, name in parts)


(_ALTERNATE,) = _w("mc:AlternateContent")
_TRACKED = frozenset(
    space + name
    for space in (_W, _W14)
    for name in (
        "ins del moveFrom moveTo moveFromRangeStart moveToRangeStart rPrChange pPrChange sectPrChange "
        "tblPrChange tblPrExChange tblGridChange trPrChange tcPrChange numberingChange cellIns cellDel cellMerge "
        "customXmlInsRangeStart customXmlDelRangeStart customXmlMoveFromRangeStart customXmlMoveToRangeStart "
        "moveFromRangeEnd moveToRangeEnd customXmlInsRangeEnd customXmlDelRangeEnd customXmlMoveFromRangeEnd "
        "customXmlMoveToRangeEnd conflictIns conflictDel customXmlConflictInsRangeStart "
        "customXmlConflictInsRangeEnd customXmlConflictDelRangeStart customXmlConflictDelRangeEnd"
    ).split()
)
_PLAIN_PLACES = _w("body tbl tr tc")  # a paragraph can be edited when all its ancestors are of these
_BLOCKS = _w("p tbl sdt customXml")
_NO_CONTENT = _w("pPr rPr proofErr lastRenderedPageBreak")
_CHARS = {_W + "tab": "\t", _W + "ptab": "\t", _W + "br": "\n", _W + "cr": "\n", _W + "noBreakHyphen": "-"}
_CHARS[_W + "sym"] = "\ufffd"  # a picture character, see _SYMBOL: it has a place in the text, but no edit may touch it
# tag -> the values that merge nothing
_MERGED = {_W + "gridSpan": ("1",), _W + "gridBefore": ("0",), _W + "gridAfter": ("0",)}
_MERGED.update(dict.fromkeys(_w("vMerge hMerge"), ()))
_NOTES = _w("footnoteReference endnoteReference")
_FORMATS = _w("pPr rPr tcPr trPr tblPr tblPrEx tblGrid")  # each stands once in its parent
_FORMAT_FIRST = _w("p r tc tr")  # their format stands before everything else
_ROWS = _w("tr sdt customXml")  # what holds the rows of a table; its format stands before them
_PICTURES = _w("drawing pict object")
# The text in these elements of a picture is a position, a size or a setting, no word.
_PICTURE_TEXT = _w(
    "wp:posOffset wp:align wp14:pctWidth wp14:pctHeight wp14:pctPosHOffset wp14:pctPosVOffset "
    "o:FieldCodes o:LinkType o:LockedField"
)
_TEXTS = _w("instrText m:t") | _PICTURE_TEXT  # with w:t all elements that may hold text
_CAPITALS = _w("caps smallCaps")
_STYLE_NAMES = _w("pStyle rStyle tblStyle")
_RUNS = (_W + "r", _M + "r")
_NOT_HIDDEN = ("0", "false", "off")  # values that switch w:vanish off

# The closed list. An element that is not named here, or stands where it is not named, stops the document. Never
# add one that joins paragraphs, hides text or shows it in another order or place than the XML has it.
_RANGES = "bookmarkStart bookmarkEnd commentRangeStart commentRangeEnd permStart permEnd proofErr "
_INLINE = "r hyperlink fldSimple smartTag sdt customXml m:oMath m:oMathPara mc:AlternateContent " + _RANGES
_DRAWN = (
    "txbxContent mc:AlternateContent wp:inline wp:anchor wp:extent wp:effectExtent wp:docPr wp:cNvGraphicFramePr "
    "wp:simplePos wp:positionH wp:positionV wp:posOffset wp:align wp:wrapNone wp:wrapSquare wp:wrapTight "
    "wp:wrapThrough wp:wrapTopAndBottom wp:wrapPolygon wp:start wp:lineTo wp14:sizeRelH wp14:sizeRelV "
    "wp14:pctWidth wp14:pctHeight wp14:pctPosHOffset wp14:pctPosVOffset a:graphic a:graphicData "
    "a:graphicFrameLocks a:picLocks a:spLocks a:grpSpLocks a:cxnSpLocks a:hlinkClick a:hlinkHover a:extLst a:ext "
    "a:blip a:stretch a:fillRect a:srcRect a:tile a:xfrm a:off a:chOff a:chExt a:prstGeom a:avLst a:gd "
    "a:custGeom a:gdLst a:ahLst a:cxnLst a:cxn a:pos a:rect a:pathLst a:path a:moveTo a:lnTo a:cubicBezTo "
    "a:quadBezTo a:arcTo a:close a:pt a:ln a:noFill a:solidFill a:gradFill a:gsLst a:gs a:lin a:pattFill a:fgClr "
    "a:bgClr a:prstDash a:round a:bevel a:miter a:headEnd a:tailEnd a:srgbClr a:schemeClr a:sysClr a:prstClr "
    "a:alpha a:lumMod a:lumOff a:shade a:tint a:satMod a:effectLst a:outerShdw a:lnRef a:fillRef a:effectRef "
    "a:fontRef a:noAutofit a:spAutoFit a:normAutofit a:prstTxWarp a14:useLocalDpi a14:compatExt a16:creationId "
    "asvg:svgBlip pic:pic pic:nvPicPr pic:cNvPr pic:cNvPicPr pic:blipFill pic:spPr pic:style wps:wsp wps:cNvPr "
    "wps:cNvSpPr wps:cNvCnPr wps:spPr wps:style wps:txbx wps:bodyPr wpg:wgp wpg:cNvPr wpg:cNvGrpSpPr "
    "wpg:grpSpPr wpg:grpSp wpc:wpc wpc:bg wpc:whole c:chart dgm:relIds v:shape v:shapetype v:rect v:oval v:line "
    "v:roundrect v:polyline v:group v:formulas v:f v:path v:handles v:h v:stroke v:fill v:shadow v:imagedata "
    "v:textbox o:lock o:OLEObject o:LinkType o:LockedField o:FieldCodes w10:wrap w10:anchorlock w10:bordertop "
    "w10:borderleft w10:borderbottom w10:borderright"
)
_IN_PLACE = {  # kind of place -> what may stand there
    "block": _w("p tbl sdt customXml mc:AlternateContent " + _RANGES),
    "choice": _w("p sdt customXml " + _RANGES),  # blocks in alternatives: a table there would be counted twice
    "row": _w("tr sdt customXml " + _RANGES),
    "cell": _w("tc sdt customXml " + _RANGES),
    "inline": _w(_INLINE),
    "run": _w(
        "t tab ptab br cr noBreakHyphen softHyphen sym fldChar instrText drawing pict object footnoteReference "
        "endnoteReference commentReference lastRenderedPageBreak mc:AlternateContent"
    ),
    "picture": _w(_DRAWN),
}
_KINDS = {_W + "tbl": "row", _W + "tr": "cell", _W + "p": "inline", _W + "r": "run"}  # tag -> the place it opens
_KINDS.update(dict.fromkeys(_w("body tc txbxContent"), "block") | dict.fromkeys(_PICTURES, "picture"))
# These hold what may stand in the place where they stand themselves.
_THROUGH = _w("sdtContent customXml hyperlink fldSimple smartTag mc:Choice mc:Fallback") | (
    _w(_DRAWN) - _w("txbxContent mc:AlternateContent") - _PICTURE_TEXT
)
_BORDERS = "top left bottom right start end insideH insideV tl2br tr2bl"
_DOC_PART = "docPartGallery docPartCategory docPartUnique"
_INSIDE = {  # tag -> what may stand in it, besides what its place allows
    "body": "sectPr",
    "tbl": "tblPr tblGrid",
    "tr": "tblPrEx trPr",
    "tc": "tcPr",
    "p": "pPr",
    "r": "rPr",
    "customXml": "customXmlPr",
    "smartTag": "smartTagPr",
    "customXmlPr": "placeholder showingPlcHdr attr",
    "smartTagPr": "attr",
    "mc:AlternateContent": "mc:Choice mc:Fallback",
    "sdt": "sdtPr sdtEndPr sdtContent",
    "m:oMathPara": "m:oMathParaPr m:oMath",
    "m:oMathParaPr": "m:jc",
    "m:oMath": "m:r",  # one line only: a fraction, a root, an index stack their text
    "m:r": "m:rPr rPr m:t",
    "m:rPr": "m:sty m:scr m:nor m:lit",
    "pPr": "pStyle keepNext keepLines pageBreakBefore widowControl numPr suppressLineNumbers pBdr shd tabs "
    "suppressAutoHyphens kinsoku wordWrap overflowPunct topLinePunct autoSpaceDE autoSpaceDN bidi adjustRightInd "
    "snapToGrid spacing ind contextualSpacing mirrorIndents jc textDirection textAlignment outlineLvl divId "
    "cnfStyle rPr sectPr",
    "rPr": "rStyle rFonts b bCs i iCs caps smallCaps strike dstrike outline shadow emboss imprint noProof "
    "snapToGrid color spacing w kern position sz szCs highlight u effect bdr shd vertAlign rtl cs em lang vanish "
    "w14:ligatures w14:numForm w14:numSpacing w14:stylisticSets w14:cntxtAlts",
    "numPr": "ilvl numId",
    "pBdr": "top left bottom right between bar",
    "tabs": "tab",
    "w14:stylisticSets": "w14:styleSet",
    "tblPr": "tblStyle tblpPr tblOverlap tblStyleRowBandSize tblStyleColBandSize tblW jc tblCellSpacing tblInd "
    "tblBorders shd tblLayout tblCellMar tblLook tblCaption tblDescription",
    "tblPrEx": "tblW jc tblCellSpacing tblInd tblBorders shd tblLayout tblCellMar tblLook",
    "tblGrid": "gridCol",
    "trPr": "cnfStyle divId gridBefore gridAfter wBefore wAfter cantSplit trHeight tblHeader tblCellSpacing jc",
    "tcPr": "cnfStyle tcW gridSpan hMerge vMerge tcBorders shd noWrap tcMar textDirection tcFitText vAlign hideMark",
    "tblBorders": _BORDERS,
    "tcBorders": _BORDERS,
    "tblCellMar": _BORDERS,
    "tcMar": _BORDERS,
    "sectPr": "headerReference footerReference footnotePr endnotePr type pgSz pgMar paperSrc pgBorders lnNumType "
    "pgNumType cols formProt vAlign noEndnote titlePg textDirection bidi rtlGutter docGrid printerSettings "
    "w15:footnoteColumns",
    "footnotePr": "pos numFmt numStart numRestart",
    "endnotePr": "pos numFmt numStart numRestart",
    "pgBorders": _BORDERS,
    "cols": "col",
    "sdtPr": "rPr alias tag id lock placeholder temporary showingPlcHdr dataBinding w15:dataBinding text richText "
    "date dropDownList comboBox picture docPartObj docPartList equation citation bibliography group tabIndex "
    "label w14:checkbox w15:color w15:appearance w15:repeatingSection w15:repeatingSectionItem",
    "sdtEndPr": "rPr",
    "placeholder": "docPart",
    "date": "dateFormat lid storeMappedDataAs calendar",
    "dropDownList": "listItem",
    "comboBox": "listItem",
    "docPartObj": _DOC_PART,
    "docPartList": _DOC_PART,
    "w14:checkbox": "w14:checked w14:checkedState w14:uncheckedState",
}
_INSIDE = {tag: _w(names) for name, names in _INSIDE.items() for tag in _w(name)}
_PROPERTIES = _w("pPr rPr tblPr tblPrEx trPr tcPr")  # each of their children stands once
# The first word of a field code. Not here: fields that Word shows without a result in the text (SYMBOL, AUTONUM,
# LISTNUM, MACROBUTTON, GOTOBUTTON, form boxes, bar codes) and those that stack or move text (EQ, ADVANCE).
_FIELDS = frozenset(
    (
        "= ADDIN ASK AUTHOR BIBLIOGRAPHY CITATION COMMENTS COMPARE CREATEDATE DATE DOCPROPERTY DOCVARIABLE EDITTIME "
        "EMBED FILENAME FILESIZE FILLIN FORMTEXT HYPERLINK IF INCLUDEPICTURE INCLUDETEXT INDEX INFO KEYWORDS "
        "LASTSAVEDBY LINK MERGEFIELD MERGEREC MERGESEQ NEXT NOTEREF NUMCHARS NUMPAGES NUMWORDS PAGE PAGEREF "
        "PRINTDATE QUOTE RD REF REVNUM SAVEDATE SECTION SECTIONPAGES SEQ SET SHAPE STYLEREF SUBJECT TA TC TEMPLATE "
        "TIME TITLE TOA TOC USERADDRESS USERINITIALS USERNAME XE"
    ).split()
)
_SILENT = frozenset("ASK NEXT RD SET TA TC XE".split())  # Word does not show a result of these
_FIELD_NAME = re.compile(r"\s*(=|[A-Za-z]+(?![^\s\\]))")


# What looks the same on the page: characters that do not show, blanks and hyphens of another kind.
_LOOK = dict.fromkeys([0xAD, 0x34F, 0x61C, 0x180E, *range(0x200B, 0x2010), *range(0x202A, 0x202F), 0xFEFF])
_LOOK |= dict.fromkeys([*range(0x2060, 0x2070), *range(0xFE00, 0xFE10)])
_LOOK |= dict.fromkeys([0xA0, *range(0x2000, 0x200B), 0x202F, 0x205F, 0x3000], " ") | {0x2010: "-", 0x2011: "-"}
_REORDER = re.compile("[\u202d\u202e]")  # show the text after them in another order
# Signs for what Word shows but the body does not say. No XML text can hold the two marks.
_SYMBOL, _NOTE, _LABEL = "\ufffd", "\uffff", "\ufffe"
_NUMBER = re.compile(r"(?<![0-9])([0-9]{1,5})(?![0-9])")  # may be the number of a note; Word counts to 32767
# An amount, a range of years or a date at the start of a text is no list number, but only as a whole word: after it
# come signs that close it, then a blank or the end. Any other form may be a list number, so the edit is refused.
_WHOLE = r"[.,;:!?)\]}\"\u201c\u201d\u203a\u2026\xbb]*(?!\S)"
_AMOUNT = re.compile(
    r"\(?(?:[0-9]+\.[0-9]+\s*(?:[Kkm]?g|KG|[ckm]?m|m?l)"  # a weight or a measure, as in "2.1000 kg"
    r"|(?:[0-9]{1,3}(?:\.[0-9]{3})+|[0-9]+),[0-9]+\s*(?:(?i:[km]?g|[ckm]?m|m?l|tl)|[%\u20ac$\u20ba])"  # "1.000,5 kg"
    r"|[12][0-9]{3}\s*[-\u2013\u2014/]\s*(?:[0-9]{2}|[12][0-9]{3}))" + _WHOLE  # "2024-2025", "2024-25"
)
_DATES = tuple(
    re.compile(r"\(?" + form + _WHOLE)
    for form in (
        r"(?P<day>[0-9]{1,2})\.(?P<month>[0-9]{1,2})\.(?P<year>(?:19|20)[0-9]{2})",  # "12.03.2024"
        r"(?P<day>[0-9]{1,2})([-/])(?P<month>[0-9]{1,2})\2(?P<year>(?:19|20)?[0-9]{2})",  # "12/03/2024", "12-03-24"
        r"(?P<year>[12][0-9]{3})([-/])(?P<month>[0-9]{2})\2(?P<day>[0-9]{2})",  # "2024-03-12"
    )
)
_LIST_NUMBER = re.compile(  # the start of a text that may be the number, letter or bullet of a list
    r"\(?(?![0-9]{4,5}\s)"  # a year or an amount, as in "2024 budget": no list writes such a number without a sign
    r"[0-9]{1,5}(?![0-9])(?:\.[0-9]{1,5}(?![0-9]))*[.)]?\s*"
    r"|\(?(?:[A-Za-z]|[ivxlcdmIVXLCDM]+)[.)]\s*"
    r"|[^\w\s.,;:!?%)\]}'\"\u2019\u201d\u2026\xbb]\s+"  # no sign that ends a word or a sentence
)


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Edited:
    steps: int


class _Stop(Exception):
    """Internal: carries one closed reason code, never input text."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _raw(node):
    """The text of the element itself. python-docx gives w:p, w:r and w:hyperlink a .text of their joined
    content, so this asks the class that first defined .text: the one of lxml or ElementTree."""
    own = None
    for kind in type(node).__mro__:
        own = kind.__dict__.get("text", own)
    return (own.__get__(node) if hasattr(own, "__get__") else node.text) or ""


def _vanish(holder):
    """What w:vanish says in the w:rPr of this run or style: hidden, not hidden, or None without one."""
    style = holder.find(_W + "rPr")
    marks = [] if style is None else [mark.get(_W + "val") for mark in style.iter(_W + "vanish")]
    return any(mark not in _NOT_HIDDEN for mark in marks) if marks else None


def _capitals(holder):
    """True when this run, style or the document defaults show small letters as capitals."""
    return any(mark.tag in _CAPITALS and mark.get(_W + "val") not in _NOT_HIDDEN for mark in holder.iter())


def _look(text, capitals):
    """The text as it looks on the page; the Turkish capital I with a dot counts as the one without."""
    text = unicodedata.normalize("NFC", text.translate(_LOOK))
    return unicodedata.normalize("NFC", text.upper()).replace("\u0130", "I") if capitals else text


def _within_character(text, at):
    """True when this place is between a letter and its accent, or between other parts of one character."""
    before, after = text[:at].translate(_LOOK), text[at:].translate(_LOOK)
    joined, *parts = (unicodedata.normalize("NFC", part) for part in (before + after, before, after))
    return bool(before and after) and (unicodedata.combining(after[0]) > 0 or joined != "".join(parts))


def _dated(look):
    """True when this text starts with a date of the calendar."""
    found = next(filter(None, (form.match(look) for form in _DATES)), None)
    if found is None:
        return False
    year, month, day = (int(found[name]) for name in ("year", "month", "day"))
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)  # "00" is the year 2000
    return 1 <= month <= 12 and 1 <= day <= (31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[month - 1]


def _pattern(look, whole):
    """Finds this text, as _look gives it, in the signed readings of a paragraph: a symbol may be any character, the
    mark of a note a number beside letters or in brackets, the mark of a list the number at the start. At each place
    only one way can match, so a search never tries one twice."""
    noted = any(char.isalpha() or char in "([" for char in look)

    def signed(text):
        parts = _NUMBER.split(text) if noted else [text]  # every second one is a number
        for index, part in enumerate(parts):
            chars = "".join(char if char.isspace() else f"[{re.escape(char)}{_SYMBOL}]" for char in part)
            yield f"(?:{chars}|{_NOTE})" if index % 2 else chars

    label = None if _AMOUNT.match(look) or _dated(look) else _LIST_NUMBER.match(look)
    if label and look[label.end() :]:
        found = f"(?:{''.join(signed(label[0]))}|{_LABEL}){''.join(signed(look[label.end() :]))}"
    else:
        found = "".join(signed(look))
    return re.compile(rf"\A{_LABEL}?{found}\Z" if whole else found)


@dataclass(frozen=True)
class _Styles:
    """What the styles say, each a map from style id to a truth value. listed[None] is the default paragraph style."""

    hides: dict  # hides text
    large: dict  # shows small letters as capitals
    listed: dict  # makes the paragraph an item of a list
    shown: bool  # small letters may show as capitals anywhere


def _numbered(holder):
    """True or False when the w:pPr of this style or paragraph puts it into a list or takes it out, else None."""
    number = holder.find(f"{_W}pPr/{_W}numPr/{_W}numId")
    return None if number is None else number.get(_W + "val") != "0"


def _hidden_styles(document, used):
    """The _Styles of the document. A style hides text by its own w:vanish or the nearest one along w:basedOn; one with
    its own that is based on a hiding one is unsure, as Word may toggle it, and stops the document when it is in use. A
    chain that is circular or leads nowhere stops the document. So do alternatives in the styles, document defaults and a
    default style that hide text, a table style in use that hides the text of some cells, and a style in use that
    has something that is not on the closed list, itself or along w:basedOn. used: the style ids in the body."""
    hides, listed = {None: False}, {None: False}
    try:
        root = document.part.part_related_by(_STYLES).element  # document.styles would add a missing part
    except KeyError:  # the document has no styles
        return _Styles({}, {}, {}, False)
    found = root.findall(_W + "style")
    styles = {style.get(_W + "styleId"): style for style in found}
    if root.tag != _W + "styles" or len(styles) < len(found) or None in styles:
        raise _Stop(BAD_DOCUMENT)
    if any(type(child.tag) is str and child.tag not in _w("docDefaults latentStyles style") for child in root):
        raise _Stop(TARGET_NOT_PLAIN)
    if next(root.iter(_ALTERNATE), None) is not None:
        raise _Stop(TARGET_NOT_PLAIN)
    refused = {None: False}
    capitals = {None: False}
    for name in styles:
        chain = {}
        while name not in hides:
            if name in chain or name not in styles:
                raise _Stop(BAD_DOCUMENT)
            chain[name] = _vanish(styles[name])
            base = styles[name].find(_W + "basedOn")
            name = None if base is None else base.get(_W + "val", "")
        hidden, bad, large, item = hides[name], refused[name], capitals[name], listed[name]
        for link in reversed(chain):
            style = styles[link]
            bad = bad or (hidden and chain[link] is not None)
            hides[link] = hidden = hidden if chain[link] is None else chain[link]
            capitals[link] = large = large or _capitals(style)
            own = _numbered(style)
            listed[link] = item = item if own is None else own
            table = style.get(_W + "type") == "table"
            refused[link] = bad = bad or _strange_style(style) or (table and any(map(_vanish, style.iter())))
    shown = any(map(_capitals, root.findall(_W + "docDefaults")))
    for name, style in styles.items():
        default = style.get(_W + "default", "0") not in _NOT_HIDDEN
        if (default or name in used) and refused[name] or default and hides[name]:
            raise _Stop(TARGET_NOT_PLAIN)
        kind = style.get(_W + "type", "paragraph")
        shown = shown or (default or (name in used and kind == "table")) and capitals[name]
        if default and kind == "paragraph":
            listed[None] = listed[name]
    for defaults in root.findall(_W + "docDefaults"):
        if _strange_style(defaults) or any(map(_vanish, defaults.iter())):
            raise _Stop(TARGET_NOT_PLAIN)
    return _Styles(hides, capitals, listed, shown)


def _strange_style(style):
    """True when a format in this style or in the document defaults is not on the closed list."""
    for node in style.iter():
        tags = [child.tag for child in node if type(child.tag) is str]
        if node.tag in _PROPERTIES and (len(set(tags)) < len(tags) or not _INSIDE[node.tag].issuperset(tags)):
            return True
        if tags.count(_W + "pPr") > 1 or tags.count(_W + "rPr") > 1:
            return True
    return False


def _check_field(code, result):
    """Stops at a field that is not on the closed list, that has a result which Word does not show, or that has none
    where Word shows one."""
    name = _FIELD_NAME.match(code)
    if name is None or name[1].upper() not in _FIELDS or result == (name[1].upper() in _SILENT):
        raise _Stop(TARGET_NOT_PLAIN)


@dataclass(frozen=True)
class _Piece:
    """Text of one paragraph from one element; node is None when that element is no editable w:t."""

    start: int
    end: int
    node: object
    run: object
    link: int  # 0 outside links, else the number of the link in the paragraph


class _Paragraph:
    """One w:p with its text. styles comes from _hidden_styles(). capitals: small letters may show as capitals.

    text is everything that was read, bare the same without hidden text, text outside w:t and text in the code of
    a field. Where they differ the paragraph is no target. readings are all texts the user may see: with and
    without the equations, and with and without the text in the code of a field. signed are those that have a sign for
    a symbol, a note number or the list number; see _pattern(). Alternatives
    that hold text, an equation or a part of a field have no one reading, also when the other one is empty or
    missing: they stop the document. So does a paragraph that ends inside a field or whose end mark does not show:
    the next one goes on in the same line."""

    def __init__(self, node, parent, plain, styles):
        self.node = node
        self.parent = parent
        self.plain = plain  # stands in the body or a cell, not in a content control or text box
        self.styles = styles
        self.read()

    def read(self):
        self.pieces = []
        self.marks = []  # text positions of things that are no text
        self.open = ""  # a letter for each open field: "c" while its code is read, "r" in its result
        self._codes = []  # for each field whose code is read: its w:instrText, with a sign for all else
        self.nested = False  # a field in the code of another one
        self.own_mark = False  # a note mark that is text of the paragraph
        self.links = 0
        self._parts = []  # text, level (see _visit), stands in the code of a field
        self._length = 0
        self._words = self._field_marks = 0  # how many were read so far
        self._pictures = 0  # how many are open; see _PICTURE_TEXT
        style = self.node.find(f"{_W}pPr/{_W}pStyle")
        name = None if style is None else style.get(_W + "val")
        self._hidden = self.styles.hides.get(name, False)  # by its own style
        self.capitals = self.styles.large.get(name, False)
        listed = _numbered(self.node)
        if listed is None:
            listed = self.styles.listed.get(name, self.styles.listed.get(None, False))
        for child in self.node:
            self._visit(child, None, 0, self.plain, 0)
        self.text, self.bare = self._reading((0, 1, 2), True), self._reading((0,), False)
        levels = ((0,), (0, 1), (0, 1, 2))
        self.readings = {self._reading(some, code) for some in levels for code in (False, True)}
        signed = (_LABEL * listed + self._reading(some, False) for some in ((0, 3), (0, 1, 3)))
        # two notes side by side look like one number
        signed = {re.sub(f"{_NOTE}+", _NOTE, reading) for reading in signed}
        self.signed = {reading for reading in signed if any(sign in reading for sign in (_SYMBOL, _NOTE, _LABEL))}
        self._looks = {}
        mark = self.node.find(_W + "pPr")  # its w:rPr is the format of the end mark
        if self.open or (mark is not None and self._hides(mark)):  # the next paragraph goes on with it
            raise _Stop(TARGET_NOT_PLAIN)

    def _reading(self, levels, code):
        return "".join(text for text, level, in_code in self._parts if level in levels and (code or not in_code))

    def _hides(self, run):
        """The level of the text in this run, or of the end mark for w:pPr. Its own w:vanish wins; two styles that
        hide undo each other."""
        own = _vanish(run)
        if own is not None:
            return 2 if own else 0
        style = run.find(f"{_W}rPr/{_W}rStyle")
        return (0, 2, 1)[self._hidden + (style is not None and self.styles.hides.get(style.get(_W + "val"), False))]

    def _add(self, text, node, run, link, level, code=False):
        if text and self.open.endswith("c"):
            self._codes[-1] += text if code else _SYMBOL
        self.pieces.append(_Piece(self._length, self._length + len(text), node, run, link))
        self._parts.append((text, level, "c" in self.open))
        self._length += len(text)

    def _visit(self, node, run, link, plain, level):
        """level: 0 the user sees the text, 1 may see it (an equation), 2 does not (hidden text, a position). 3 is only
        for the sign of a note number."""
        tag = node.tag
        if type(tag) is not str or tag in _NO_CONTENT or tag == _W + "p":  # a text box has its own entries
            return
        if tag == _W + "t":
            text = _raw(node).replace("\n", " ").replace("\r", " ")  # Word shows a line end here as a blank
            if _REORDER.search(text):
                raise _Stop(TARGET_NOT_PLAIN)
            self._words += bool(text)
            self._add(text, node if plain and not self.open else None, run, link, level)
            return
        if tag in _CHARS:
            # a symbol, or a page or column break
            if tag == _W + "sym" or node.get(_W + "type", "textWrapping") != "textWrapping":
                self.marks.append(self._length)
            self._words += 1
            self._add(_CHARS[tag], None, run, link, level, tag != _W + "sym")
            return
        if tag == _W + "instrText" and "c" not in self.open:  # no code of a field
            raise _Stop(TARGET_NOT_PLAIN)
        other, equation = _raw(node) if tag in _TEXTS else "", tag.startswith(_M)
        self._words += equation or bool(other and not (self._pictures and tag in _PICTURE_TEXT))
        if other:  # an equation, a field code, the position of a picture
            self._add(other, None, run, link, max(level, 1) if tag == _M + "t" else 2, tag == _W + "instrText")
        if tag in _RUNS:
            level = max(level, self._hides(node))
        if tag == _W + "r":
            run = node
            style = node.find(f"{_W}rPr/{_W}rStyle")
            large = style is not None and self.styles.large.get(style.get(_W + "val"), False)
            self.capitals = self.capitals or large or any(map(_capitals, node.findall(_W + "rPr")))
        elif tag == _W + "hyperlink":
            self.links += 1
            link = self.links
        else:
            self.marks.append(self._length)
            plain = False
            if tag in _NOTES:
                if node.get(_W + "customMarkFollows", "0") not in _NOT_HIDDEN:
                    self.own_mark = True
                elif level == 0:
                    self._parts.append((_NOTE, 3, "c" in self.open))
            if node.get(_W + "dirty", "0") not in _NOT_HIDDEN:  # Word fills this field anew
                raise _Stop(TARGET_NOT_PLAIN)
            if tag == _W + "fldChar":
                self._field_marks += 1
                kind = node.get(_W + "fldCharType")
                if kind == "begin" and len(self.open) < MAX_FIELDS:
                    if self.open.endswith("c"):
                        self._codes[-1] += _SYMBOL
                    self.open += "c"
                    self._codes.append("")
                elif self.open.endswith("c") and kind in ("separate", "end"):
                    _check_field(self._codes.pop(), kind == "separate")
                    self.open = self.open[:-1] + ("r" if kind == "separate" else "")
                elif self.open and kind == "end":
                    self.open = self.open[:-1]
                else:
                    raise _Stop(TARGET_NOT_PLAIN)
            elif tag == _W + "fldSimple":
                _check_field(node.get(_W + "instr", ""), len(node) > 0)
            self.nested |= "c" in (self.open if tag == _W + "fldSimple" else self.open[:-1])
        before = self._words, self._field_marks
        self._pictures += tag in _PICTURES
        for child in node:
            self._visit(child, run, link, plain, level)
        self._pictures -= tag in _PICTURES
        if tag == _ALTERNATE and (self._words, self._field_marks) != before:
            raise _Stop(TARGET_NOT_PLAIN)

    def places(self, text, whole, capitals, pattern):
        """How often this text, as _look gives it, can be seen here, two standing for more; whole: as all of the
        paragraph. pattern() gives the _pattern() of the text, for the signed readings. The looks of the readings are
        kept until the next read(), as each step asks every paragraph."""
        if capitals not in self._looks:
            kinds = self.readings, self.signed
            self._looks[capitals] = [{_look(reading, capitals) for reading in kind} for kind in kinds]
        most = 0
        plain, signed = self._looks[capitals]
        for reading in signed:
            found = pattern().search(reading)
            if found:
                most = max(most, 1 + (not whole and pattern().search(reading, found.start() + 1) is not None))
        for reading in plain:
            first = reading.find(text)
            if whole:
                most = max(most, reading == text)
            elif first >= 0:
                most = max(most, 1 + (reading.find(text, first + 1) >= 0))
        return most

    def check(self):
        """Stops when this paragraph is no target at all."""
        if self.nested:
            raise _Stop(NESTED_FIELD)
        if self.text != self.bare or self.own_mark:
            raise _Stop(TARGET_NOT_PLAIN)

    def only_text(self):
        """True when nothing but text would be lost with the content of this paragraph."""
        return (
            self.plain
            and self.text == self.bare
            and not self.marks
            and self.node.find(f"{_W}pPr/{_W}sectPr") is None
            and not any(type(child.tag) is not str for child in self.node.iter())
        )


def _listed(node, allowed):
    """False when something directly in this element is not on the closed list, or is there in a wrong way. allowed:
    the tags that may stand in it."""
    tag, text = node.tag, _raw(node)
    if tag == _W + "t":
        # Word drops outer blanks that are not marked
        return not len(node) and (text == text.strip(_BLANK) or node.get(_SPACE) == "preserve")
    if tag not in _TEXTS and text.strip(_BLANK):
        return False
    seen = set()
    for child in node:
        if (child.tail or "").strip(_BLANK):
            return False
        if type(child.tag) is not str:  # a comment or processing instruction
            continue
        if child.tag not in allowed or (child.tag in seen and tag in _PROPERTIES):
            return False
        if child.tag in _FORMATS and (
            child.tag in seen or seen & _ROWS or (tag in _FORMAT_FIRST and seen - {_W + "tblPrEx"})
        ):  # the steps read the first one
            return False
        seen.add(child.tag)
    return True


def _check(body):
    """The number of elements and the style ids in use. Refuses a body that is too large or too deep, has tracked
    changes or holds something that is not on the closed list. No recursion here."""
    count = 0
    used = set()
    stack = [(body, 1, None)]
    tracked = strange = False
    while stack:
        node, depth, place = stack.pop()
        count += 1
        if count > MAX_ELEMENTS or depth > MAX_DEPTH:
            raise _Stop(DOCUMENT_TOO_LARGE)
        tag = node.tag
        if type(tag) is not str:
            continue
        tracked = tracked or tag in _TRACKED
        if tag in _STYLE_NAMES:
            used.add(node.get(_W + "val"))
        allowed = _INSIDE.get(tag, frozenset())
        if tag in _KINDS or tag in _THROUGH:
            place = _KINDS.get(tag, place)
            allowed |= _IN_PLACE.get(place, frozenset())
        elif tag == _ALTERNATE and place == "block":
            place = "choice"
        strange = strange or not _listed(node, allowed)
        stack.extend((child, depth + 1, place) for child in node)
    if tracked or strange:
        raise _Stop(TRACKED_CHANGES if tracked else TARGET_NOT_PLAIN)
    return count, used


class _Editor:
    """The steps, applied to a private copy of the body."""

    def __init__(self, body, count, styles):
        self.body = body
        self.count = count  # elements of the body, grown by every copy
        self.paragraphs = []
        self.tables = []
        self.styles = styles
        self._collect(body, True, False, False, False)

    def _collect(self, node, plain, in_table, in_paragraph, later):
        """later: in a later cell of a merge. Word does not show what stands there."""
        plain = plain and node.tag in _PLAIN_PLACES
        if node.tag == _W + "tc":
            marks = [mark for merge in _w("vMerge hMerge") for mark in node.findall(f"{_W}tcPr/{merge}")]
            later = later or any(mark.get(_W + "val", "continue") != "restart" for mark in marks)
        for child in node:
            if child.tag == _W + "p":
                self.paragraphs.append(_Paragraph(child, node, plain, self.styles))
                if later and self.paragraphs[-1].text:
                    raise _Stop(TARGET_NOT_PLAIN)
                self._collect(child, False, in_table, True, later)
            else:
                table = child.tag == _W + "tbl"
                if table and not in_table and not in_paragraph:
                    self.tables.append(child)
                self._collect(child, plain, in_table or table, in_paragraph, later)

    def _only_one(self, target, text, whole):
        """Stops when the text can be seen in a second place, also where it only looks the same."""
        places, looks = 0, (_look(text, False), _look(text, True))
        patterns = {}

        def pattern():
            if capitals not in patterns:
                patterns[capitals] = _pattern(looks[capitals], whole)
            return patterns[capitals]

        for entry in self.paragraphs:
            capitals = self.styles.shown or target.capitals or entry.capitals
            places += entry.places(looks[capitals], whole, capitals, pattern)
            if places > 1:
                raise _Stop(TARGET_NOT_UNIQUE)

    def _copy(self, node):
        self.count += sum(1 for _ in node.iter())
        if self.count > MAX_ELEMENTS:
            raise _Stop(DOCUMENT_TOO_LARGE)
        twin = copy.deepcopy(node)
        twin.tail = None
        return twin

    def _named(self, text):
        found = [index for index, entry in enumerate(self.paragraphs) if text in entry.readings]
        if not found:
            raise _Stop(TARGET_MISSING)
        if len(found) > 1:
            raise _Stop(TARGET_NOT_UNIQUE)
        self._only_one(self.paragraphs[found[0]], text, True)
        self.paragraphs[found[0]].check()
        return found[0]

    def replace_text(self, step):
        find = step["find"]
        found = None
        for paragraph in self.paragraphs:
            at = paragraph.text.find(find)
            if at < 0:  # any place is good enough to count it: with more than one reading it is refused below
                at = max(reading.find(find) for reading in paragraph.readings)
            while at >= 0:
                if found:
                    raise _Stop(TARGET_NOT_UNIQUE)
                found = (paragraph, at)
                at = paragraph.text.find(find, at + 1)  # overlapping places count too
        if not found:
            raise _Stop(TARGET_MISSING)
        paragraph, start = found
        self._only_one(paragraph, find, False)
        paragraph.check()
        end = start + len(find)
        if _within_character(paragraph.text, start) or _within_character(paragraph.text, end):
            raise _Stop(TARGET_MISSING)  # the place counted above is another one
        touched = [piece for piece in paragraph.pieces if piece.start < end and piece.end > start]
        if any(piece.node is None for piece in touched):
            raise _Stop(TARGET_NOT_PLAIN)
        if len({piece.link for piece in touched}) > 1:  # half inside a link
            raise _Stop(TARGET_NOT_PLAIN)
        if any(start < mark < end for mark in paragraph.marks):
            raise _Stop(TARGET_NOT_PLAIN)
        first = touched[0]
        old = _raw(first.node)
        for piece in touched[1:]:
            _set_text(piece.node, _raw(piece.node)[end - piece.start :])  # an empty w:t has None
        _fill(first.run, first.node, old[: start - first.start], step["text"], old[end - first.start :])
        paragraph.read()

    def add_paragraph(self, step):
        index = self._named(step["after"])
        named = self.paragraphs[index]
        properties = named.node.find(_W + "pPr")
        if not named.plain:
            raise _Stop(TARGET_NOT_PLAIN)
        if properties is not None and properties.find(_W + "sectPr") is not None:  # would open the next section
            raise _Stop(TARGET_NOT_PLAIN)
        node = self.body.makeelement(_W + "p", {})
        run = self.body.makeelement(_W + "r", {})
        if step["format"] == "same":
            if properties is not None:
                node.append(self._copy(properties))
            source = next((piece.run for piece in named.pieces if piece.end > piece.start), None)
            style = None if source is None else source.find(_W + "rPr")
            if style is not None:
                run.append(self._copy(style))
        node.append(run)
        _write_run(run, step["text"])
        new = _Paragraph(node, named.parent, True, self.styles)
        named.parent.insert(list(named.parent).index(named.node) + 1, node)
        self.paragraphs.insert(index + 1, new)

    def delete_paragraph(self, step):
        index = self._named(step["paragraph"])
        named = self.paragraphs[index]
        if not named.only_text():
            raise _Stop(TARGET_NOT_PLAIN)
        blocks = [child for child in named.parent if child.tag in _BLOCKS]
        tags = [None, *(child.tag for child in blocks), None]
        at = blocks.index(named.node) + 1
        # A cell and the body need a paragraph, also behind their last table; two tables that touch become one.
        if tags.count(_W + "p") == 1 or (tags[at - 1] not in (None, _W + "p") and tags[at + 1] != _W + "p"):
            raise _Stop(PARAGRAPH_NEEDED)
        named.parent.remove(named.node)
        del self.paragraphs[index]

    def set_cell(self, step):
        if step["table"] > len(self.tables):
            raise _Stop(TARGET_MISSING)
        row = _nth(self.tables[step["table"] - 1], "tr", _w("tblPr tblGrid"), step["row"])
        cell = _nth(row, "tc", _w("tblPrEx trPr"), step["column"])
        for part in [row.find(_W + "trPr"), *(other.find(_W + "tcPr") for other in row)]:
            if part is not None and any(
                child.tag in _MERGED and child.get(_W + "val") not in _MERGED[child.tag] for child in part
            ):
                raise _Stop(MERGED_CELL)
        node = _nth(cell, "p", _w("tcPr"), 1)
        paragraph = next(entry for entry in self.paragraphs if entry.node is node)
        paragraph.check()
        if len(cell.findall(_W + "p")) > 1 or paragraph.links or not paragraph.only_text():
            raise _Stop(TARGET_NOT_PLAIN)
        runs = node.findall(_W + "r")
        run = next((piece.run for piece in paragraph.pieces if piece.end > piece.start), runs[0] if runs else None)
        for other in runs:
            if other is not run:
                node.remove(other)
        if run is None:
            run = self.body.makeelement(_W + "r", {})
            style = node.find(f"{_W}pPr/{_W}rPr")  # an empty cell keeps its character format here
            if style is not None:
                run.append(self._copy(style))
            node.append(run)
        if paragraph._hides(run):  # and so would be the new text
            raise _Stop(TARGET_NOT_PLAIN)
        for child in list(run):
            if child.tag != _W + "rPr":
                run.remove(child)
        _write_run(run, step["text"])
        paragraph.read()


def _nth(parent, name, others, number):
    """The child number `number` with this tag. Refused when a child of another kind makes the count unsure."""
    children = [child for child in parent if child.tag not in others]
    if any(child.tag != _W + name for child in children):
        raise _Stop(TARGET_NOT_PLAIN)
    if number > len(children):
        raise _Stop(TARGET_MISSING)
    return children[number - 1]


def _set_text(node, text):
    node.text = text
    node.set(_SPACE, "preserve")


def _fill(run, node, before, text, after):
    """Put before + text + after in place of the text element node; breaks become elements of their own."""
    parts = _BREAKS.split(text)  # text, break, text, break, ... text
    parts[0] = before + parts[0]
    parts[-1] += after
    _set_text(node, parts[0])
    at = list(run).index(node) + 1
    for number, part in enumerate(parts[1:], 1):
        if number % 2:
            new = run.makeelement(_W + ("br" if part == "\n" else "tab"), {})
        elif part:
            new = run.makeelement(_W + "t", {})
            _set_text(new, part)
        else:
            continue
        run.insert(at, new)
        at += 1


def _write_run(run, text):
    node = run.makeelement(_W + "t", {})
    run.append(node)
    _fill(run, node, "", text, "")


def _plan(steps):
    """A checked private copy of every step."""
    planned = []
    chars = 0
    for step in steps:
        if type(step) is not dict:
            raise _Stop(BAD_STEP)
        step = dict(step)
        if any(type(key) is not str for key in step):
            raise _Stop(BAD_STEP)
        op = step.get("op")
        if type(op) is not str or op not in _TEXT_KEYS:
            raise _Stop(UNKNOWN_STEP)
        texts = _TEXT_KEYS[op]
        if set(step) != {"op"} | set(texts) | _OTHER_KEYS.get(op, set()):
            raise _Stop(BAD_STEP)
        for key, may_be_empty in texts.items():
            text = step[key]
            if type(text) is not str or len(text) > MAX_TEXT or _XML_INVALID.search(text):
                raise _Stop(BAD_TEXT)
            if not text and not may_be_empty:
                raise _Stop(BAD_TEXT)
            chars += len(text)
            step[key] = text.replace("\r\n", "\n").replace("\r", "\n")
        if chars > MAX_TOTAL_CHARS:
            raise _Stop(TOO_MANY_CHARS)
        if op == "add_paragraph" and (type(step["format"]) is not str or step["format"] not in ("same", "plain")):
            raise _Stop(BAD_FORMAT)
        if op == "set_cell" and any(type(step[key]) is not int or step[key] < 1 for key in ("table", "row", "column")):
            raise _Stop(BAD_POSITION)
        planned.append(step)
    return planned


def apply_steps(document, steps):
    """Edited(steps) after all steps were applied to document, else Refused(reason). Never raises."""
    if type(steps) not in (list, tuple):
        return Refused(BAD_STEPS)
    steps = steps[: MAX_STEPS + 1]
    if not steps:
        return Refused(BAD_STEPS)
    if len(steps) > MAX_STEPS:
        return Refused(TOO_MANY_STEPS)
    try:
        steps = _plan(steps)
        body = document.element.body
        if body.tag != _W + "body":
            return Refused(BAD_DOCUMENT)
        count, used = _check(body)
        editor = _Editor(copy.deepcopy(body), count, _hidden_styles(document, used))
    except _Stop as stop:
        return Refused(stop.reason)
    except Exception:  # not a document, or one that cannot be read
        return Refused(BAD_DOCUMENT)
    try:
        for step in steps:
            getattr(editor, step["op"])(step)  # op is one of _TEXT_KEYS
        result = list(editor.body)
    except _Stop as stop:
        return Refused(stop.reason)
    except Exception:  # only the copy was touched; no detail leaves this module
        return Refused(EDIT_FAILED)
    original = list(body)
    try:
        body[:] = result
    except Exception:
        try:
            body[:] = original
        except Exception:  # the element itself is broken, there is nothing left to try
            pass
        return Refused(EDIT_FAILED)
    return Edited(len(steps))
