"""JARVIS's output folder (BRAINOUT1): the brain's one write, a new text file, never an overwrite.

``OutputFolder(root).write(name, kind, text)`` -> the final file name (str), or ``Refusal(code)``.
One root, created on the first write. Kinds: .csv .md .html .svg, UTF-8 text written as sent;
.docx .xlsx (STUDIOWIRE1) .pptx (PPTXWIRE1) .pdf (OFFICEOUT1), where text is strict JSON in the input
shape of studio_docx.render_docx / studio_xlsx.render_xlsx / studio_pptx.render_pptx /
studio_pdf.render_pdf (the Word shape) and only that producer makes the bytes. A .pdf needs a GUI
application in this process: without one it is Refusal("pdf_needs_gui"), and only a .pdf write loads Qt.
The text size cap holds before the parse, the same cap holds again for the produced bytes,
and the write and total caps are shared by all kinds; a spent one runs no producer. A studio text
the outbound text gate (dora_screen) stops is Refusal("security_stop") before the producer runs. A
producer refusal comes back as its own reason ("studio_unavailable" when the studio extra is missing),
with nothing written.
An .xlsx is read back before it is named (XLSXCHECK1): the produced bytes are loaded and compared with
the book that was asked. Another book -> Refusal("check_mismatch"), nothing written. After the write
``OutputFolder.state`` is "verified" (it matched, and the file holds exactly the checked bytes) or
"unverified" (the check could not run, or the file holds other bytes or cannot be read). It is "" for
a text kind, for a refusal and before the first write: nothing was checked.
A new .docx, .pptx and .pdf is read back the same way (OFFICEOUT1). A .pdf must read back as the asked
document and no more; one whose text layer is empty or other is Refusal("check_mismatch"). A .docx or
.pptx is opened and listed, and every asked text must be in the listing as a whole text of its own, as many
times as it was asked, each table row with its cells in their places (spacing aside); one missing is
Refusal("check_mismatch"). That tells nothing asked is lost, not that nothing else is there. A .pptx is
"verified" only when that holds slide by slide too: one slide for the title and one for each asked slide, in
the asked order, each with its own asked texts. A deck in which a table was cut over several slides repeats
the slide title and the header row, so it is written "unverified", never "verified" (OFFICEOUT1FIX4). A file
that cannot be opened or read (no library, a reader refusal) is "unverified", and so is a
.docx with an asked page header or footer: the listing does not show them (OFFICEOUT1FIX).
``write(name, ".xlsx", text, source)`` writes an edited copy (XLSXFROM1): source is the bytes of a workbook,
text the strict JSON list of steps of xlsx_edit.apply_steps, and studio_xlsx.derive_report makes the bytes. The
copy is a new file like any other; the source is bytes here, so no file of it can be touched. A workbook that
cannot be changed without a loss (a picture, a drawing, a macro) is Refusal("not_editable"). The producer also
says where each step wrote (Landing). No step is done a second time here: the copy and the source are read back
cell by cell, each landed place must hold the value and the kind its step asked for (a text of only white space
in one of the two forms of studio_xlsx.text_landed) and every other cell what the source holds there; anything
else is Refusal("check_mismatch"), nothing written. So a wrong landing is a mismatch too. "unverified" is
left for what the reader cannot read; ``OutputFolder.reason`` then says why:
the code of studio_xlsx.read_cells, "date_system" (dates of an unknown base), "check_failed", or "not_held" (the
file on the disk holds other bytes than the checked ones), else "" (for a book that was not edited too, unless
"not_held").
``sheet_text(data)`` -> what the brain may see of a workbook, or ``Refusal(code)``: the bytes must load as a
workbook and all its text, less the row numbers added here, passes the outbound text gate (dora_screen)
before anything is cut from it.
Every name and size check runs before any file system access. An existing name gets
" (2)", " (3)" ...: the final name is claimed with an O_EXCL empty placeholder, the bytes go
to ``<final>.<token>.part`` (O_EXCL), then os.replace swaps the part onto our own placeholder.
Before the swap the placeholder must still be ours (same file id, still empty); if it is not,
both are left and the next suffix is tried. Nothing is ever deleted, moved away or executed, and
only a studio file just written is opened for reading; a failure or such a race may leave a placeholder
or a .part behind (this module has no way to take a file away).
``root_refusal(root, forbidden, protected)`` is the start check: the root is never equal to, inside
or around a forbidden folder (lexical and resolved forms, so a junction cannot hide it), and no
form of it is a protected name per the caller's ``protected`` policy.
No public function raises.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass

DEFAULT_ROOT = os.path.expanduser("~") + "\\Documents\\JARVIS\\ciktilar"  # BRAINOUTCHIP1 wires it
KINDS = (".csv", ".md", ".html", ".svg", ".docx", ".xlsx", ".pptx", ".pdf")
_STUDIO_KINDS = (".docx", ".xlsx", ".pptx", ".pdf")  # bytes come from a studio producer, imported only on that write
_PRODUCERS = {}  # test seam: kind -> render function used in place of the studio producer
_OPENERS = {}  # test seam: ".docx" / ".pptx" -> function(bytes) giving the open document to list
MAX_NAME = 100
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_WRITES = 10  # per turn = per brain_serve process (the CLI spawns one per ask)
MAX_TOTAL_BYTES = 20 * 1024 * 1024  # per turn
MAX_SUFFIX = 99
VERIFIED, UNVERIFIED = "verified", "unverified"  # OutputFolder.state after a studio file that landed

_NAME = re.compile("[A-Za-z0-9 ._\\-çğıöşüÇĞİÖŞÜ]{1,%d}" % MAX_NAME)
_RESERVED = frozenset(["CON", "PRN", "AUX", "NUL"]
                      + ["COM%d" % i for i in range(1, 10)] + ["LPT%d" % i for i in range(1, 10)])
_MARK = "\nrow\n"  # between two things that _screened keeps apart
_DATE = re.compile(  # a whole cell: 2026-01-20, with a time or not, or 20.01.2026
    r"(?:19|20)[0-9]{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"(?:[T ](?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9](?:\.[0-9]{1,6})?)?)?"
    r"|(?:0?[1-9]|[12][0-9]|3[01])([./-])(?:0?[1-9]|1[0-2])\1(?:19|20)[0-9]{2}")
_NEVER = re.compile(r"(?!)")  # hits nothing: a pattern list for the gate, which refuses an empty one
_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)  # O_BINARY: CRLF kept as sent


@dataclass(frozen=True)
class Refusal:
    code: str


def name_refusal(name, kind):
    """None when name is a plain allowed file name of that kind, else Refusal. No file system access."""
    if type(kind) is not str or kind not in KINDS:
        return Refusal("bad_kind")
    if type(name) is not str or not _NAME.fullmatch(name):
        return Refusal("bad_name")  # separators, ":", controls and look-alikes are outside the class
    if name[0] in ". " or name[-1] in ". " or ".." in name:
        return Refusal("bad_name")
    if not name.endswith(kind) or len(name) == len(kind):
        return Refusal("kind_mismatch")  # exact, lower case: "x.MD" is not ".md"
    if name.split(".")[0].rstrip(" ").upper() in _RESERVED:
        return Refusal("bad_name")  # CON.md, nul .csv, LPT1.x.md
    return None


class OutputFolder:
    """One output root; the caps count only writes that landed."""

    def __init__(self, root, *, max_bytes=MAX_TEXT_BYTES, max_writes=MAX_WRITES,
                 max_total=MAX_TOTAL_BYTES, token=None):
        self._root = root
        self._max_bytes = max_bytes
        self._max_writes = max_writes
        self._max_total = max_total
        self._token = token if token is not None else (lambda: uuid.uuid4().hex)
        self._writes = 0
        self._total = 0
        self.state = self.reason = ""  # of the last write

    def write(self, name, kind, text, source=None):
        self.state = self.reason = ""  # never the state of an earlier write
        try:
            return self._write(name, kind, text, source)
        except Exception:  # fail closed: no exception text, no path echoed
            return Refusal("io_failed")

    def _write(self, name, kind, text, source):
        refusal = name_refusal(name, kind)
        if refusal is not None:
            return refusal
        if type(text) is not str:
            return Refusal("bad_text")
        try:
            data = text.encode("utf-8")  # strict: a lone surrogate is refused
        except UnicodeEncodeError:
            return Refusal("bad_text")
        if len(data) > self._max_bytes:
            return Refusal("too_large")
        if source is not None and (kind != ".xlsx" or type(source) is not bytes):
            return Refusal("bad_source")
        if self._writes >= self._max_writes:  # the caps come first: a spent one runs no producer
            return Refusal("turn_cap")
        if kind in _STUDIO_KINDS:
            if self._total >= self._max_total:
                return Refusal("session_cap")
            if _guarded(text):
                return Refusal("security_stop")
            data, landed = (_produce(kind, text), None) if source is None else _derive(source, text)
            if isinstance(data, Refusal):
                return data
            if len(data) > self._max_bytes:
                return Refusal("too_large")
        if self._total + len(data) > self._max_total:
            return Refusal("session_cap")
        if type(self._root) is not str or not self._root:
            return Refusal("no_output_root")
        if kind == ".xlsx":
            state = _check(text, data) if source is None else _check_edit(source, text, data, landed)
        else:  # OFFICEOUT1: a new Word, PDF or PowerPoint file is read back before it is named
            state = _check_pdf(text, data) if kind == ".pdf" else (
                _check_text(kind, text, data) if kind in _STUDIO_KINDS else "")
        if isinstance(state, Refusal):
            return state
        state, _, reason = state.partition(":")
        os.makedirs(self._root, exist_ok=True)
        stem = name[:-len(kind)]
        for n in range(1, MAX_SUFFIX + 1):
            final = name if n == 1 else "%s (%d)%s" % (stem, n, kind)
            if len(final) > MAX_NAME:
                return Refusal("no_free_name")
            target = os.path.join(self._root, final)
            try:
                fd = os.open(target, _FLAGS)  # claim: the name is ours or it was never free
            except FileExistsError:
                continue
            try:
                mine = os.fstat(fd)
            finally:
                os.close(fd)
            part = "%s.%s.part" % (target, self._token())
            with os.fdopen(os.open(part, _FLAGS), "wb") as out:
                out.write(data)
            try:
                now = os.lstat(target)  # lstat: a link put in its place has its own file id
            except FileNotFoundError:
                continue
            if now.st_size != 0 or (now.st_dev, now.st_ino) != (mine.st_dev, mine.st_ino):
                continue  # the placeholder is no longer ours: leave both files, take the next suffix
            # shortcut: a swap between this stat and the replace is not caught; a handle-based rename closes it.
            os.replace(part, target)  # only ever onto our own empty placeholder
            self._writes += 1
            self._total += len(data)
            if state == VERIFIED and not _holds(target, data):
                state, reason = UNVERIFIED, "not_held"  # the checked bytes are not the ones on disk
            self.state, self.reason = state, reason
            return final
        return Refusal("no_free_name")


class _BadJson(ValueError):
    pass


def _no_constant(name):
    raise _BadJson(name)  # NaN, Infinity, -Infinity are not JSON


class _Inexact(Exception):
    pass


def _figures(literal):
    """(digits, power of ten) of a number as written, the same for each spelling of one number."""
    head, _, power = literal.lower().lstrip("-").partition("e")
    whole, _, part = head.partition(".")
    digits = (whole + part).lstrip("0")
    kept = digits.rstrip("0")
    return kept, int(power or 0) - len(part) + len(digits) - len(kept) if kept else 0


def _exact_float(literal):
    """The float of a JSON number, _Inexact when the float is written as another number."""
    value = float(literal)
    try:
        if _figures(literal) == _figures(repr(value)):
            return value
    except ValueError:  # an exponent with more digits than int reads
        pass
    raise _Inexact(literal)


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise _BadJson("duplicate key")
    return dict(pairs)


def _produce(kind, text):
    """The producer's bytes for strict-JSON text, else Refusal. No file system access."""
    try:
        value = json.loads(text, parse_constant=_no_constant, object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError):  # JSONDecodeError and _BadJson are ValueErrors
        return Refusal("bad_json")
    from jarvis import studio_docx, studio_pptx, studio_xlsx  # lazy: only a studio kind's write path loads them
    render = _PRODUCERS.get(kind) or {".docx": studio_docx.render_docx, ".xlsx": studio_xlsx.render_xlsx,
                                      ".pptx": studio_pptx.render_pptx, ".pdf": _pdf}[kind]
    out = render(value)
    if type(out) is bytes:
        return out
    reason = getattr(out, "reason", None)
    if reason in (studio_docx.studio_deps.STUDIO_MISSING, studio_docx.studio_deps.PDF_WRITE_MISSING):
        return Refusal("studio_unavailable")
    return Refusal(reason if type(reason) is str else "render_failed")


def _pdf(value):
    """The PDF producer's answer for a parsed document. Only this function loads the PDF producer and
    Qt, so no other kind's write does. Without a usable GUI application nothing is rendered."""
    from jarvis import studio_gui, studio_pdf  # lazy: only a .pdf write loads Qt
    if isinstance(studio_gui.ensure_app(), studio_gui.Refused):
        return studio_gui.Refused("pdf_needs_gui")
    return studio_pdf.render_pdf(value)


def _guarded(text):
    """True when the outbound text gate (dora_screen) stops a studio text. It reads every string (keys too, each
    one of a repeated key) alone, as the producer gets it, the text of "runs" joined, as studio_docx does, and the
    whole text raw and decoded. Every number is read alone too, without its sign: as written and by its value (an
    exponent written out, in full and rounded as studio_xlsx does). So an amount with the digits of a phone, card or
    identity number is stopped. A number beyond a float is left to the producer, which refuses it. A date is a string
    like any other: one with the fraction of a second is stopped when its digits read as such a number.
    The gate joins digits over any gap without a letter, so a row of amounts would read as a phone number: on a
    whole text a pattern counts only when it hits with every digit masked too, which no number shape does. So a
    pattern that needs a digit and matches only across two values or the JSON syntax between them is not seen. The
    words read the text as it is. A gate that cannot judge stops it."""
    try:
        from jarvis import dora_screen  # lazy, as in _produce
        deny = dora_screen.load_deny()  # once for all strings
        whole, found = [text], {""}  # "": a deny list with nothing in it stops every text

        def number(literal):
            exact = repr(float(literal))
            if exact.endswith("inf"):
                return
            # a new workbook holds "%.16g": read it when it drops digits, not when it adds noise (8443.530000000001);
            # a changed copy holds every digit
            for form in (literal, exact, min(exact, "%.16g" % float(literal), key=len)):
                found.add(re.sub(r"\.0+$", "", form.lstrip("-")))  # 444123.0 has six digits, not seven

        try:
            whole.append(json.dumps(json.loads(text), ensure_ascii=False))
            todo = [json.loads(text, object_pairs_hook=list, parse_int=number, parse_float=number)]
        except (ValueError, RecursionError):
            todo = []  # no JSON: no producer takes it
        while todo:
            value = todo.pop()
            if type(value) in (list, tuple):
                todo.extend(value)
                if type(value) is tuple and value[0] == "runs" and type(value[1]) is list:
                    pairs = [pair for run in value[1] if type(run) is list for pair in run if type(pair) is tuple]
                    found.add("".join(piece for key, piece in pairs if key == "text" and type(piece) is str))
            elif type(value) is str:
                found.add(value)
        for form in whole:
            masked = re.sub(r"\d", "q", form)
            shapes = dora_screen.shape_hits(masked, deny[1]) and [
                shape for shape in deny[1] if dora_screen.shape_hits(masked, [shape])]
            if dora_screen.screen(form, (deny[0], shapes or [_NEVER], deny[2]))[0] is not True:
                return True
        return any(dora_screen.screen(value, deny)[0] is not True for value in found)
    except Exception:  # fail closed
        return True


def _check(text, data):
    """VERIFIED when the .xlsx bytes hold the asked book, Refusal when they hold another one, UNVERIFIED
    when that could not be told. text has passed _produce; it is parsed again, so the producer cannot
    have changed what is compared. No file system access."""
    try:
        from jarvis import studio_xlsx, xlsx_verify  # lazy, as in _produce
        read = studio_xlsx.load_xlsx(data)  # a Refused is no book: compare_books refuses it in turn
        date1904 = xlsx_verify.read_date1904(data)
        if type(date1904) is bool:  # without it only a date cannot be compared
            read = {**read, "date1904": date1904}
        found = xlsx_verify.compare_books(json.loads(text), read)
        if found == xlsx_verify.MISMATCH:
            return Refusal("check_mismatch")
        return VERIFIED if found == xlsx_verify.MATCH else UNVERIFIED
    except Exception:  # a check that breaks says nothing about the file
        return UNVERIFIED


def _check_pdf(text, data):
    """VERIFIED when the .pdf bytes read back as the asked document and no more, Refusal when they hold
    other text or no text at all (a PDF made without fonts has pages and an empty text layer),
    UNVERIFIED when that could not be told. text is parsed again, as in _check. No file system access."""
    try:
        from jarvis import pdf_read, pdf_verify  # lazy, as in _produce
        read = pdf_read.read_pdf(data)
        if isinstance(read, pdf_read.Refused):
            return Refusal("check_mismatch") if read.reason == "no_text" else UNVERIFIED
        found = pdf_verify.compare_document(json.loads(text), list(read.pages))  # it takes a list, not the tuple
        if found == pdf_verify.MISMATCH:
            return Refusal("check_mismatch")
        return VERIFIED if found == pdf_verify.MATCH else UNVERIFIED
    except Exception:  # a check that breaks says nothing about the file
        return UNVERIFIED


_UNLISTED = ("page_header", "page_footer")  # asked Word text that the listing does not show
_GAPS = re.compile(r"[\s\x00-\x1f\x7f-\x9f]+")  # spacing and line breaks, which differ between asked and read
_BREAK = re.compile("[\\n\\x85\\u2028\\u2029]")
_WORD_ITEM = re.compile(r"\[\d+\] (.*)", re.S)  # one numbered paragraph or table of a Word listing
_WORD_ROW = re.compile(r"  row \d+: (\[.*\])")  # a Word table row without a mark: its cells as JSON
_TABLE = re.compile(r"table, \d+ rows?")
_SLIDE = re.compile(r"slide \d+(?:, no title|: (.*))", re.S)
_SLIDE_TEXT = re.compile(r"\d+\.\d+ (?:text(?:, level \d+)?|notes|notes text, level \d+): (.*)", re.S)
_SLIDE_ROW = re.compile(r"\d+\.\d+ (?:notes )?row \d+: (.*)", re.S)
_SLIDE_OTHER = re.compile(r"\d+\.\d+ (?:(?:notes )?table, \d+ rows?|skipped: picture(?: \".*\")?)", re.S)
_CELL_PARTS = re.compile(r"\\.| \| |.", re.S)  # a sign behind a backslash, the gap between two cells, a sign


def _flat(text):
    """text with every run of spacing as one space and none at its ends. Not a str: that breaks (TypeError)."""
    return _GAPS.sub(" ", text).strip()


def _unslashed(text):
    """(text without the Word reader's backslashes, False when a bracket of the reader's own stands in it)."""
    out, sure, chars = [], True, iter(text)
    for char in chars:
        if char == "\\":
            char = next(chars, "")
        elif char in "[]":
            sure = False
        out.append(char)
    return "".join(out), sure


def _word_read(listing):
    """(texts, table rows, sure) of a Word listing: each paragraph as one whole text, each table row as its
    cells in place. sure is False when a line or a mark stands in it that is not text of the document."""
    texts, rows, sure, more = [], [], True, False
    for line in listing.split("\n"):
        item, row = _WORD_ITEM.fullmatch(line), _WORD_ROW.fullmatch(line)
        if more and line.startswith("  | "):  # the next line of the paragraph above: all of it is its text
            texts[-1] += "\n" + line[4:]
            continue
        more = False
        if row:
            rows.append([_flat(cell) for cell in json.loads(row.group(1))])  # the pattern lets only a list in
        elif item and ": " in item.group(1) and not _TABLE.fullmatch(item.group(1)):
            texts.append(item.group(1).partition(": ")[2])
            more = True
        elif item:
            sure = sure and (item.group(1).startswith("empty ") or bool(_TABLE.fullmatch(item.group(1))))
        elif line:
            sure = sure and line.startswith("! ") and not line.startswith("! skipped")
    for at, text in enumerate(texts):
        texts[at], known = _unslashed(text)
        sure = sure and known
    for cells in rows:
        for at, cell in enumerate(cells):
            cells[at], known = _unslashed(cell)
            sure = sure and known
    return texts, rows, sure


def _deck_read(listing):
    """(slides, sure) of a PowerPoint listing: each slide as [its title or None, its other texts, its table
    rows], the texts and rows as _word_read gives them for Word. Lines before the first slide are a slide."""
    slides, sure = [], True
    for line in listing.split("\n"):
        slide, text, row = _SLIDE.fullmatch(line), _SLIDE_TEXT.fullmatch(line), _SLIDE_ROW.fullmatch(line)
        if slide or not slides:
            slides.append([slide.group(1) if slide else None, [], []])
        if text:
            slides[-1][1].append(text.group(1))
        elif row:
            cells = [""]
            for part in _CELL_PARTS.findall(row.group(1)):
                if part == " | ":
                    cells.append("")
                else:
                    cells[-1] += part[-1]
            slides[-1][2].append(cells)
        elif line and not slide:
            sure = sure and bool(_SLIDE_OTHER.fullmatch(line))
    return slides, sure


def _slide_texts(slide):
    """The texts of one read slide: its title, when it has one, and its other texts."""
    return ([] if slide[0] is None else [slide[0]]) + slide[1]


def _shown(part):
    """The text of one paragraph, heading, list item or bullet as asked: its text, or its runs as one text."""
    if type(part) is str:
        return part
    return "".join(run["text"] for run in part["runs"]) if "runs" in part else part["text"]


def _grid(rows):
    """The asked rows of one table as the producer writes them: each as wide as the widest."""
    width = max(len(row) for row in rows)
    return [list(row) + [""] * (width - len(row)) for row in rows]


def _word_asked(doc):
    """(whole texts, [], table rows) a Word document asks to show. An unknown block breaks."""
    texts, rows = [doc["title"]], []
    for block in doc["blocks"]:
        if block["type"] == "table":
            rows += _grid(block["rows"])
        elif block["type"] == "list":
            texts += [_shown(item) for item in block["items"]]
        elif block["type"] in ("heading", "paragraph"):
            texts.append(_shown(block))
        else:
            raise ValueError("type")
    return texts, [], rows


def _deck_asked(deck):
    """One (whole texts, texts the producer may write as one paragraph per line, table rows) for each slide of
    the file a PowerPoint document asks for, in their order: the title slide, then each asked slide. An unknown
    slide breaks."""
    parts = [([deck["title"]], [deck.get("subtitle", "")], [])]
    for slide in deck["slides"]:
        texts, rows = [slide["title"]], []
        if slide["type"] == "bullets":
            texts += [_shown(bullet) for bullet in slide["bullets"]]
        elif slide["type"] == "columns":
            texts += [_shown(bullet) for bullet in slide["left"] + slide["right"]]
        elif slide["type"] == "table":
            rows = _grid(slide["rows"])
        elif slide["type"] != "picture":
            raise ValueError("type")
        parts.append((texts, [slide.get("speaker_notes", "")], rows))
    return parts


def _take(have, text):
    """True when the whole text was read once more than taken so far; an asked text of no signs is not shown."""
    text = _flat(text)
    if text and have.get(text, 0) < 1:
        return False
    have[text] = have.get(text, 0) - 1
    return True


def _found(texts, rows, whole, loose, cells):
    """True when the read texts and table rows hold everything asked. Each asked whole text is one read text,
    as many times as it was asked (spacing aside). Each loose text is one read text, or else each of its lines
    is: the lines cut at "\\n" only, as the producer makes its paragraphs, or else cut at every line break sign.
    The asked rows stand among the read rows in the asked order, each with its cells in their places."""
    have = {}
    for part in texts:
        have[_flat(part)] = have.get(_flat(part), 0) + 1
    if not all([_take(have, part) for part in whole]):
        return False
    for part in loose:
        if _take(have, part):
            continue
        for lines in (part.split("\n"), _BREAK.split(part)):
            trial = dict(have)  # a way that fails has taken nothing
            if all([_take(trial, line) for line in lines]):
                break
        else:
            return False
        have = trial
    left = iter([[_flat(cell) for cell in row] for row in rows])
    return all([_flat(cell) for cell in row] in left for row in cells)


def _somewhere(slides, parts):
    """True when every asked text and row of a deck is somewhere in the read slides, whichever slide: a text as
    one read text (spacing aside), or each of its lines as one, the lines cut at "\\n" only or at every line
    break sign; a row as one read row with the same cells in the same places. Nothing is counted and no order
    is asked, so a copy stands for a lost text."""
    have = {_flat(text) for slide in slides for text in _slide_texts(slide)} | {""}
    rows = [[_flat(cell) for cell in row] for slide in slides for row in slide[2]]
    return all(
        all(_flat(text) in have or any(all(_flat(line) in have for line in lines)
                                       for lines in (text.split("\n"), _BREAK.split(text))) for text in whole + loose)
        and all([_flat(cell) for cell in row] in rows for row in cells) for whole, loose, cells in parts)


def _check_text(kind, text, data):
    """VERIFIED when the .docx or .pptx bytes open and read back with every asked text in them. A .docx is
    compared as _found says, over the whole file; a .pptx slide by slide: the file has one slide for the title
    and one for each asked slide, in the asked order, and each holds its own asked texts and rows as _found
    says. Refusal when a .docx misses an asked text or row, or when an asked text or row of a .pptx is nowhere
    in the file (_somewhere). UNVERIFIED when the file could not be opened or listed, when the listing holds a
    line or a mark that cannot be compared so, when a .docx was asked with a page header or footer, which the
    listing does not show, or when a .pptx holds everything asked somewhere but not slide by slide: a table
    that the producer cut over several slides, a slide in another place, or a lost text that a copy stands
    for cannot be told apart there, so that deck is written and never said checked.
    This tells that nothing asked is lost, not that nothing else is there. No file system access."""
    try:
        from jarvis import docx_read, pptx_read  # lazy, as in _produce
        opened, word = _open(kind, data), kind == ".docx"
        listed = docx_read.list_docx(opened) if word else pptx_read.list_slides(opened)
        asked = json.loads(text)
        if word:
            texts, rows, sure = _word_read(listed.text)  # a refused listing has no text
            if not _found(texts, rows, *_word_asked(asked)):
                return Refusal("check_mismatch")
            sure = sure and not any(asked.get(key) for key in _UNLISTED)
        else:
            slides, sure = _deck_read(listed.text)
            parts = _deck_asked(asked)
            if len(slides) != len(parts) or not all(
                    [_found(_slide_texts(slide), slide[2], *part) for slide, part in zip(slides, parts)]):
                if not _somewhere(slides, parts):
                    return Refusal("check_mismatch")
                sure = False
        # something in the file is not read back as text, or not on its own slide: it is not said checked
        return VERIFIED if sure else UNVERIFIED
    except Exception:  # a check that breaks says nothing about the file
        return UNVERIFIED


def _open(kind, data):
    """The open document of .docx or .pptx bytes; raises when the library is missing or refuses them."""
    load = _OPENERS.get(kind)
    if load is not None:
        return load(data)
    import io  # lazy: only a Word or PowerPoint read-back needs it
    if kind == ".docx":
        from docx import Document
        return Document(io.BytesIO(data))
    from pptx import Presentation
    return Presentation(io.BytesIO(data))


def _steps(text):
    """The steps of an edit, for the change and for its check alike."""
    return json.loads(text, parse_constant=_no_constant, object_pairs_hook=_no_duplicates, parse_float=_exact_float)


def _derive(source, text):
    """(bytes, landings) of a changed copy of the source for a strict-JSON list of steps, else (Refusal, None).
    A number that a float cannot hold as written (9007199254740993.0) is refused. No file system access."""
    try:
        steps = _steps(text)
    except _Inexact:
        return Refusal("bad_input"), None
    except (ValueError, RecursionError):
        return Refusal("bad_json"), None
    from jarvis import studio_xlsx  # lazy, as in _produce
    out = (_PRODUCERS.get("edit") or studio_xlsx.derive_report)(source, steps)
    if type(out) is studio_xlsx.Derived and type(out.data) is bytes:
        return out.data, out.landed
    return _book_refusal(out, studio_xlsx.studio_deps.STUDIO_MISSING), None


def _book_refusal(out, missing):
    """A studio refusal as a plain code: the detail after ":" would not get through the tool server."""
    reason = getattr(out, "reason", None)
    if type(reason) is not str:
        return Refusal("render_failed")
    if reason == missing:
        return Refusal("studio_unavailable")
    code = reason.partition(":")[0]
    return Refusal("not_editable" if code == "macro" else code)


def _check_edit(source, text, data, landed):
    """VERIFIED when each landed place of the copy holds what its step asked for and every other cell what the
    source holds there (a formula: also in its number format), Refusal when not, "unverified:<reason>" when one
    of the two cannot be read. The landings say where to look, the file says whether it is true. No file system
    access."""
    try:
        from jarvis import studio_xlsx, xlsx_verify  # lazy, as in _produce
        books = []
        for held in (source, data):
            cells = studio_xlsx.read_cells(held)
            if type(cells) is not dict:
                return "%s:%s" % (UNVERIFIED, cells.reason.partition(":")[0])
            books.append((cells, xlsx_verify.read_date1904(held)))
    except Exception:  # as in _check
        return UNVERIFIED + ":check_failed"
    (before, base), (after, base_after) = books
    try:
        want = _expected(before, _steps(text), landed, after, studio_xlsx.text_landed)
        same = list(want) == list(after) and want == after
    except Exception:  # landings that do not fit the steps
        same = False
    if not same:
        return Refusal("check_mismatch")
    if any(cell[0] in ("date", "formula") for cells in after.values() for cell in cells.values()):
        if type(base) is not bool or type(base_after) is not bool:
            return UNVERIFIED + ":date_system"  # the numbers are the same, the days may not be
        if base != base_after:
            return Refusal("check_mismatch")
    return VERIFIED


def _expected(book, steps, landed, after, text_landed):
    """The cells of read_cells with the landed ones put in. Each landing must be the next value its step asks
    for (an appended row: in its column, the rows of a step one below the other, under all that is filled);
    where a step does not say the place, the landing does. A landed text that the copy (after) holds in one of
    the forms of text_landed (that of studio_xlsx) is put in as held there. Raises when the two do not fit."""
    book = {name: dict(cells) for name, cells in book.items()}
    landed = iter(landed)
    texts = {}  # place -> text, where the last value of a step is one
    days = {}  # place -> "date" or "number", what its format makes of a number, also while it is empty

    def take(name, value, cell=None):
        landing = next(landed)
        kind, stored = _stored(value)
        found = landing.kind if landing.kind != "date" else "number"
        if (landing.sheet != name or (cell or landing.cell) != landing.cell or found != kind
                or type(landing.value) is not type(stored) or landing.value != stored):
            raise ValueError
        shown = days.get((name, landing.cell)) or book[name].get(landing.cell, ("",))[0]
        if {landing.kind, shown} == {"date", "number"}:
            raise ValueError  # a step changes a value, never the format that makes a day of it
        for one in (shown, landing.kind):
            if one in ("date", "number"):
                days[name, landing.cell] = one
        texts.pop((name, landing.cell), None)
        if kind == "text":
            texts[name, landing.cell] = stored
        if stored is None or stored == "":  # read_cells names neither
            book[name].pop(landing.cell, None)
        else:
            book[name][landing.cell] = landing.kind, stored
        return landing.cell

    for step in steps:
        if step["op"] == "add_sheet":
            new = next(landed)
            if (new.sheet, new.cell, new.kind) != (step["name"], None, "sheet") or new.sheet in book:
                raise ValueError
            book[new.sheet] = {}
        elif step["op"] == "set_cell":
            letters = step["cell"].rstrip("0123456789")
            column = 0
            for letter in letters:
                column = column * 26 + ord(letter) - 64
            take(step["sheet"], step["value"], (int(step["cell"][len(letters):]), column))
        else:
            name = step["sheet"]
            used = max((row for row, _ in book[name]), default=0)
            top = None  # the row of the first one of this step
            for n, values in enumerate(step["rows"]):
                for column, value in enumerate(values, 1):
                    if value is None:
                        continue
                    row, at = take(name, value)
                    top = row - n if top is None else top
                    if at != column or row != top + n or top <= used:
                        raise ValueError
    if next(landed, None) is not None:
        raise ValueError
    for (name, cell), value in texts.items():
        held = after[name].get(cell)
        if not text_landed(value, held):
            raise ValueError
        if held is None:
            book[name].pop(cell, None)
        else:
            book[name][cell] = held
    return book


def _stored(value):
    """(kind, value) of a step's value as a workbook stores it: line ends as one kind, every digit of a number."""
    if value is None:
        return "empty", None
    if type(value) is bool:
        return "bool", value
    if type(value) is str:
        return "text", value.replace("\r\n", "\n").replace("\r", "\n")
    return "number", float(value)


def _blank(row):
    return all(value is None or value == "" for value in row)


def sheet_text(data):
    """The text of an .xlsx for the brain, else Refusal: a line per sheet name, then a line per filled row
    (its number and the cells from column A, split by tabs). Not cut here. No file system access."""
    try:
        from jarvis import dora_screen, studio_xlsx  # lazy, as in _produce
        book = studio_xlsx.load_xlsx(data)
        if type(book) is not dict:
            return _book_refusal(book, studio_xlsx.studio_deps.STUDIO_MISSING)
        lines, rows = [], []  # what the brain sees; the cells of each of these lines
        for sheet in book["sheets"]:
            name = _plain(sheet["name"])
            lines.append("sheet: " + name)
            rows.append([name])
            for n, row in enumerate(sheet["rows"], 1):
                if not _blank(row):
                    rows.append([_plain(value) for value in row])
                    lines.append("%d\t%s" % (n, "\t".join(rows[-1])))
        allowed, _label = dora_screen.screen(_screened(rows))  # all of it: a hit after the cut counts
        return "\n".join(lines) if allowed is True else Refusal("dora")
    except Exception:  # fail closed, no cell text echoed
        return Refusal("sheet_failed")


def _screened(rows):
    """The text for the gate, which joins digits over any gap without a letter. A mark without a digit keeps
    apart what is no one number: two rows, and a whole date (20 next to one reads as a phone number) from the
    other cells of its row. Those are joined over it, and each cell stands alone as well. Last, all rows
    without marks and without digits: a name that is split over two rows."""
    parts = []
    for row in rows:
        plain = [cell for cell in row if not _DATE.fullmatch(cell.strip())]
        parts.append("\t".join(plain))
        if len(row) > 1:
            parts += filter(None, row)
    parts.append(re.sub(r"\d", "q", "\n".join("\t".join(row) for row in rows)))
    return _MARK.join(parts)


def _plain(value):
    """One cell on one line. "_xHHHH_" is how a workbook stores a character; left as it is, a name next to
    a stored line break would get past the gate."""
    if value is None:
        return ""
    if type(value) is bool:
        return "TRUE" if value else "FALSE"
    text = re.sub("_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m[1], 16)), str(value))
    return re.sub(r"[\s\ud800-\udfff]", " ", text)  # a lone surrogate cannot be sent


def _holds(path, data):
    """Does the file hold exactly these bytes? False when it cannot be read: the write has landed."""
    try:
        with open(path, "rb") as file:
            return file.read(len(data) + 1) == data
    except Exception:
        return False


def root_refusal(root, forbidden, protected=None):
    """None when root may be the output root, else Refusal. Reads no file contents.
    protected(path) -> bool is the caller's shared protected-name policy, asked of every form."""
    try:
        if (type(root) is not str or not root or "\x00" in root or root[:2] in ("\\\\", "//", "\\/", "/\\")
                or not os.path.isabs(root) or ".." in re.split(r"[\\/]", root)):
            return Refusal("bad_root")
        mine = _forms(root)
        if protected is not None and any(protected(form) for form in mine | {root}):
            return Refusal("root_forbidden")
        for other in forbidden:
            for a in mine:
                for b in _forms(other):
                    if _within(a, b) or _within(b, a):
                        return Refusal("root_forbidden")
        return None
    except Exception:
        return Refusal("bad_root")


def _forms(path):
    return {os.path.normcase(os.path.normpath(path)), os.path.normcase(os.path.realpath(path))}


def _within(inner, outer):
    try:
        return os.path.commonpath([inner, outer]) == outer
    except ValueError:  # different drives
        return False
