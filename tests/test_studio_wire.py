"""STUDIOWIRE1: write_output .docx / .xlsx through the studio producers.

Temp roots only; no network, no model. The output root is a not-yet-existing folder inside a
temp dir: every refusal comes before os.makedirs, so "nothing on disk" means the root itself
was never created (no placeholder, no .part).
"""

import io
import json
import os
import tempfile
import unittest
import zipfile
from unittest import mock

from jarvis import brain_out as bo
from jarvis import studio_deps
from tests import adversarial

DOC = {"title": "Rapor", "blocks": [
    {"type": "paragraph", "text": "Merhaba dünya"},
    {"type": "table", "rows": [["a", "b"], ["1", "2"]], "header": True},
]}
BOOK = {"sheets": [{"name": "Veri", "rows": [["ad", "sayı"], ["x", 1]], "header": True}]}


def _fake(data=b"PK-fake"):
    return mock.Mock(return_value=data)


class _Root(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, "out")

    def folder(self, **kw):
        return bo.OutputFolder(self.root, token=lambda: "t", **kw)

    def files(self):
        return sorted(os.listdir(self.root)) if os.path.isdir(self.root) else None

    def read(self, name):
        with open(os.path.join(self.root, name), "rb") as f:
            return f.read()

    def assert_untouched(self):
        self.assertFalse(os.path.exists(self.root))


class RealProducerTests(_Root):
    """Acceptance 1. In-body branch instead of skipUnless: the runner allows only listed skips."""

    def _bytes(self, kind, name, value):
        got = self.folder().write(name, kind, json.dumps(value))
        if studio_deps.require(kind[1:]) is not None:
            self.assertEqual(got, bo.Refusal("studio_unavailable"))
            self.assert_untouched()
            return None
        self.assertEqual(got, name)
        data = self.read(name)
        parts = zipfile.ZipFile(io.BytesIO(data)).namelist()
        self.assertFalse([p for p in parts if "vbaproject" in p.lower() or "externallink" in p.lower()])
        return data

    def test_docx_round_trip(self):
        data = self._bytes(".docx", "rapor.docx", DOC)
        if data is None:
            return
        import docx

        d = docx.Document(io.BytesIO(data))
        texts = [p.text for p in d.paragraphs]
        self.assertIn("Rapor", texts)
        self.assertIn("Merhaba dünya", texts)
        self.assertEqual([[c.text for c in r.cells] for r in d.tables[0].rows], [["a", "b"], ["1", "2"]])

    def test_xlsx_round_trip(self):
        data = self._bytes(".xlsx", "tablo.xlsx", BOOK)
        if data is None:
            return
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(data))
        self.assertEqual(wb.sheetnames, ["Veri"])
        self.assertEqual([list(r) for r in wb["Veri"].values], [["ad", "sayı"], ["x", 1]])


class RefusalTests(_Root):
    """Acceptance 2 and 3: typed refusal, root never created."""

    def check(self, kind, text, codes):
        got = self.folder().write("x" + kind, kind, text)
        self.assertIsInstance(got, bo.Refusal)
        self.assertIn(got.code, codes)
        self.assert_untouched()

    def test_malformed_json(self):
        for kind in (".docx", ".xlsx"):
            adversarial.each(self, ("", "{", "{'title': 'x'}", "NaN", "[Infinity]", "-Infinity",
                                    '{"title": "a", "title": "b"}', adversarial.deep_json()),
                             lambda t, k=kind: self.check(k, t, {"bad_json"}))

    def test_hostile_json(self):
        bad = {"bad_json", "bad_input:doc", "bad_input:title", "bad_input:sheets"}
        for kind in (".docx", ".xlsx"):
            adversarial.each(self, adversarial.HOSTILE_JSON, lambda t, k=kind: self.check(k, t, bad))

    def test_wrong_top_level_type(self):
        for text in ("[]", '"x"', "1", "null"):
            self.check(".docx", text, {"bad_input:doc"})
            self.check(".xlsx", text, {"bad_input:sheets"})

    def test_unknown_key(self):
        self.check(".docx", json.dumps(dict(DOC, extra=1)), {"bad_input:doc"})
        self.check(".xlsx", json.dumps(dict(BOOK, extra=1)), {"bad_input:sheets"})

    def test_over_limit_text_refused_before_the_parse(self):
        fake = _fake()
        with mock.patch.dict(bo._PRODUCERS, {".docx": fake}):
            got = self.folder(max_bytes=20).write("x.docx", ".docx", json.dumps(DOC))
        self.assertEqual(got, bo.Refusal("too_large"))
        fake.assert_not_called()
        self.assert_untouched()

    def test_over_limit_bytes_refused(self):
        with mock.patch.dict(bo._PRODUCERS, {".docx": _fake(b"x" * 101)}):
            got = self.folder(max_bytes=100).write("x.docx", ".docx", "{}")
        self.assertEqual(got, bo.Refusal("too_large"))
        self.assert_untouched()

    def test_producer_reason_passes_through_without_text(self):
        for out in (studio_deps.Refused("render_failed"), None, "boom C:\\secret"):
            with mock.patch.dict(bo._PRODUCERS, {".docx": _fake(out)}):
                got = self.folder().write("x.docx", ".docx", "{}")
            self.assertEqual(got, bo.Refusal("render_failed"))
        self.assert_untouched()

    def test_studio_missing(self):
        with mock.patch.object(studio_deps, "_present", return_value=False):
            self.check(".docx", json.dumps(DOC), {"studio_unavailable"})
            self.check(".xlsx", json.dumps(BOOK), {"studio_unavailable"})


class SharedPathTests(_Root):
    """Acceptance 4 and 5, with a fake producer so the result does not depend on the extra."""

    def test_never_overwrite(self):
        f = self.folder()
        with mock.patch.dict(bo._PRODUCERS, {".docx": _fake(b"one")}):
            self.assertEqual(f.write("a.docx", ".docx", "{}"), "a.docx")
        with mock.patch.dict(bo._PRODUCERS, {".docx": _fake(b"two")}):
            self.assertEqual(f.write("a.docx", ".docx", "{}"), "a (2).docx")
        self.assertEqual((self.read("a.docx"), self.read("a (2).docx")), (b"one", b"two"))
        self.assertEqual(self.files(), ["a (2).docx", "a.docx"])

    def test_write_cap_shared_with_text_kinds(self):
        f = self.folder()
        with mock.patch.dict(bo._PRODUCERS, {".docx": _fake(), ".xlsx": _fake()}):
            for name, kind in (("a.md", ".md"), ("b.csv", ".csv"), ("c.docx", ".docx"),
                               ("d.xlsx", ".xlsx"), ("e.svg", ".svg"), ("a2.md", ".md"), ("b2.csv", ".csv"),
                               ("c2.docx", ".docx"), ("d2.xlsx", ".xlsx"), ("e2.html", ".html")):
                self.assertEqual(f.write(name, kind, "{}"), name)
            self.assertEqual(f.write("f.docx", ".docx", "{}"), bo.Refusal("turn_cap"))
            self.assertEqual(f.write("g.md", ".md", "x"), bo.Refusal("turn_cap"))
        self.assertEqual(len(self.files()), 10)

    def test_total_cap_shared_with_text_kinds(self):
        f = self.folder(max_total=10)
        self.assertEqual(f.write("a.md", ".md", "12345"), "a.md")
        with mock.patch.dict(bo._PRODUCERS, {".docx": _fake(b"123456")}):
            self.assertEqual(f.write("b.docx", ".docx", "{}"), bo.Refusal("session_cap"))
        with mock.patch.dict(bo._PRODUCERS, {".xlsx": _fake(b"12345")}):
            self.assertEqual(f.write("c.xlsx", ".xlsx", "{}"), "c.xlsx")
        self.assertEqual(f.write("d.md", ".md", "1"), bo.Refusal("session_cap"))
        self.assertEqual(self.files(), ["a.md", "c.xlsx"])

    def test_text_kinds_written_as_sent(self):
        f = self.folder()
        text = '{"a": NaN}\r\nçğ\n'  # never parsed: a text kind is not JSON
        fakes = {".docx": _fake(), ".xlsx": _fake()}
        with mock.patch.dict(bo._PRODUCERS, fakes):
            for kind in (".csv", ".md", ".html", ".svg"):
                self.assertEqual(f.write("t" + kind, kind, text), "t" + kind)
                self.assertEqual(self.read("t" + kind), text.encode("utf-8"))
        for fake in fakes.values():
            fake.assert_not_called()


if __name__ == "__main__":
    unittest.main()
