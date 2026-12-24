"""CIOFFICE1: acceptance of the Word and PowerPoint modules with the real python-docx and python-pptx.

A stand-in hides what the real objects do, so the documents here are made, saved and loaded by the real
libraries, in memory. Where a library is missing its test is a skip that says NOT PROVEN: the runner accepts
it on a local run only (LOCAL_ALLOWED_SKIPS in scripts/test_parallel.py), in CI it is red.
"""

import importlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from jarvis.docx_edit import Edited, apply_steps
from jarvis.docx_read import LEGEND, list_docx
from jarvis.docx_verify import MATCH, MISMATCH, compare_docs


def real(name):
    """The api module of the installed package, or None where the package is missing.

    Missing is no module at all or only an empty folder. Installed but broken is an error, never a skip.
    """
    spec = importlib.util.find_spec(name)
    if spec is None or spec.origin is None and not any(map(os.listdir, spec.submodule_search_locations)):
        return None
    return importlib.import_module(name + ".api")


docx = real("docx")
pptx = real("pptx")


def saved(document):
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


@unittest.skipIf(docx is None,
                 "NOT PROVEN: python-docx is not installed in this Python; the real-library checks did not run")
class WordTests(unittest.TestCase):
    STEPS = [
        {"op": "replace_text", "find": "90", "text": "95"},
        {"op": "add_paragraph", "after": "süt", "text": "ekmek", "format": "same"},
        {"op": "delete_paragraph", "paragraph": "Bu satır gidecek."},
        {"op": "set_cell", "table": 1, "row": 2, "column": 2, "text": "iyi"},
    ]

    def load(self, data):
        return docx.Document(io.BytesIO(data))

    def source(self):
        document = docx.Document()
        document.sections[0].header.paragraphs[0].text = "Üst bilgi"
        document.add_heading("Rapor", level=1)
        paragraph = document.add_paragraph("Puan: ")
        paragraph.add_run("90 tam").bold = True
        paragraph.add_run(" oldu.")
        document.add_paragraph("süt", style="List Bullet")
        document.add_paragraph("Bu satır gidecek.")
        table = document.add_table(rows=2, cols=2)
        for row, texts in zip(table.rows, (("Ad", "Not"), ("Ali", "orta"))):
            for cell, text in zip(row.cells, texts):
                cell.text = text
        return saved(document)

    def listed(self, data):
        listing = list_docx(self.load(data))
        self.assertEqual(listing.notes, (("headers and footers", 1),))  # nothing skipped, nothing else to say
        self.assertNotIn("skipped", listing.text)
        head, _, *lines = listing.text.split("\n")
        self.assertEqual(head, LEGEND)
        return lines

    def test_word_round_trip_with_the_real_library(self):
        source = self.source()
        self.assertEqual(self.listed(source), [
            "[1] heading 1: Rapor",
            "[2] paragraph: Puan: 90 tam oldu.",
            "[3] list item 1: süt",
            "[4] paragraph: Bu satır gidecek.",
            "[5] table, 2 rows",
            '  row 1: ["Ad", "Not"]',
            '  row 2: ["Ali", "orta"]',
        ])
        document = self.load(source)
        self.assertEqual(apply_steps(document, self.STEPS), Edited(4))
        result = saved(document)
        self.assertEqual(self.listed(result), [
            "[1] heading 1: Rapor",
            "[2] paragraph: Puan: 95 tam oldu.",
            "[3] list item 1: süt",
            "[4] list item 1: ekmek",
            "[5] table, 2 rows",
            '  row 1: ["Ad", "Not"]',
            '  row 2: ["Ali", "iyi"]',
        ])
        # the same once more in the library's own words
        document = self.load(result)
        self.assertEqual([(p.text, p.style.name) for p in document.paragraphs], [
            ("Rapor", "Heading 1"), ("Puan: 95 tam oldu.", "Normal"), ("süt", "List Bullet"), ("ekmek", "List Bullet")])
        self.assertEqual("".join(run.text for run in document.paragraphs[1].runs if run.bold), "95 tam")
        self.assertEqual([[cell.text for cell in row.cells] for row in document.tables[0].rows],
                         [["Ad", "Not"], ["Ali", "iyi"]])
        self.assertEqual(document.sections[0].header.paragraphs[0].text, "Üst bilgi")

        self.assertEqual(compare_docs(self.load(source), self.STEPS, self.load(result)), MATCH)
        self.assertEqual(compare_docs(self.load(source), self.STEPS, self.load(source)), MISMATCH)


@unittest.skipIf(pptx is None,
                 "NOT PROVEN: python-pptx is not installed in this Python; the real-library checks did not run")
class PowerPointTests(unittest.TestCase):
    """jarvis.pptx_edit, pptx_read and pptx_verify are not in the repo yet: only the library's own round trip.

    The producer, jarvis.studio_pptx, has its real round trip in tests/test_studio_pptx.py.
    """

    def test_powerpoint_round_trip_with_the_real_library(self):
        presentation = pptx.Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])  # Title and Content
        slide.shapes.title.text = "Gündem"
        frame = slide.placeholders[1].text_frame
        frame.text = "Puan: "
        run = frame.paragraphs[0].add_run()
        run.text = "90"
        run.font.bold = True
        second = frame.add_paragraph()
        second.text, second.level = "süt", 1
        inch = 914400
        table = slide.shapes.add_table(1, 2, inch, 4 * inch, 4 * inch, inch).table
        table.cell(0, 0).text, table.cell(0, 1).text = "Ad", "Not"

        loaded = pptx.Presentation(io.BytesIO(saved(presentation)))
        [slide] = loaded.slides
        self.assertEqual(slide.shapes.title.text, "Gündem")
        first, second = slide.placeholders[1].text_frame.paragraphs
        self.assertEqual([(run.text, run.font.bold) for run in first.runs], [("Puan: ", None), ("90", True)])
        self.assertEqual((second.text, second.level), ("süt", 1))
        [table] = [shape.table for shape in slide.shapes if shape.has_table]
        self.assertEqual([[cell.text for cell in row.cells] for row in table.rows], [["Ad", "Not"]])


class ProbeTests(unittest.TestCase):
    """real() with made-up packages in a temp folder: only a missing package may skip."""

    def probe(self, name, files):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(sys, "path", [folder, *sys.path]), \
                mock.patch.dict(sys.modules):
            if files is not None:
                (Path(folder) / name).mkdir()
            for file, text in (files or {}).items():
                (Path(folder) / name / file).write_text(text, encoding="utf-8")
            importlib.invalidate_caches()
            return real(name)

    def test_missing_package_or_empty_folder_is_none(self):
        self.assertIsNone(self.probe("cioffice1_missing", None))
        self.assertIsNone(self.probe("cioffice1_empty", {}))

    def test_installed_package_gives_its_api(self):
        self.assertEqual(self.probe("cioffice1_good", {"__init__.py": "", "api.py": "WORD = 1"}).WORD, 1)

    def test_package_in_a_zip_gives_its_api(self):
        """Its folder is a path inside the archive: only the origin says that the package is there."""
        name = "cioffice1_zipped"
        with tempfile.TemporaryDirectory() as folder:
            archive = str(Path(folder) / "packages.zip")
            with zipfile.ZipFile(archive, "w") as out:
                out.writestr(name + "/__init__.py", "")
                out.writestr(name + "/api.py", "WORD = 1")
            with mock.patch.object(sys, "path", [archive, *sys.path]), mock.patch.dict(sys.modules), \
                    mock.patch.dict(sys.path_importer_cache):
                api = real(name)
            self.assertEqual(api.WORD, 1)
            self.assertTrue(api.__file__.startswith(archive), api.__file__)

    def test_neg_broken_package_is_an_error_not_a_skip(self):
        for name, files in (("cioffice1_gone", {"__init__.py": "import cioffice1_not_there", "api.py": ""}),
                            ("cioffice1_half", {"__init__.py": ""}),
                            ("cioffice1_rest", {"old.txt": ""})):
            with self.subTest(name), self.assertRaises(ModuleNotFoundError):
                self.probe(name, files)


if __name__ == "__main__":
    unittest.main()
