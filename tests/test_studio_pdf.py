"""PDFOUT1: PDF producer from structured content, bytes only (jarvis/studio_pdf.py)."""

import ast
import builtins
import contextlib
import importlib.util
import io
import os
import pathlib
import re
import socket
import tempfile
import time
import unittest
from unittest import mock

from jarvis import studio_docx, studio_pdf
from jarvis.studio_deps import PDF_WRITE_MISSING, STUDIO_MISSING, Refused
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6 import QtCore, QtGui
except ImportError:  # no Qt here: every render must still be a typed refusal
    QtCore = QtGui = None

APP = (QtGui.QGuiApplication.instance() or QtGui.QGuiApplication([])) if QtGui else None
HAVE_QT = QtGui is not None and isinstance(APP, QtGui.QGuiApplication)

ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = ROOT / "jarvis" / "studio_pdf.py"
render = studio_pdf.render_pdf
PDF_MISSING = Refused(PDF_WRITE_MISSING)
NEEDS_GUI = Refused("pdf_needs_gui")
FORBIDDEN_TOKENS = (b"/URI", b"/Launch", b"/JavaScript", b"/EmbeddedFile")
MARKUP = '<img src="http://x/y.png"><script>x</script>'
DATE = re.compile(rb"/(CreationDate|ModDate) \(D:[^)]*\)")
# Qt also copies the wall clock into the XMP packet: attributes now, element form in other versions
XMP_DATE = re.compile(rb'\w+:\w*Date="[^"]*"|<(\w+:\w*Date)>[^<]*</\1>')


def undated(pdf):
    return XMP_DATE.sub(b"", DATE.sub(b"", pdf))
NULL_ID = "00000000-0000-0000-0000-000000000000".encode().hex().encode()


def bad(field):
    return Refused("bad_input:" + field)


def doc(*blocks, title="Rapor"):
    return {"title": title, "blocks": list(blocks)}


def para(text="p"):
    return {"type": "paragraph", "text": text}


def head(text="h", level=1):
    return {"type": "heading", "text": text, "level": level}


def table(rows, **extra):
    return {"type": "table", "rows": rows, **extra}


SAMPLE = doc(
    head("Bir", 1),
    head("İki", 2),
    head("Üç", 3),
    para("satır a\nsatır b"),
    table([["Ad", "Not"], ["Ali"], ["Ayşe", "90"]], header=True),
    table([["x"]]),
)

BAD_DOCS = (
    None, [], "x", 1,
    {"title": "x", "blocks": [], "extra": 1},
    {"blocks": []},
    {"title": "x"},
    doc(title=""), doc(title="a\nb"), doc(title="x" * 201), doc(title=7), doc(title="  "),
    {"title": "x", "blocks": ()},
    doc("p"), doc({"type": "image"}), doc({"text": "x"}),
    doc(head(level=0)), doc(head(level=4)), doc(head(level=True)), doc(head(text="")),
    doc({"type": "heading", "text": "h", "level": 1, "href": "x"}),
    doc(para(None)), doc(para("a\x00b")), doc(para("x" * 20001)),
    doc(table([])), doc(table([[]])), doc(table("ab")), doc(table([["a"]], header="yes")),
    doc(table([[1]])), doc(table([["a"]], link="x")),
    doc(*[para("x" * 20000) for _ in range(26)]),
    doc(table([[""] * 50] * 1000), table([[""]])),
)


def lib_missing():
    """find_spec reports every module missing: the real require() refuses."""
    return mock.patch.object(importlib.util, "find_spec", return_value=None)


def hostile_docs():
    out = [doc(head(level=n)) for n in HOSTILE_NUMBERS]
    for text in HOSTILE_TEXT:
        out += [doc(title=text), doc(para(text)), doc(head(text)), doc(table([[text, "b"]], header=True))]
    return out


class PdfCase(unittest.TestCase):
    def assert_pdf(self, data):
        self.assertIsInstance(data, bytes)
        self.assertTrue(data.startswith(b"%PDF-"), data[:16])
        self.assertTrue(data.rstrip().endswith(b"%%EOF"))  # the writer finished before the bytes were read
        for token in FORBIDDEN_TOKENS:
            self.assertNotIn(token, data)

    def needs_qt(self):
        """In-body branch (no skip): without Qt the producer still refuses, typed."""
        if HAVE_QT:
            return True
        self.assertIn(render(SAMPLE), {PDF_MISSING, NEEDS_GUI})
        return False


class ContractTests(PdfCase):
    """The Word producer's validator runs first: same contract, same bad_input reasons."""

    def test_bad_input_matches_the_word_producer(self):
        def check(value):
            with lib_missing():
                docx_result, pdf_result = studio_docx.render_docx(value), render(value)
            if docx_result == Refused(STUDIO_MISSING):
                self.assertEqual(pdf_result, PDF_MISSING)
            else:
                self.assertTrue(docx_result.reason.startswith("bad_input:"), docx_result)
                self.assertEqual(pdf_result, docx_result)

        each(self, BAD_DOCS + tuple(hostile_docs()), check)

    def test_known_reasons(self):
        with lib_missing():
            self.assertEqual(render(None), bad("doc"))
            self.assertEqual(render(doc(title="")), bad("title"))
            self.assertEqual(render(doc(head(level=4))), bad("level"))
            self.assertEqual(render(doc(*[para("x" * 20000) for _ in range(26)])), bad("too_much"))

    def test_validation_runs_before_the_writer_probe(self):
        with mock.patch.object(importlib.util, "find_spec", return_value=None) as spec:
            self.assertEqual(render(doc(head(level=9))), bad("level"))
            spec.assert_not_called()
            self.assertEqual(render(SAMPLE), PDF_MISSING)  # exactly "pdf yazıcı yok"
        self.assertEqual(PDF_MISSING, Refused("pdf yazıcı yok"))

    def test_writer_probe_runs_before_the_gui_check(self):
        with lib_missing(), mock.patch.object(studio_pdf, "_gui_app", side_effect=AssertionError("gui looked up")):
            self.assertEqual(render(SAMPLE), PDF_MISSING)

    def test_unexpected_validator_error_is_a_refusal(self):
        with mock.patch.object(studio_docx, "_validate", side_effect=RuntimeError("boom")):
            self.assertEqual(render(SAMPLE), Refused("render_failed"))


class ValidateTests(unittest.TestCase):
    """The public studio_docx.validate wraps the private check without changing it."""

    def test_valid_input_gives_the_parsed_content(self):
        self.assertEqual(studio_docx.validate(SAMPLE), studio_docx._validate(SAMPLE))
        title, blocks = studio_docx.validate(SAMPLE)
        self.assertEqual(title, "Rapor")
        self.assertEqual(blocks[4], ("table", [["Ad", "Not"], ["Ali"], ["Ayşe", "90"]], True))

    def test_refusals_equal_the_word_producer(self):
        def check(value):
            with lib_missing():
                expected = studio_docx.render_docx(value)
            result = studio_docx.validate(value)
            if expected == Refused(STUDIO_MISSING):
                self.assertIsInstance(result, tuple)
            else:
                self.assertEqual(result, expected)

        each(self, BAD_DOCS + tuple(hostile_docs()), check)

    def test_never_raises(self):
        with mock.patch.object(studio_docx, "_validate", side_effect=RuntimeError("boom")):
            self.assertEqual(studio_docx.validate(SAMPLE), Refused("render_failed"))
        with mock.patch.object(studio_docx, "_validate", side_effect=MemoryError()):
            self.assertEqual(studio_docx.validate(SAMPLE), Refused("render_failed"))


class GuiTests(PdfCase):
    """No QGuiApplication (none, or a non-GUI core app) is refused before any Qt text object exists."""

    def test_no_gui_application_is_refused(self):
        if not self.needs_qt():
            return
        built = mock.patch.object(studio_pdf, "_write", side_effect=AssertionError("built without a gui"))
        for instance in (None, object()):
            with self.subTest(instance=repr(instance)), built, \
                    mock.patch.object(QtGui.QGuiApplication, "instance", return_value=instance):
                self.assertEqual(render(SAMPLE), NEEDS_GUI)
                self.assertEqual(render(doc(head(level=0))), bad("level"))  # validation still first

    def test_running_gui_application_renders(self):
        if not self.needs_qt():
            return
        self.assertIs(studio_pdf._gui_app(), APP)
        self.assert_pdf(render(SAMPLE))


class RenderTests(PdfCase):
    def test_sample_is_a_pdf_with_title_and_creator(self):
        if not self.needs_qt():
            return
        data = render(SAMPLE)
        self.assert_pdf(data)
        self.assertIn(b"/Title (\xfe\xff" + "Rapor".encode("utf-16-be") + b")", data)
        self.assertIn(b"/Creator (\xfe\xff" + "JARVIS".encode("utf-16-be") + b")", data)
        self.assertIn(b"/MediaBox [0 0 595", data)  # A4 width in points

    def test_document_is_plain_text_inserts(self):
        if not self.needs_qt():
            return
        title, blocks = studio_docx.validate(SAMPLE)
        text = studio_pdf._document(title, blocks).toPlainText()
        self.assertEqual(text.split("\n")[:6], ["Rapor", "Bir", "İki", "Üç", "satır a", "satır b"])
        for cell in ("Ad", "Not", "Ali", "Ayşe", "90", "x"):
            self.assertIn("\n" + cell + "\n", text)

    def test_markup_stays_literal_and_nothing_is_fetched(self):
        if not self.needs_qt():
            return
        sample = doc(para(MARKUP), table([[MARKUP]]), head(MARKUP), title=MARKUP)
        title, blocks = studio_docx.validate(sample)
        document = studio_pdf._document(title, blocks)
        text = document.toPlainText()
        self.assertEqual(text.split("\n")[:2], [MARKUP, MARKUP])  # title, then the paragraph
        self.assertEqual(text.count(MARKUP), 4)  # title, paragraph, cell and heading, each literal
        with mock.patch.object(socket, "socket", side_effect=AssertionError("network")), \
                mock.patch.object(socket, "create_connection", side_effect=AssertionError("network")):
            self.assert_pdf(render(sample))

    def test_hostile_text_renders_or_is_refused(self):
        if not self.needs_qt():
            return
        injection = ") /URI (http://x) /S /JavaScript /Launch ("

        def check(value):
            result = render(value)
            if isinstance(result, Refused):
                self.assertTrue(result.reason.startswith("bad_input:"), result)
            else:
                self.assert_pdf(result)

        each(self, [doc(para(injection)), doc(table([[injection]]))] + hostile_docs(), check)
        # Qt copies the title as text into the XMP metadata, so the token would reach the bytes: refused
        self.assertEqual(render(doc(title=injection)), Refused("render_failed"))
        self.assertEqual(render(doc(title="a /EmbeddedFile b")), Refused("render_failed"))

    def test_two_renders_differ_only_in_the_date(self):
        if not self.needs_qt():
            return
        first, second = render(SAMPLE), render(SAMPLE)
        self.assertRegex(first, DATE)  # Qt stamps the wall-clock creation date; it cannot be set
        self.assertRegex(first, XMP_DATE)
        self.assertIn(NULL_ID, first)  # the document id is pinned to a null uuid
        self.assertEqual(undated(first), undated(second))

    def test_no_file_is_created(self):
        if not self.needs_qt():
            return
        here = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                with mock.patch.object(builtins, "open", side_effect=AssertionError("open")), \
                        mock.patch.object(io, "open", side_effect=AssertionError("open")), \
                        mock.patch.object(os, "open", side_effect=AssertionError("open")):
                    data = render(SAMPLE)
            finally:
                os.chdir(here)
            self.assert_pdf(data)
            self.assertEqual(os.listdir(tmp), [])

    def test_output_over_the_cap_is_refused(self):
        if not self.needs_qt():
            return
        data = render(SAMPLE)
        self.assert_pdf(data)
        with mock.patch.object(studio_pdf, "MAX_BYTES", len(data)):
            self.assert_pdf(render(SAMPLE))
        with mock.patch.object(studio_pdf, "MAX_BYTES", len(data) - 1):
            self.assertEqual(render(SAMPLE), Refused("too_large"))
        self.assertEqual(studio_pdf.MAX_BYTES, 2 * 1024 * 1024)

    def test_unexpected_qt_error_is_a_refusal(self):
        if not self.needs_qt():
            return
        with mock.patch.object(QtGui, "QPdfWriter", side_effect=RuntimeError("qt")):
            self.assertEqual(render(SAMPLE), Refused("render_failed"))
        with mock.patch.object(QtGui, "QTextDocument", side_effect=MemoryError()):
            self.assertEqual(render(SAMPLE), Refused("render_failed"))


class LayoutBudgetTests(unittest.TestCase):
    """Validated input whose layout is too big is refused before the writer probe, the GUI or any Qt object."""

    LINES, CELLS, WRAP = studio_pdf.MAX_LAYOUT_LINES, studio_pdf.MAX_LAYOUT_CELLS, studio_pdf.WRAP

    def over(self, value):
        return studio_pdf._over_budget(*studio_docx.validate(value))

    def assert_refused_early(self, value, expected=Refused("too_large")):
        self.assertIsInstance(studio_docx.validate(value), tuple)  # the validator accepts it
        with mock.patch.object(studio_pdf.studio_deps, "require", side_effect=AssertionError("probed")), \
                mock.patch.object(studio_pdf, "_gui_app", side_effect=AssertionError("gui")), \
                mock.patch.object(studio_pdf, "_write", side_effect=AssertionError("laid out")):
            self.assertEqual(render(value), expected)

    def test_review_probes_are_refused_before_layout(self):
        self.assert_refused_early(doc(*[para("x\n" * 10000) for _ in range(24)]), PARA_LONG)  # K167 ceiling first
        self.assert_refused_early(doc(table([[""] * 50] * 1000)))

    def test_line_cap_boundary(self):
        # the title is one line and every empty paragraph one more
        self.assertFalse(studio_pdf._over_budget("t", [("paragraph", "")] * (self.LINES - 1)))
        self.assertTrue(studio_pdf._over_budget("t", [("paragraph", "")] * self.LINES))
        self.assertTrue(studio_pdf._over_budget("t", [("paragraph", "")] * (self.LINES - 2) + [("heading", "h", 1)] * 2))

    def test_lines_add_up_across_blocks(self):
        half = "\n" * (self.LINES // 2)
        self.assertFalse(self.over(doc(para(half))))
        self.assert_refused_early(doc(para(half), head("h"), para(half)), PARA_LONG)  # K167 ceiling first

    def test_every_break_character_counts(self):
        for sep in ("\n", "\r", "\r\n", "\u2028", "\u2029", "\ufdd0", "\ufdd1", "\x85", "\v", "\f", "\x1c", "\x1d", "\x1e"):
            with self.subTest(sep=repr(sep)):
                text = sep * self.LINES
                self.assertTrue(studio_pdf._over_budget("t", [("paragraph", text)]))
                self.assertTrue(studio_pdf._over_budget("t", [("heading", text, 1)]))
                self.assertTrue(studio_pdf._over_budget(text, []))
                self.assertTrue(studio_pdf._over_budget("t", [("table", [[text]], False)]))

    def test_breaks_inside_cells_and_headings_count(self):
        cell = "\n" * 3999
        self.assert_refused_early(doc(table([[cell]] * 6)))
        self.assert_refused_early(doc(*[head("\n" * 499 + "h") for _ in range(41)]))

    def test_cell_cap_boundary(self):
        self.assertFalse(self.over(doc(table([[""] * 50] * (self.CELLS // 50)))))
        self.assert_refused_early(doc(table([[""] * 50] * (self.CELLS // 50)), table([[""]])))

    def test_ragged_rows_are_charged_as_padded(self):
        rows = [[""] * 50] + [[""]] * (self.CELLS // 50)  # few given cells, rows x 50 drawn
        self.assertLess(sum(map(len, rows)), self.CELLS)
        self.assert_refused_early(doc(table(rows)))

    def test_cells_add_up_across_tables(self):
        self.assert_refused_early(doc(*[table([[""] * 50] * 20) for _ in range(self.CELLS // 1000 + 1)]))

    def test_long_text_wraps_into_lines(self):
        self.assertEqual(studio_pdf._extra_lines("x" * 20000), 20000 // self.WRAP)
        self.assertEqual(studio_pdf._extra_lines("x" * 4000, 10), 4000 * 10 // self.WRAP)
        self.assertFalse(self.over(doc(*[para("x" * 20000) for _ in range(24)])))  # full-width prose fits
        self.assertTrue(studio_pdf._over_budget("t", [("paragraph", "x" * 60 * self.LINES)]))

    def test_narrow_column_wraps_more(self):
        self.assertFalse(studio_pdf._over_budget("t", [("table", [["x" * 4000]] * 35, False)]))
        self.assert_refused_early(doc(table([["x" * 4000] + [""] * 9] * 35)), DOC_LONG)  # 10 columns; K167 first
        self.assert_refused_early(doc(table([["x" * 4000] + [""] * 49] * 100)), DOC_LONG)  # the 14 s probe
        # under both ceilings (50 x 2000 = 100000 chars): only the width multiplier pushes it over the line budget
        wide = [["x" * 2000] * 50]
        self.assertLessEqual(sum(studio_pdf._extra_lines(text) for text in wide[0]) + 51, self.LINES)
        self.assert_refused_early(doc(table(wide)))

    def test_caps_stay_well_below_the_validator(self):
        self.assertLessEqual(self.CELLS * 10, studio_docx.MAX_TOTAL_CELLS)
        self.assertEqual((self.LINES, self.CELLS, self.WRAP), (20000, 5000, 60))

    def test_sample_and_hostile_docs_fit(self):
        for value in [SAMPLE] + hostile_docs():
            checked = studio_docx.validate(value)
            if isinstance(checked, tuple):
                self.assertFalse(studio_pdf._over_budget(*checked))


PARA_LONG, DOC_LONG = Refused("too_long:paragraph:8000"), Refused("too_long:document:120000")
BIDI_PARA_LONG, BIDI_DOC_LONG = Refused("too_long:paragraph:2000"), Refused("too_long:document:30000")
WEAK_NUMBER_PAIRS = ("א1", "a١", "ا1")  # Hebrew + EN, Latin + AN, Arabic + EN
# the 12 controls the spec names, written out here so a control dropped from the implementation fails
SPEC_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
# no bidi class in Python 3.13's unicode 15.1, yet Qt shapes them right-to-left: unassigned Hebrew and NKo, Garay (16.0)
UNKNOWN_RTL = ("׿", "߻", "\U00010d40")


class SizeCeilingTests(PdfCase):
    """K167: raw text over a fixed ceiling is refused before the layout estimate and before any Qt object."""

    def assert_refused_before_qt(self, value, expected):
        self.assertIsInstance(studio_docx.validate(value), tuple)  # the validator accepts it
        guards = {name: mock.Mock(side_effect=AssertionError(name)) for name in ("QTextDocument", "QPdfWriter")}
        with contextlib.ExitStack() as stack:
            if QtGui is not None:
                for name, guard in guards.items():
                    stack.enter_context(mock.patch.object(QtGui, name, guard))
            stack.enter_context(mock.patch.object(studio_pdf, "_over_budget", side_effect=AssertionError("estimated")))
            stack.enter_context(mock.patch.object(studio_pdf.studio_deps, "require", side_effect=AssertionError("probed")))
            stack.enter_context(mock.patch.object(studio_pdf, "_gui_app", side_effect=AssertionError("gui")))
            result = render(value)
        self.assertEqual(result, expected)
        for guard in guards.values():
            guard.assert_not_called()

    def passes(self, value):
        return studio_pdf._too_long(*studio_docx.validate(value)) is None

    def test_review_probe_and_weak_numbers_are_refused_before_qt(self):
        self.assert_refused_before_qt(doc(*[para("א1" * 10000) for _ in range(24)]), BIDI_PARA_LONG)  # 480k
        self.assert_refused_before_qt(doc(para("aא" * 10000)), BIDI_PARA_LONG)  # the earlier 60 s+ probe
        for pair in WEAK_NUMBER_PAIRS:
            with self.subTest(pair=ascii(pair)):
                self.assert_refused_before_qt(doc(para(pair * 1001)), BIDI_PARA_LONG)
                self.assert_refused_before_qt(doc(para(pair * 2000)), BIDI_PARA_LONG)  # the review's 0.37 s paragraph
                self.assert_refused_before_qt(doc(*[para(pair * 1000) for _ in range(16)]), BIDI_DOC_LONG)
        self.assertEqual(studio_pdf.BIDI_CONTROLS, SPEC_CONTROLS)
        for mark in sorted(SPEC_CONTROLS):
            with self.subTest(mark=ascii(mark)):
                self.assert_refused_before_qt(doc(para(mark * 20000)), BIDI_PARA_LONG)

    def test_characters_without_a_known_bidi_class_fail_closed(self):
        long_para = para("x" * 2001)
        for char in UNKNOWN_RTL + ("͸", "﷐"):  # also unassigned Greek and a noncharacter
            with self.subTest(char=ascii(char)):
                self.assert_refused_before_qt(doc(para(("a" + char) * 1001)), BIDI_PARA_LONG)
                self.assert_refused_before_qt(doc(*[para(("a" + char) * 1000) for _ in range(16)]), BIDI_DOC_LONG)
                self.assert_refused_before_qt(doc(long_para, para(char)), BIDI_PARA_LONG)
                self.assert_refused_before_qt(doc(long_para, title="t" + char), BIDI_PARA_LONG)
                self.assert_refused_before_qt(doc(long_para, table([["a", char]])), BIDI_PARA_LONG)
                self.assert_refused_before_qt(doc(long_para, head(char)), BIDI_PARA_LONG)
        # the review's 9.7 s / 10.5 s documents: 120000 chars that kept the plain ceilings
        for char in UNKNOWN_RTL:
            with self.subTest(review=ascii(char)):
                pairs = ("a" + char) * 4000
                self.assert_refused_before_qt(doc(*[para(pairs)] * 14, para(pairs[:7999]), title="t"), BIDI_PARA_LONG)
        self.assertTrue(self.passes(doc(para("é" * 1001))))  # assigned left-to-right non-ASCII stays plain

    def test_plain_ceilings_boundary(self):
        self.assertTrue(self.passes(doc(para("x" * 8000))))
        self.assert_refused_before_qt(doc(para("x" * 8001)), PARA_LONG)
        full = [para("x" * 8000) for _ in range(14)]
        self.assertTrue(self.passes(doc(*full, para("x" * 7999), title="t")))  # 1 + 14 x 8000 + 7999 = 120000
        self.assert_refused_before_qt(doc(*full, para("x" * 8000), title="t"), DOC_LONG)

    def test_bidi_ceilings_boundary(self):
        self.assertTrue(self.passes(doc(para("א" + "x" * 1999))))
        self.assert_refused_before_qt(doc(para("א" + "x" * 2000)), BIDI_PARA_LONG)
        full = [para("x" * 2000) for _ in range(14)]
        self.assertTrue(self.passes(doc(*full, para("x" * 1999), title="א")))  # 1 + 14 x 2000 + 1999 = 30000
        self.assert_refused_before_qt(doc(*full, para("x" * 2000), title="א"), BIDI_DOC_LONG)

    def test_one_bidi_char_anywhere_lowers_every_ceiling(self):
        long_para, long_cell = para("x" * 2001), table([["x" * 2001]])
        self.assertTrue(self.passes(doc(long_para, long_cell)))
        self.assert_refused_before_qt(doc(long_para, title="Rא"), BIDI_PARA_LONG)  # only in the title
        self.assert_refused_before_qt(doc(long_para, table([["a", "١"]])), BIDI_PARA_LONG)  # only in one cell
        self.assert_refused_before_qt(doc(long_cell, head("ا")), BIDI_PARA_LONG)  # only in a heading
        for mark in sorted(SPEC_CONTROLS):
            with self.subTest(mark=ascii(mark)):
                self.assert_refused_before_qt(doc(long_para, para(mark)), BIDI_PARA_LONG)
        many = [para("x" * 2000) for _ in range(16)]
        self.assertTrue(self.passes(doc(*many)))
        self.assert_refused_before_qt(doc(*many, para("א")), BIDI_DOC_LONG)
        # Latin digits, accents and other non-ASCII left-to-right or neutral text keep the plain ceilings
        self.assertTrue(self.passes(doc(para("1éçş€ " * 1300))))

    def test_refusal_writes_nothing_and_names_the_ceiling(self):
        with mock.patch.object(builtins, "open", side_effect=AssertionError("open")) as opened, \
                mock.patch.object(io, "open", side_effect=AssertionError("io.open")) as io_opened:
            for value in (doc(para("x" * 8001)), doc(para("א" * 2001)), doc(*[para("x" * 8000)] * 16)):
                result = render(value)
                self.assertIsInstance(result, Refused)
                self.assertNotIsInstance(result, bytes)
        opened.assert_not_called()
        io_opened.assert_not_called()
        note = studio_pdf.too_long_note
        self.assertEqual(note(PARA_LONG), "belge çok uzun, PDF üretilmedi (paragraf sınırı 8000 karakter)")
        self.assertEqual(note(BIDI_DOC_LONG), "belge çok uzun, PDF üretilmedi (belge sınırı 30000 karakter)")
        self.assertIn("120000", note(DOC_LONG))
        self.assertIn("2000", note(BIDI_PARA_LONG))
        for other in (Refused("too_large"), Refused("too_long:x:1"), Refused("too_long"), b"%PDF-", None, 7):
            self.assertIsNone(note(other))
        each(self, HOSTILE_TEXT, lambda text: self.assertIn(type(note(Refused(text))), (str, type(None))))

    def test_worst_docs_under_the_ceilings_render_in_time(self):
        if not self.needs_qt():
            return
        bidi_text = "aא1١" * 500  # a direction change and a weak number at every character
        worst = {
            "plain": doc(*[para("x" * 8000)] * 14, para("x" * 7999), title="t"),  # 120000 chars with the title
            "bidi": doc(*[para(bidi_text)] * 14, para(bidi_text[:1999]), title="t"),  # 30000 chars with the title
        }
        for name, value in worst.items():
            with self.subTest(doc=name):
                self.assertTrue(self.passes(value))
                for _ in range(3):
                    start = time.process_time()
                    data = render(value)
                    took = time.process_time() - start
                    self.assert_pdf(data)
                    self.assertLess(took, 10.0)  # CPU seconds, so a loaded machine cannot fail it; a generous bound


class UndatedTests(unittest.TestCase):
    """The date normaliser, on fixed bytes: two renders seconds apart must compare equal, real changes must not."""

    PDF = (b"/Title (Rapor) /CreationDate (D:20261209234911+03'00') /ModDate (D:20261209234911+03'00')\n"
           b'<rdf:Description xmp:CreatorTool="JARVIS" xmp:CreateDate="2026-12-09T23:49:11+03:00"'
           b' xmp:ModifyDate="2026-12-09T23:49:11+03:00" xmp:MetadataDate="2026-12-09T23:49:11+03:00"/>\n'
           b"<xmp:CreateDate>2026-12-09T23:49:11+03:00</xmp:CreateDate>\n"
           b"BT (2026-12-09T23:49:11+03:00) Tj ET")

    def test_each_date_form_is_ignored(self):
        for old, new in (
            (b"(D:20261209234911+03'00') /ModDate", b"(D:20261209234912+03'00') /ModDate"),
            (b"/ModDate (D:20261209234911", b"/ModDate (D:20261209234912"),
            (b'CreateDate="2026-12-09T23:49:11', b'CreateDate="2026-12-09T23:49:12'),
            (b'ModifyDate="2026-12-09T23:49:11', b'ModifyDate="2026-12-09T23:49:12'),
            (b'MetadataDate="2026-12-09T23:49:11', b'MetadataDate="2026-12-09T23:49:12'),
            (b"<xmp:CreateDate>2026-12-09T23:49:11", b"<xmp:CreateDate>2026-12-09T23:49:12"),
        ):
            with self.subTest(old=old):
                other = self.PDF.replace(old, new, 1)
                self.assertNotEqual(other, self.PDF)
                self.assertEqual(undated(other), undated(self.PDF))

    def test_other_changes_still_differ(self):
        for old, new in (
            (b'CreatorTool="JARVIS"', b'CreatorTool="JARVIZ"'),
            (b"BT (2026-12-09T23:49:11", b"BT (2026-12-09T23:49:12"),
            (b"/Title (Rapor)", b"/Title (Rapoz)"),
        ):
            with self.subTest(old=old):
                other = self.PDF.replace(old, new, 1)
                self.assertNotEqual(other, self.PDF)
                self.assertNotEqual(undated(other), undated(self.PDF))


class StaticTests(unittest.TestCase):
    def setUp(self):
        self.src = SOURCE.read_text(encoding="utf-8")
        self.tree = ast.parse(self.src)

    def test_no_markup_entry_point(self):
        for word in ("setHtml", "insertHtml", "setMarkdown", "def heartbeat", "project_folders"):
            self.assertNotIn(word, self.src)

    def test_no_builtin_open_call(self):
        self.assertIsNone(re.search(r"(?<![.\w])open\(", self.src))

    def test_no_process_or_network_import(self):
        roots = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                roots |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                roots.add((node.module or "").split(".")[0])
        self.assertEqual(roots & {"subprocess", "socket", "urllib", "requests", "http"}, set())
        self.assertIn("PySide6", roots)

    def test_pyside6_is_imported_lazily(self):
        top = set()
        for node in self.tree.body:
            if isinstance(node, ast.Import):
                top |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                top.add((node.module or "").split(".")[0])
        self.assertEqual(top, {"jarvis"})


if __name__ == "__main__":
    unittest.main()
