"""OFFICESRC1: the child process of an attached PDF and the path rule of an attached document. Temp folders only."""

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import attached_pdf, attached_text, pdf_read
from tests import test_docx_read, test_pptx_read
from tests.test_brain_view import LIBRARIES, office
from tests.test_pdf_read import pdf, show

UNREADABLE = pdf_read.Refused("unreadable")


class ChildTests(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.dir = Path(box.name).resolve()
        self.path, data = self.dir / "a b.pdf", pdf(show(b"Hello"))
        self.path.write_bytes(data)
        self.sha = hashlib.sha256(data).hexdigest()

    def read(self, **patches):
        with mock.patch.multiple(attached_pdf, **(patches or {"SECONDS": attached_pdf.SECONDS})):
            return attached_pdf.read(str(self.path), self.sha)

    def test_memory_limit_slow_child_and_long_answer_are_unreadable(self):
        self.assertEqual(self.read().pages, ("Hello",))
        for patch in ({"MEMORY": 4 * 1024 * 1024}, {"SECONDS": 0.001}, {"_CAP": 20}):
            with self.subTest(patch=patch):
                self.assertEqual(self.read(**patch), UNREADABLE)

    def test_child_that_did_not_start_or_has_no_memory_limit(self):
        limited, child = mock.Mock(), mock.Mock(job=0)  # no job: Windows refuses the limit
        with mock.patch.object(attached_pdf.cmd_run, "spawn_owned", return_value="spawn_failed"):
            self.assertEqual(self.read(_limited=limited), UNREADABLE)
        limited.assert_not_called()
        with (mock.patch.object(attached_pdf.cmd_run, "spawn_owned", return_value=child),
              mock.patch.object(attached_pdf.run_spec, "_collect") as collect):
            self.assertEqual(self.read(), UNREADABLE)
        child.kill_tree.assert_called_once_with()
        collect.assert_not_called()

    def test_odd_answers_of_the_child(self):
        good = json.dumps([None, 1, ["x"], [], []])
        for code, cut, out, want in ((0, False, good, pdf_read.PdfText(1, ("x",), (), ())), (3, False, good, UNREADABLE),
                                     (None, False, good, UNREADABLE), (0, True, good, UNREADABLE), (0, False, "", UNREADABLE),
                                     (0, False, "[]", UNREADABLE), (0, False, '["no_text"]', pdf_read.Refused("no_text")),
                                     (0, False, '["Text of the file"]', UNREADABLE), (0, False, "[7]", UNREADABLE)):
            done = SimpleNamespace(exit_code=code, truncated=cut, stdout=out)
            with (self.subTest(out=out, code=code, cut=cut), mock.patch.object(attached_pdf, "_limited", return_value=True),
                  mock.patch.object(attached_pdf.cmd_run, "spawn_owned"),
                  mock.patch.object(attached_pdf.run_spec, "_collect", return_value=done)):
                self.assertEqual(self.read(), want)

    def test_child_checks_path_and_hash_again(self):
        self.assertEqual(attached_pdf.read(str(self.dir / "gone.pdf"), self.sha), pdf_read.Refused("unsafe_path"))
        self.assertEqual(attached_pdf.read(str(self.path), "0" * 64), pdf_read.Refused("sha_mismatch"))

    def test_only_a_plain_local_file_reached_without_a_link(self):
        self.assertTrue(attached_pdf.plain_file(text := str(self.path)))
        for odd in (str(self.dir), "a b.pdf", "\\\\?\\" + text, "\\\\.\\" + text, "\\\\localhost\\c$" + text[2:],
                    text + ":s", text + ".", text + " ", str(self.dir) + "\\..\\" + self.dir.name + "\\a b.pdf",
                    str(self.dir / "NUL"), text + "\0", "", None, 3, b"x"):
            with self.subTest(odd=repr(odd)[-40:]):
                self.assertFalse(attached_pdf.plain_file(odd))

    def notes(self, kind, document):
        """The notes for a file whose library shows this document."""
        module, name = ("docx", "Document") if kind == "docx" else ("pptx", "Presentation")
        library = SimpleNamespace(**{name: lambda stream: document})
        with mock.patch.dict("sys.modules", {module: library}):
            return attached_text.read(office(kind, "Hello"), kind, "", "").notes

    def test_left_out_parts_are_named(self):
        say = test_docx_read.run("a")
        inner = (f"<w:p>{say}{test_docx_read.PICTURE}{test_docx_read.PICTURE}"
                 '<w:r><w:commentReference w:id="0"/></w:r></w:p>')
        self.assertEqual(self.notes("docx", test_docx_read.document(inner)),
                         ("Bu Word dosyasında okumadıklarım: 1 yorum, 2 resim.",))
        slide, title = test_pptx_read.Slide, test_pptx_read.title("Hello")
        picture = test_pptx_read.picture('skipped: chart (7)')  # the file's own words are in no note
        frame = test_pptx_read.frame("urn:nobody-knows", name="Gizli")
        self.assertEqual(self.notes("pptx", test_pptx_read.deck(slide(title + picture + picture), slide(title + frame))),
                         ("Bu sunumda okumadıklarım: 2 resim, 1 nesne.",))

    def test_nothing_left_out_gives_no_note(self):
        whole = f"<w:p>{test_docx_read.run('a')}</w:p>"
        self.assertEqual(self.notes("docx", test_docx_read.document(whole)), ())
        self.assertEqual(self.notes("pptx", test_pptx_read.deck(test_pptx_read.Slide(test_pptx_read.title("1.2 skipped: x")))), ())

    def test_only_what_is_missing_from_the_text_counts(self):
        listed = SimpleNamespace(text="a", notes=(("tracked changes", 3), ("merged cell marks", 2), ("new kind", 1), ("odd", 2)))
        with mock.patch.object(attached_text.docx_read, "list_docx", return_value=listed):
            self.assertEqual(self.notes("docx", None), ("Bu Word dosyasında okumadıklarım: 3 diğer içerik.",))
        lines = ('1.1 title: 1.2 skipped: picture', '1.2 skipped: unclear hMerge value "x"',
                 '1.2 skipped: unclear hidden value "x"', '1.3 skipped: text in an unexpected place (2)',
                 '1.4 skipped: date, footer or slide number (3)', '1.5 notes skipped: picture "x"', '1.6 skipped: brand new')
        listed = SimpleNamespace(text="\n".join(lines))
        with mock.patch.object(attached_text.pptx_read, "list_slides", return_value=listed):
            self.assertEqual(self.notes("pptx", None), (
                "Bu sunumda okumadıklarım: 2 yeri belirsiz metin, 3 tarih/alt bilgi/sayfa numarası, 1 resim, 1 diğer içerik.",))

    def test_reason_of_a_refusing_reader_is_kept(self):
        for kind, reader, reason in (("docx", attached_text.docx_read, attached_text.docx_read.BAD_DOCUMENT),
                                     ("pptx", attached_text.pptx_read, attached_text.pptx_read.BAD_PRESENTATION)):
            name = "list_docx" if kind == "docx" else "list_slides"
            library = SimpleNamespace(**{"Document" if kind == "docx" else "Presentation": lambda stream: None})
            with self.subTest(kind=kind), mock.patch.dict("sys.modules", {kind: library}), \
                    mock.patch.object(reader, name, return_value=reader.Refused(reason)):
                self.assertEqual(attached_text.read(office(kind, "Hello"), kind, "", ""), attached_text.Refused(reason))

    def test_failing_screen_real_library_or_library_missing(self):
        with mock.patch.dict("sys.modules", LIBRARIES), mock.patch.object(attached_text.dora_screen, "screen", side_effect=OSError):
            self.assertEqual(attached_text.read(office("docx", "Hello"), "docx", "", ""), attached_text.Refused("unreadable"))
        for kind, other in (("docx", "pptx"), ("pptx", "docx")):
            with self.subTest(kind=kind), mock.patch.dict("sys.modules", {**LIBRARIES, other: None}):
                self.assertIn("Hello", attached_text.read(office(kind, "Hello"), kind, "", "").text)  # needs its own only
        if importlib.util.find_spec("docx") is None:
            self.assertEqual(attached_text.read(office("docx", "Hello"), "docx", "", ""), attached_text.Refused("library_missing"))
