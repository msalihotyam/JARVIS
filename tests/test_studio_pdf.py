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
import subprocess
import sys
import tempfile
import threading
import time
import types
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


QUIT_CHILD = """
import threading
from PySide6 import QtCore, QtGui
from jarvis import studio_pdf
app = QtGui.QGuiApplication([])
value = {"title": "T", "blocks": [{"type": "paragraph", "text": "hello"}] * 300}
started = threading.Event()
def work():
    while isinstance(studio_pdf.render_pdf(value), bytes):
        started.set()
threading.Thread(target=work, daemon=True).start()
if started.wait(60):
    QtCore.QTimer.singleShot(50, app.quit)
    app.exec()
    print("quit", flush=True)
"""

# a render that never ends, and an exit that waits for it only a moment; the text is still unflushed then
LONG_CHILD = """
import threading
from PySide6 import QtGui
from jarvis import studio_pdf
app = QtGui.QGuiApplication([])
write, started = studio_pdf._write, threading.Event()
def slow(title, blocks):
    started.set()
    while True:
        write(title, blocks)
studio_pdf._write, studio_pdf.EXIT_WAIT = slow, 0.1
value = {"title": "T", "blocks": [{"type": "table", "rows": [["hello"] * 10] * 100}]}
threading.Thread(target=studio_pdf.render_pdf, args=(value,), daemon=True).start()
if started.wait(60):
    print("quit", end="")
"""

# a render that is over, then a normal end with a generator still open: Python closes it on its way down
SHORT_CHILD = """
from PySide6 import QtGui
from jarvis import studio_pdf
app = QtGui.QGuiApplication([])
value = {"title": "T", "blocks": [{"type": "paragraph", "text": "p"}]}
print(isinstance(studio_pdf.render_pdf(value), bytes), end="")
def steps():
    yield
left = steps()
next(left)
"""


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


    def test_quit_during_render_does_not_crash(self):
        """The main thread ends the application while a daemon thread is laying out page after page."""
        if not self.needs_qt():
            return
        child = [sys.executable, "-c", QUIT_CHILD]
        env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
        # two at once: the unprotected code got through a single exit about once in fifteen
        running = [subprocess.Popen(child, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                   for _ in range(2)]
        try:
            ends = [(one.communicate(timeout=120)[0].strip(), one.returncode) for one in running]
        finally:
            for one in running:
                one.kill()
        self.assertEqual(ends, [(b"quit", 0)] * 2)

    def test_exit_during_a_long_render_is_clean(self):
        """The render outlasts the wait: the process ends at once, without Qt's exit under a running layout."""
        if not self.needs_qt():
            return
        env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
        running = [subprocess.Popen([sys.executable, "-c", LONG_CHILD], cwd=ROOT, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL) for _ in range(2)]
        try:
            ends = [(one.communicate(timeout=120)[0].strip(), one.returncode) for one in running]
        finally:
            for one in running:
                one.kill()
        self.assertEqual(ends, [(b"quit", 0)] * 2)

    def test_exit_during_a_long_render_keeps_the_status(self):
        """The forced end carries the status the process was ending with, and a caught exit is not one."""
        if not self.needs_qt():
            return
        endings = {"raise SystemExit(0)": 0, "raise SystemExit(7)": 7, "import sys; sys.exit('text')": 1, "1 / 0": 1,
                       **{f"try:\n    {what}\nexcept SystemExit:\n    pass": 0  # the second leaves a module frame of its own
                      for what in ("raise SystemExit(7)", "exec('raise SystemExit(7)')")}}
        if not hasattr(sys, "monitoring"):  # Python 3.11 cannot see the status
            endings = dict.fromkeys(endings, 0)
        env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
        running = [subprocess.Popen([sys.executable, "-c", LONG_CHILD + ending], cwd=ROOT, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) for ending in endings]
        try:
            ends = [(one.communicate(timeout=120)[0].strip(), one.returncode) for one in running]
        finally:
            for one in running:
                one.kill()
        self.assertEqual(dict(zip(endings, ends)), {ending: (b"quit", status) for ending, status in endings.items()})

    def test_a_normal_exit_after_a_render_is_silent(self):
        """The watch ends with the process: nothing of it runs while Python takes itself down."""
        if not self.needs_qt():
            return
        env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
        one = subprocess.run([sys.executable, "-c", SHORT_CHILD], cwd=ROOT, env=env, capture_output=True, timeout=120)
        self.assertEqual((one.stdout, one.stderr, one.returncode), (b"True", b"", 0))

    def test_status_of_an_exception(self):
        for exc, status in ((SystemExit(), 0), (SystemExit(None), 0), (SystemExit(0), 0), (SystemExit(3), 3),
                            (SystemExit(True), 1), (SystemExit(-1), -1), (SystemExit("text"), 1), (SystemExit(""), 1),
                            (SystemExit(1.0), 1), (SystemExit(2**31), -1), (SystemExit(-(2**31) - 1), -1),
                            (ValueError(0), 1), (KeyboardInterrupt(), 1)):
            with self.subTest(exc=repr(exc)):
                self.assertEqual(studio_pdf._status(exc), status)

    def test_status_is_noted_only_when_the_main_module_ends(self):
        def ending():  # called in place of the interpreter, on a thread: the test runner is a main module too
            studio_pdf._on_unwind(sys._getframe().f_code.replace(co_name=name), 0, SystemExit(7))

        for name, module, noted in (("<module>", "__main__", {"status": 7}), ("<module>", "other", {}),
                                    ("main", "__main__", {})):
            with self.subTest(name=name, module=module), mock.patch.dict(studio_pdf._EXIT, clear=True):
                run = types.FunctionType(ending.__code__, {"__name__": module, "studio_pdf": studio_pdf, "sys": sys,
                                                           "SystemExit": SystemExit}, "run", None, ending.__closure__)
                thread = threading.Thread(target=run)
                thread.start()
                thread.join()
                self.assertEqual(studio_pdf._EXIT, noted)

    def test_status_watch_takes_one_free_tool_number(self):
        ours, other = studio_pdf.__name__, "other"
        for taken, used, watched in (({}, [3], 3), ({3: ours}, [], 3), ({3: other}, [4], 4),
                                     ({3: other, 4: ours}, [], 4), ({3: other, 4: other}, [], None)):
            with self.subTest(taken=taken):
                held = dict(taken)
                fake = mock.Mock(**{"get_tool.side_effect": held.get, "use_tool_id.side_effect": held.__setitem__})
                with mock.patch.object(sys, "monitoring", fake, create=True), \
                        mock.patch.dict(studio_pdf._EXIT, clear=True):
                    studio_pdf._watch_status()
                    seen = fake.set_events.call_args_list[:]
                    studio_pdf._on_exit()
                self.assertEqual([one.args[0] for one in fake.use_tool_id.call_args_list], used)
                events = [] if watched is None else [mock.call(watched, fake.events.PY_UNWIND)]
                self.assertEqual(seen, events)
                self.assertEqual(fake.free_tool_id.call_args_list, [] if watched is None else [mock.call(watched)])
        with mock.patch.object(sys, "monitoring", None, create=True):
            studio_pdf._watch_status()  # Python 3.11: nothing to watch with

    def test_exit_leaves_only_under_a_running_render(self):
        for free, running, leaves, status in ((True, True, 0, 7), (False, False, 0, 7), (False, True, 1, 7),
                                              (False, True, 1, 0)):
            with self.subTest(free=free, running=running, status=status):
                lock = mock.Mock(**{"acquire.return_value": free})
                state = {"lock": lock, **({"running": True} if running else {}),
                         **({"status": status} if status else {})}
                with mock.patch.dict(studio_pdf._EXIT, state, clear=True), mock.patch("os._exit") as leave, \
                        mock.patch.object(sys, "stdout", None):  # a windowed application has no streams
                    studio_pdf._on_exit()
                self.assertEqual(leave.call_args_list, [mock.call(status)] * leaves)

    def test_a_render_is_marked_running_only_while_it_runs(self):
        if not self.needs_qt():
            return
        for end in ({"return_value": b"%PDF"}, {"side_effect": RuntimeError("boom")}):
            seen = []
            built = mock.Mock(**end)

            def write(title, blocks):
                seen.append("running" in studio_pdf._EXIT)
                return built()

            with mock.patch.object(studio_pdf, "_write", write):
                render(SAMPLE)
            self.assertEqual((seen, "running" in studio_pdf._EXIT), ([True], False))

    def test_no_render_starts_once_the_exit_began(self):
        if not self.needs_qt():
            return
        built = mock.patch.object(studio_pdf, "_write", side_effect=AssertionError("built while closing"))
        with built, mock.patch.dict(studio_pdf._EXIT, {"hooked": True, "closing": True}):
            self.assertEqual(render(SAMPLE), NEEDS_GUI)

    def test_render_holds_the_lock_and_hooks_the_exit_once(self):
        if not self.needs_qt():
            return
        held = []

        def write(title, blocks):
            held.append(studio_pdf._EXIT["lock"].locked())
            return b"%PDF"

        with mock.patch.dict(studio_pdf._EXIT, clear=True), mock.patch.object(studio_pdf, "_write", write), \
                mock.patch("atexit.register") as register:
            self.assertEqual([render(SAMPLE), render(SAMPLE)], [b"%PDF"] * 2)
            self.assertFalse(studio_pdf._EXIT["lock"].locked())
        self.assertEqual(held, [True, True])
        register.assert_called_once_with(studio_pdf._on_exit)

    def test_exit_waits_for_the_running_render_but_not_for_ever(self):
        for free in (True, False):
            with self.subTest(free=free):
                lock = mock.Mock(**{"acquire.return_value": free})
                with mock.patch.dict(studio_pdf._EXIT, {"lock": lock}):
                    studio_pdf._on_exit()
                    self.assertIn("closing", studio_pdf._EXIT)
                lock.acquire.assert_called_once_with(timeout=30)
                self.assertEqual(lock.release.call_count, int(free))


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


def runs(*pieces):
    """A paragraph of (text, *marks) pieces."""
    return {"type": "paragraph", "runs": [{"text": text, "marks": list(marks)} for text, *marks in pieces]}


def listing(*items, **extra):
    """A list of plain texts (level 1) or (text, level) pairs."""
    pairs = [(item, 1) if type(item) is str else item for item in items]
    return {"type": "list", "items": [{"text": text, "level": level} for text, level in pairs], **extra}


RICH = {
    **doc(
        runs(("düz ",), ("kalın ", "bold"), ("eğik ", "italic"), ("ikisi", "bold", "italic")),
        listing("bir", ("iki", 2), ("üç", 3), ("dört", 2), "beş", ("altı", 2), ordered=True),
        para("ara"),
        listing("madde"),
    ),
    "page_header": "Üst bilgi", "page_footer": "Alt bilgi", "page_numbers": True,
}
LONG = [para("abc def " * 20) for _ in range(200)]  # many pages
PAGE_OBJECT = re.compile(rb"/Type\s*/Page\b")


class RichRefusalTests(PdfCase):
    """DOCXRICH1: the new parts are refused with the Word producer's reasons, then meet the same early budgets."""

    def test_new_refusals_equal_the_word_producer(self):
        def check(pair):
            value, field = pair
            with lib_missing():
                self.assertEqual((studio_docx.render_docx(value), render(value)), (bad(field), bad(field)))

        each(self, (
            (doc(runs(("x", "underline"))), "mark"),
            (doc(listing(("x", 4))), "level"),
            (doc(listing(*["x"] * 501)), "items"),
            (doc({"type": "paragraph", "runs": []}), "runs"),
            (doc(listing("x", ordered=1)), "ordered"),
            ({**doc(), "page_header": "a\nb"}, "page_header"),
            ({**doc(), "page_footer": ""}, "page_footer"),
            ({**doc(), "page_numbers": 1}, "page_numbers"),
        ), check)

    def test_new_texts_meet_the_size_ceilings(self):
        self.assertEqual(studio_pdf._too_long(*studio_docx.validate(doc(runs(("x" * 8001, "bold"))))), PARA_LONG)
        self.assertEqual(studio_pdf._too_long(*studio_docx.validate(doc(listing("x" * 8001)))), PARA_LONG)
        for value in (listing("א"), runs(("א",))):  # one right-to-left letter lowers the ceiling for all text
            self.assertEqual(studio_pdf._too_long(*studio_docx.validate(doc(para("x" * 2001), value))), BIDI_PARA_LONG)
        for key in ("page_header", "page_footer"):
            value = {**doc(para("x" * 2001)), key: "א"}
            self.assertEqual(studio_pdf._too_long(*studio_docx.validate(value)), BIDI_PARA_LONG)

    def test_new_parts_count_toward_the_line_budget(self):
        room = studio_pdf.MAX_LAYOUT_LINES - 1  # the title is one line
        for block, lines in (
            (("list", [(1, "", None)] * 3, False), 3),
            (("list", [(1, "x" * 60, None)], False), 3),  # half a page wide: two more lines, not one
            (("runs", "a\nb", [("a\nb", False, False)]), 2),
            (("page", "x", None, False), 1),
            (("page", "x", "y", True), 2),
            (("page", None, None, True), 0),
        ):
            with self.subTest(block=block[0], lines=lines):
                self.assertFalse(studio_pdf._over_budget("t", [("paragraph", "")] * (room - lines) + [block]))
                self.assertTrue(studio_pdf._over_budget("t", [("paragraph", "")] * (room - lines + 1) + [block]))


class RichDocumentTests(PdfCase):
    """DOCXRICH1: what the text document holds for each new part."""

    def blocks(self, value):
        """[(text, QTextBlock)] after the title; the document is kept alive on the test."""
        self.document = studio_pdf._document(*studio_docx.validate(value))
        block, out = self.document.begin().next(), []
        while block.isValid():
            out.append((block.text(), block))
            block = block.next()
        return out

    def fragments(self, block):
        out, step = [], block.begin()
        while not step.atEnd():
            fmt = step.fragment().charFormat()
            out.append((step.fragment().text(), fmt.fontWeight() == QtGui.QFont.Weight.Bold, fmt.fontItalic()))
            step += 1
        return out

    def test_marked_runs(self):
        if not self.needs_qt():
            return
        self.assertEqual(self.fragments(self.blocks(RICH)[0][1]), [
            ("düz ", False, False), ("kalın ", True, False), ("eğik ", False, True), ("ikisi", True, True)])

    def test_list_levels_numbers_and_styles(self):
        if not self.needs_qt():
            return
        style = QtGui.QTextListFormat.Style
        found = [(text, block.textList().format().indent(), block.textList().itemNumber(block), block.textList().format().style())
                 for text, block in self.blocks(RICH) if block.textList()]
        self.assertEqual(found, [
            ("bir", 1, 0, style.ListDecimal), ("iki", 2, 0, style.ListLowerAlpha), ("üç", 3, 0, style.ListLowerRoman),
            ("dört", 2, 1, style.ListLowerAlpha), ("beş", 1, 1, style.ListDecimal),
            ("altı", 2, 0, style.ListLowerAlpha),  # a new sub-list starts again
            ("madde", 1, 0, style.ListDisc)])

    def test_block_after_a_list_is_no_item(self):
        if not self.needs_qt():
            return
        for after in (para("son"), runs(("son",)), head("son")):
            text, block = self.blocks(doc(listing("x"), after))[1]
            self.assertEqual((text, block.textList(), block.blockFormat().indent()), ("son", None, 0))

    def test_two_lists_in_a_row_are_two_lists(self):
        if not self.needs_qt():
            return
        found = self.blocks(doc(listing("a", ordered=True), listing("b", ordered=True)))
        self.assertEqual([block.textList().itemNumber(block) for _, block in found], [0, 0])

    def test_marked_item(self):
        if not self.needs_qt():
            return
        item = {"runs": [{"text": "a"}, {"text": "b", "marks": ["bold"]}]}
        (_, block), = self.blocks(doc({"type": "list", "items": [item]}))
        self.assertEqual(self.fragments(block), [("a", False, False), ("b", True, False)])

    def test_marker_does_not_take_the_look_of_the_text_before(self):
        if not self.needs_qt():
            return
        for before in (runs(("x", "bold", "italic")), head("x")):
            for _, block in self.blocks(doc(before, listing("a", "b", ("c", 2))))[1:]:
                fmt = block.charFormat()
                self.assertEqual((fmt.fontWeight() == QtGui.QFont.Weight.Bold, fmt.fontItalic(), fmt.fontPointSize()),
                                 (False, False, studio_pdf.BODY_POINTS))

    def test_a_break_inside_an_item_keeps_one_item(self):
        if not self.needs_qt():
            return
        for mark in ("\n", "\r", "\r\n", "\u2028", "\u2029", "\ufdd0", "\ufdd1"):
            with self.subTest(mark=ascii(mark)):
                self.assertEqual([text for text, _ in self.blocks(doc(listing(f"a{mark}b", "c")))], ["a\u2028b", "c"])

    def test_markup_in_new_parts_stays_literal(self):
        if not self.needs_qt():
            return
        found = self.blocks(doc(runs((MARKUP, "bold")), listing(MARKUP)))
        self.assertEqual([text for text, _ in found], [MARKUP, MARKUP])
        strip = studio_pdf._strip(QtGui.QPdfWriter(QtCore.QBuffer(self.document)), MARKUP, 1000)
        self.assertEqual(strip.toPlainText(), MARKUP)

    def test_old_documents_are_laid_out_as_before(self):
        if not self.needs_qt():
            return
        found = []
        for text, block in self.blocks(SAMPLE):
            piece = block.begin()
            fmt = None if piece.atEnd() else piece.fragment().charFormat()
            found.append((text, fmt and fmt.fontPointSize(), fmt and fmt.fontWeight() == QtGui.QFont.Weight.Bold,
                          block.textList(), block.blockFormat().propertyCount()))
        text_of = [row for row in found if row[0]]
        self.assertEqual(text_of, [
            ("Bir", 16, True, None, 0), ("İki", 14, True, None, 0), ("Üç", 12, True, None, 0),
            ("satır a", 11, False, None, 0), ("satır b", 11, False, None, 0),
            ("Ad", 11, True, None, 0), ("Not", 11, True, None, 0), ("Ali", 11, False, None, 0),
            ("Ayşe", 11, False, None, 0), ("90", 11, False, None, 0), ("x", 11, False, None, 0)])


class RichRenderTests(PdfCase):
    """DOCXRICH1: the finished file, and what is painted in the page margins."""

    def painted(self, value):
        """(bytes, [(text, right aligned)] of every margin text made)."""
        with mock.patch.object(studio_pdf, "_strip", wraps=studio_pdf._strip) as strip:
            data = render(value)
        self.assert_pdf(data)
        return data, [(call.args[1], len(call.args) > 3 and call.args[3]) for call in strip.call_args_list]

    def pages(self, data):
        return len(PAGE_OBJECT.findall(data))

    def test_each_new_part_changes_the_file(self):
        if not self.needs_qt():
            return
        without = undated(render(doc()))
        for value in (doc(runs(("x", "bold"))), doc(runs(("x", "italic"))), doc(listing("x"))):
            self.assert_pdf(render(value))
            self.assertNotEqual(undated(render(value)), without)  # the marks themselves: RichDocumentTests
        bare = undated(render({**doc(para("x")), "page_numbers": False}))
        for extra in ({"page_header": "x"}, {"page_footer": "x"}, {"page_numbers": True}):
            data = render({**doc(para("x")), **extra})
            self.assert_pdf(data)
            self.assertNotEqual(undated(data), bare)

    def test_header_footer_and_number_on_every_page(self):
        if not self.needs_qt():
            return
        data, strips = self.painted({**doc(*LONG), "page_header": "Üst", "page_footer": "Alt", "page_numbers": True})
        count = self.pages(data)
        self.assertGreater(count, 2)
        self.assertEqual(strips, [("Üst", False), ("Alt", False)] + [(str(n + 1), True) for n in range(count)])

    def test_no_page_number_unless_asked(self):
        if not self.needs_qt():
            return
        for extra in ({"page_header": "Üst"}, {"page_header": "Üst", "page_numbers": False}):
            self.assertEqual(self.painted({**doc(), **extra})[1], [("Üst", False)])

    def test_page_parts_keep_the_text_area_of_old_documents(self):
        if not self.needs_qt():
            return
        old, new = render(doc(*LONG)), render({**doc(*LONG), "page_numbers": True})
        self.assertEqual(self.pages(new), self.pages(old))

    def test_page_text_higher_than_the_margin_is_refused(self):
        if not self.needs_qt():
            return
        for key in ("page_header", "page_footer"):
            value = {**doc(), key: "W" * studio_docx.MAX_PAGE_TEXT}
            self.assert_pdf(render(value))
            with mock.patch.object(studio_pdf, "PAGE_POINTS", 60):
                self.assertEqual(render(value), Refused("render_failed"))

    def test_error_while_painting_is_a_refusal(self):
        if not self.needs_qt():
            return
        with mock.patch.object(QtGui.QPdfWriter, "newPage", return_value=False):
            self.assertEqual(render({**doc(*LONG), "page_numbers": True}), Refused("render_failed"))
        with mock.patch.object(QtGui.QPainter, "begin", return_value=False):
            self.assertEqual(render({**doc(), "page_numbers": True}), Refused("render_failed"))
        self.assert_pdf(render(RICH))  # the process and the next render are fine

    def test_old_documents_keep_the_old_print_path(self):
        if not self.needs_qt():
            return
        before = undated(render(SAMPLE))
        with mock.patch.object(studio_pdf, "_paint", side_effect=AssertionError("painted here")):
            self.assertEqual(undated(render(SAMPLE)), before)
            self.assertEqual(render(RICH), Refused("render_failed"))

    def test_rich_sample_renders_the_same_twice(self):
        if not self.needs_qt():
            return
        first = render(RICH)
        self.assert_pdf(first)
        self.assertEqual(undated(first), undated(render(RICH)))


class WholePagesTests(PdfCase):
    """PK4STUDIO1: line breaks, noncharacters and page texts come out whole."""

    def test_wide_footer_is_refused_by_validate(self):
        value = {**doc(para()), "page_footer": "a\tb" * 50}
        self.assertEqual(studio_docx.validate(value), bad("page_footer"))
        self.assertEqual(render(value), bad("page_footer"))

    def test_high_page_text_stays_on_the_paper(self):
        if not self.needs_qt():
            return
        margin = studio_pdf.MARGIN_CM / 2.54 * studio_pdf.RESOLUTION
        translate, strip, tops, sizes = QtGui.QPainter.translate, studio_pdf._strip, [], []

        def moved(painter, x, y):
            tops.append((y, painter.device().height()))
            translate(painter, x, y)

        def built(*args):
            made = strip(*args)
            sizes.append(made.size().height())
            return made

        highest = 0
        with mock.patch.object(QtGui.QPainter, "translate", moved), mock.patch.object(studio_pdf, "_strip", built):
            for points in range(20, 60):
                del tops[:], sizes[:]
                with mock.patch.object(studio_pdf, "PAGE_POINTS", points):
                    data = render({**doc(para()), "page_header": "a", "page_footer": "b"})
                if isinstance(data, Refused):
                    break
                (_, (header, _), (footer, paper)), size = tops, sizes[0]
                highest = max(highest, size)
                self.assertGreaterEqual(header, 0)
                self.assertLessEqual(header + size, margin)
                self.assertGreaterEqual(footer, paper - margin)
                self.assertLessEqual(footer + size, paper)
        self.assertEqual(data, Refused("render_failed"))
        self.assertGreater(highest, margin * 0.8)  # so high that the usual gap would push it off

    def test_footer_the_font_cannot_draw_is_refused_early(self):
        """A character no font has is refused by the name of its field, before the document is laid out."""
        if not self.needs_qt():
            return
        late = mock.patch.object(studio_pdf, "_document", side_effect=AssertionError("laid out"))
        glyphs = mock.patch.object(studio_pdf, "_glyphs", lambda text: [7, 0, 9] if "\u4e2d" in text else [7])
        for field in ("page_header", "page_footer"):
            with self.subTest(field=field), glyphs, late:
                self.assertEqual(render({**doc(para()), field: "a\u4e2d"}), bad(field))
        with glyphs:
            self.assert_pdf(render({**doc(para("\u4e2d")), "page_header": "a", "page_footer": "b"}))

    def test_page_text_in_a_font_too_high_is_refused_early(self):
        """The lines fit, but the font that stands in for the script is higher than the page font."""
        if not self.needs_qt():
            return
        strip = studio_pdf._strip

        def high(writer, text, *args):
            made = strip(writer, text, *args)
            if text == "tall":
                fmt = QtGui.QTextCharFormat()
                fmt.setFontPointSize(60)
                cursor = QtGui.QTextCursor(made)
                cursor.select(QtGui.QTextCursor.SelectionType.Document)
                cursor.mergeCharFormat(fmt)
            return made

        late = mock.patch.object(studio_pdf, "_document", side_effect=AssertionError("laid out"))
        with mock.patch.object(studio_pdf, "_strip", high):
            for field in ("page_header", "page_footer"):
                with self.subTest(field=field), late:
                    self.assertEqual(render({**doc(para()), field: "tall"}), bad(field))
            self.assert_pdf(render({**doc(para()), "page_header": "low", "page_footer": "low"}))

    def test_glyphs_of_a_text(self):
        if not self.needs_qt():
            return
        families = mock.patch.object(QtGui.QFontDatabase, "families", return_value=[])
        with families, mock.patch.object(QtGui, "QTextLayout", side_effect=AssertionError("asked without a font")):
            self.assertEqual(studio_pdf._glyphs("a"), [])
        run = mock.Mock(**{"glyphIndexes.return_value": [3, 0]})
        layout = mock.Mock(**{"createLine.return_value.isValid.side_effect": [True, False],
                              "glyphRuns.return_value": [run, run]})
        with mock.patch.object(QtGui.QFontDatabase, "families", return_value=["x"]), \
                mock.patch.object(QtGui, "QTextLayout", return_value=layout):
            self.assertEqual(studio_pdf._glyphs("ab"), [3, 0, 3, 0])
        layout.setCacheEnabled.assert_called_once_with(True)  # without it Qt gives no runs

    def test_noncharacter_does_not_fail_the_render(self):
        if not self.needs_qt():
            return
        for char in "\ufdd0", "\ufdd1":
            many = char * 100
            with self.subTest(char=ascii(char)):
                self.assert_pdf(render(doc(head(many), para(many), table([[many]]), listing(many), runs((many,)))))
                self.assertEqual(render({**doc(para()), "page_footer": many}), bad("page_footer"))
                self.assertEqual(render({**doc(para()), "page_header": many}), bad("page_header"))

    def test_crlf_is_one_break(self):
        if not self.needs_qt():
            return
        for make in (lambda *pieces: runs(*[(piece,) for piece in pieces]),
                     lambda *pieces: {"type": "list", "items": [{"runs": [{"text": piece} for piece in pieces]}]}):
            want = undated(render(doc(make("bir\n", "iki"))))
            for pieces in (("bir\r\n", "iki"), ("bir\r", "\niki")):
                with self.subTest(pieces=pieces):
                    self.assertEqual(undated(render(doc(make(*pieces)))), want)
            self.assertNotEqual(undated(render(doc(make("bir\n\n", "iki")))), want)

    def test_double_return_keeps_both_breaks(self):
        """CR CR LF is two breaks; the CR left of the first must not make one break of the second."""
        if not self.needs_qt():
            return
        for make in (lambda *pieces: runs(*[(piece,) for piece in pieces]),
                     lambda *pieces: {"type": "list", "items": [{"runs": [{"text": piece} for piece in pieces]}]},
                     lambda *pieces: para("".join(pieces)), lambda *pieces: table([["".join(pieces)]])):
            for pieces in (("A\r\r\nB",), ("A\r", "\r\nB"), ("A\r\r", "\nB")):
                with self.subTest(pieces=pieces):
                    title, blocks = studio_docx.validate(doc(make(*pieces)))
                    text = studio_pdf._document(title, blocks).toPlainText()
                    self.assertIn("A\n\nB", text)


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
