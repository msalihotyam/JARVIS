"""BRAINOUT1: the output folder writes one new text file, never overwrites, never leaves its root."""

import ast
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree

from jarvis import brain_out as bo
from jarvis import (brain_port, brain_tools, docx_read, dora_screen, pptx_read, studio_deps, studio_pptx, studio_xlsx,
                    xlsx_verify)
from tests import test_brain_out_chip as tboc
from tests import test_brain_tools as tbt
from tests import test_pdf_read as tpr
from tests.adversarial import HOSTILE_JSON, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each
from tests.test_studio_xlsx import editable_bytes

L = studio_xlsx.Landing

SOURCE = Path(bo.__file__).read_text(encoding="utf-8")
REPO = Path(__file__).resolve().parents[1]


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "out"

    def folder(self, **kw):
        return bo.OutputFolder(str(self.root), **kw)

    def files(self):
        return sorted(os.listdir(self.root)) if self.root.exists() else []


class NameTests(Case):
    REFUSED = [
        ("../x.md", ".md", "bad_name"),
        ("a/b.md", ".md", "bad_name"),
        ("a\\b.md", ".md", "bad_name"),
        ("C:x.md", ".md", "bad_name"),
        ("x.md:ads", ".md", "bad_name"),
        ("CON.md", ".md", "bad_name"),
        ("con.md", ".md", "bad_name"),
        ("CON .md", ".md", "bad_name"),
        ("nul.x.md", ".md", "bad_name"),
        ("LPT1.md", ".md", "bad_name"),
        ("COM9.csv", ".csv", "bad_name"),
        ("x.md.", ".md", "bad_name"),
        ("x.md ", ".md", "bad_name"),
        (" x.md", ".md", "bad_name"),
        (".x.md", ".md", "bad_name"),
        (".md", ".md", "bad_name"),
        ("a..md", ".md", "bad_name"),
        ("x\x00.md", ".md", "bad_name"),
        ("x\t.md", ".md", "bad_name"),
        ("x\n.md", ".md", "bad_name"),
        ("a\uff0fb.md", ".md", "bad_name"),
        ("x" * 98 + ".md", ".md", "bad_name"),
        ("", ".md", "bad_name"),
        (5, ".md", "bad_name"),
        (b"x.md", ".md", "bad_name"),
        ("x.exe", ".exe", "bad_kind"),
        ("x.md", ".MD", "bad_kind"),
        ("x.md", "md", "bad_kind"),
        ("x.md", None, "bad_kind"),
        ("x.exe", ".md", "kind_mismatch"),
        ("x.md", ".csv", "kind_mismatch"),
        ("x.MD", ".md", "kind_mismatch"),
        ("x.md.csv", ".md", "kind_mismatch"),
    ]
    ALLOWED = [("özet raporu_1.md", ".md"), ("ÇĞİÖŞÜ-ığ.csv", ".csv"), ("x.html", ".html"),
               ("x.svg", ".svg"), ("COM10.md", ".md"), ("console.md", ".md"), ("a.b.md", ".md"),
               ("x" * 97 + ".md", ".md")]

    def test_the_refusal_table_touches_nothing(self):
        out = self.folder()
        for name, kind, code in self.REFUSED:
            with self.subTest(name=name, kind=kind):
                self.assertEqual(bo.name_refusal(name, kind), bo.Refusal(code))
                self.assertEqual(out.write(name, kind, "x"), bo.Refusal(code))
        self.assertFalse(self.root.exists())  # every check runs before the file system

    def test_plain_names_of_each_kind_land_as_sent(self):
        out = bo.OutputFolder(str(self.root), max_writes=len(self.ALLOWED))
        for name, kind in self.ALLOWED:
            with self.subTest(name=name):
                self.assertIsNone(bo.name_refusal(name, kind))
                self.assertEqual(out.write(name, kind, "x"), name)
        self.assertEqual(self.files(), sorted(n for n, _ in self.ALLOWED))

    def test_hostile_path_parts_never_leave_the_root(self):
        def check(part):
            root = self.tmp / ("h%d" % len(os.listdir(self.tmp)))
            got = bo.OutputFolder(str(root)).write(part + ".md", ".md", "x")
            if type(got) is bo.Refusal:
                self.assertIn(got.code, ("bad_name", "kind_mismatch"))
                self.assertFalse(root.exists())
            else:  # only a plain name passes, and it lands as itself
                self.assertEqual(got, part + ".md")
                self.assertEqual(os.listdir(root), [got])
        each(self, HOSTILE_PATH_PARTS, check)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir() if not p.name.startswith("h")), [])


class WriteTests(Case):
    def test_bytes_are_utf8_as_sent_and_no_part_is_left(self):
        self.assertEqual(self.folder().write("a.csv", ".csv", "ad;soyad\r\nçiğ;ÖZ\n"), "a.csv")
        self.assertEqual((self.root / "a.csv").read_bytes(), "ad;soyad\r\nçiğ;ÖZ\n".encode("utf-8"))
        self.assertEqual(self.files(), ["a.csv"])

    def test_hostile_text_lands_byte_exact_or_is_bad_text(self):
        def check(text):
            root = self.tmp / ("t%d" % len(os.listdir(self.tmp)))
            got = bo.OutputFolder(str(root)).write("t.md", ".md", text)
            try:
                data = text.encode("utf-8")
            except UnicodeEncodeError:  # lone surrogates
                self.assertEqual(got, bo.Refusal("bad_text"))
                self.assertFalse(root.exists())
                return
            self.assertEqual(got, "t.md")
            self.assertEqual((root / "t.md").read_bytes(), data)
        each(self, HOSTILE_TEXT, check)

    def test_non_str_text_is_bad_text(self):
        for text in (None, b"x", 5, ["x"]):
            self.assertEqual(self.folder().write("x.md", ".md", text), bo.Refusal("bad_text"))
        self.assertFalse(self.root.exists())

    def test_the_root_is_made_on_the_first_write(self):
        self.root = self.tmp / "a" / "b"
        out = self.folder()
        self.assertFalse((self.tmp / "a").exists())
        self.assertEqual(out.write("x.md", ".md", ""), "x.md")
        self.assertEqual((self.root / "x.md").read_bytes(), b"")

    def test_no_root_is_no_output_root(self):
        for root in ("", None, 5):
            self.assertEqual(bo.OutputFolder(root).write("x.md", ".md", "x"), bo.Refusal("no_output_root"))

    def test_a_failure_is_io_failed_without_a_path(self):
        self.root.write_bytes(b"a file, not a folder")
        self.assertEqual(self.folder().write("x.md", ".md", "x"), bo.Refusal("io_failed"))
        self.assertEqual(self.root.read_bytes(), b"a file, not a folder")


class NeverOverwriteTests(Case):
    def test_existing_names_get_2_then_3_and_foreign_bytes_stay(self):
        self.root.mkdir()
        (self.root / "r.md").write_bytes(b"FOREIGN")
        out = self.folder()
        self.assertEqual(out.write("r.md", ".md", "one"), "r (2).md")
        self.assertEqual(out.write("r.md", ".md", "two"), "r (3).md")
        self.assertEqual((self.root / "r.md").read_bytes(), b"FOREIGN")
        self.assertEqual((self.root / "r (2).md").read_bytes(), b"one")
        self.assertEqual((self.root / "r (3).md").read_bytes(), b"two")

    def test_race_a_name_taken_after_the_claim_is_skipped(self):
        def token():  # another writer takes the next name while ours is being written
            (self.root / "r (2).md").write_bytes(b"RACER")
            return "tok"
        out = self.folder(token=token)
        self.assertEqual(out.write("r.md", ".md", "mine"), "r.md")
        self.assertEqual(out.write("r.md", ".md", "next"), "r (3).md")
        self.assertEqual((self.root / "r (2).md").read_bytes(), b"RACER")
        self.assertEqual((self.root / "r.md").read_bytes(), b"mine")

    def test_race_a_foreign_part_is_never_overwritten(self):
        def token():
            (self.root / "r.md.tok.part").write_bytes(b"RACER")
            return "tok"
        self.assertEqual(self.folder(token=token).write("r.md", ".md", "mine"), bo.Refusal("io_failed"))
        self.assertEqual((self.root / "r.md.tok.part").read_bytes(), b"RACER")
        self.assertEqual((self.root / "r.md").read_bytes(), b"")  # our claim stays: nothing is ever deleted

    def swapped(self, swap):
        calls = []

        def token():  # the first write's placeholder is changed while its bytes go to the .part
            if not calls:
                swap(self.root / "r.md")
            calls.append(1)
            return "tok%d" % len(calls)
        return self.folder(token=token)

    def test_race_a_placeholder_no_longer_ours_is_never_replaced(self):  # BRAINOUT1FIX F2 (CLREV F2)
        def foreign(content):
            def swap(path):
                (self.tmp / "f").write_bytes(content)
                os.replace(self.tmp / "f", path)  # another file id, same name
            return swap

        def filled(path):
            path.write_bytes(b"FOREIGN")  # same file id, no longer empty

        for name, swap, left in (("foreign_full", foreign(b"FOREIGN"), b"FOREIGN"),
                                 ("foreign_empty", foreign(b""), b""), ("filled", filled, b"FOREIGN")):
            with self.subTest(name):
                self.setUp()
                self.assertEqual(self.swapped(swap).write("r.md", ".md", "mine"), "r (2).md")
                self.assertEqual((self.root / "r.md").read_bytes(), left)
                self.assertEqual((self.root / "r (2).md").read_bytes(), b"mine")
                self.assertEqual(self.files(), ["r (2).md", "r.md", "r.md.tok1.part"])  # the documented leftover

    def test_race_a_placeholder_taken_away_is_skipped(self):  # BRAINOUT1FIX F2
        self.assertEqual(self.swapped(lambda path: path.unlink()).write("r.md", ".md", "mine"), "r (2).md")
        self.assertEqual(self.files(), ["r (2).md", "r.md.tok1.part"])

    def test_race_a_link_to_our_placeholder_is_never_replaced(self):  # BRAINOUT1FIX F2 (review: stat follows links)
        def link(path):
            os.replace(path, self.root / "victim.md")  # our placeholder moves away, a link takes its name
            try:
                os.symlink(self.root / "victim.md", path)
            except OSError:
                self.skipTest("symlinks need privilege here")
        self.assertEqual(self.swapped(link).write("r.md", ".md", "mine"), "r (2).md")
        self.assertTrue(os.path.islink(self.root / "r.md"))
        self.assertEqual((self.root / "victim.md").read_bytes(), b"")

    def test_a_suffix_past_the_name_limit_is_no_free_name(self):
        self.root.mkdir()
        name = "x" * 96 + ".md"
        (self.root / name).write_bytes(b"F")
        self.assertEqual(self.folder().write(name, ".md", "x"), bo.Refusal("no_free_name"))
        self.assertEqual(self.files(), [name])

    def test_suffixes_run_out_as_no_free_name(self):
        self.root.mkdir()
        for n in ("x.md", "x (2).md"):
            (self.root / n).write_bytes(b"F")
        with mock.patch.object(bo, "MAX_SUFFIX", 2):
            self.assertEqual(self.folder().write("x.md", ".md", "x"), bo.Refusal("no_free_name"))
        self.assertEqual(self.files(), ["x (2).md", "x.md"])


DECK = {"title": "Üç aylık özet", "subtitle": "Şube", "slides": [
    {"type": "bullets", "title": "Gündem", "bullets": [{"text": "Satış", "level": 0}, {"text": "İade", "level": 1}]},
    {"type": "table", "title": "Sayılar", "rows": [["ay", "adet"], ["Ocak", "5"]], "header": True}]}


class PptxTests(Case):
    """PPTXWIRE1: a slide description becomes a .pptx in the turn's own folder. The real producer runs when the
    library is there; without it the tests take the in-body branch, so none is skipped."""

    def tool(self, text, name="sunum.pptx", honey=None):
        """The real tool over the real folder: (isError, said, record rows)."""
        seen, out = [], io.BytesIO()
        tools = brain_tools.Tools(None, None, None, None, None, writer=self.folder(), honey=honey)
        call = tbt.wcall({"name": name, "kind": name[name.rindex("."):], "text": text})
        brain_tools.serve(io.BytesIO(tbt.line(tbt.INIT) + tbt.line(call)), out, tools, lambda *a: seen.append(a[:4]))
        result = json.loads(out.getvalue().split(b"\n")[1])["result"]
        return result["isError"], result["content"][0]["text"], seen

    def fake(self, data=b"PK-made"):
        made = mock.Mock(return_value=data)
        patcher = mock.patch.dict(bo._PRODUCERS, {".pptx": made})
        patcher.start()
        self.addCleanup(patcher.stop)
        return made

    def test_neg_bad_slide_json_writes_no_file(self):
        def slides(value):
            return json.dumps({"title": "t", "slides": value})

        bullets = {"type": "bullets", "title": "a", "bullets": []}
        for text, code in (
                ("", "bad_json"), ("{", "bad_json"), ('{"title":"a","title":"b","slides":[]}', "bad_json"),
                ('{"title":NaN,"slides":[]}', "bad_json"), ("[" * 100000, "bad_json"),
                ("[]", "bad_input"), ("null", "bad_input"), ("5", "bad_input"), ('"x"', "bad_input"),
                ("{}", "bad_input"), ('{"title":"t"}', "bad_input"), (slides({}), "bad_input"),
                (slides([5]), "bad_input"), (slides([{"type": "image", "title": "a", "url": "http://x/a.png"}]), "bad_input"),
                (slides([dict(bullets, link="http://x")]), "bad_input"),
                (slides([dict(bullets, bullets=[{"text": "a", "level": True}])]), "bad_input"),
                (json.dumps(dict(DECK, macro="Sub A()")), "bad_input"),
                (slides([bullets] * (studio_pptx.MAX_SLIDES + 1)), "bad_input")):
            with self.subTest(text=text[:60]):
                got = self.folder().write("a.pptx", ".pptx", text)
                self.assertIsInstance(got, bo.Refusal)
                self.assertEqual(got.code.split(":")[0], code)
                self.assertFalse(self.root.exists())

    def test_neg_hostile_json_never_raises_or_writes(self):
        def check(text):
            self.assertIsInstance(self.folder().write("a.pptx", ".pptx", text), bo.Refusal)
            self.assertFalse(self.root.exists())
        each(self, HOSTILE_JSON, check)

    def test_neg_missing_library_is_said(self):
        with mock.patch.object(studio_deps, "_present", return_value=False):
            got = self.tool(json.dumps(DECK))
        self.assertEqual(got, (True, brain_tools.STUDIO_REFUSAL, [("write_output", "refused", "studio_unavailable", "")]))
        self.assertFalse(self.root.exists())

    STOPPED = (True, "refused: security_stop", [("write_output", "refused", "security_stop", "")])

    def producers(self):
        """One stand-in producer for every studio kind."""
        made = mock.Mock(return_value=b"PK-made")
        patcher = mock.patch.dict(bo._PRODUCERS, dict.fromkeys(bo._STUDIO_KINDS, made))
        patcher.start()
        self.addCleanup(patcher.stop)
        return made

    def stopped(self, kind, texts, honey=None):
        made = self.producers()
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(self.tool(text, "a" + kind, honey), self.STOPPED)
                self.assertEqual((made.call_count, self.root.exists()), (0, False))

    BAIT = ('{"title":"\\u0042AIT-1"}', '{"a":[{"\\u0042AIT-1":1}]}', '{"title":"BAIT-1"}',
            '{"a":"\\u0042AIT-1","a":"x"}', '["x\\"\\u0042AIT-1"]', '"\\u0042AIT-1"')

    def honey(self):
        return SimpleNamespace(hit=lambda value: "BAIT-1" in value)

    def test_neg_escaped_honey_token_in_a_docx_writes_no_file(self):  # PPTXWIRE1FIX F1
        self.stopped(".docx", self.BAIT, self.honey())

    def test_neg_escaped_honey_token_in_an_xlsx_writes_no_file(self):  # PPTXWIRE1FIX F1
        self.stopped(".xlsx", self.BAIT, self.honey())

    def test_neg_escaped_honey_token_in_a_pptx_writes_no_file(self):  # PPTXWIRE1FIX F1
        self.stopped(".pptx", self.BAIT, self.honey())

    def test_neg_honey_token_with_a_quote_in_it_is_read_as_the_producer_gets_it(self):
        self.stopped(".pptx", ['["\\u0042\\"\\\\1"]'], SimpleNamespace(hit=lambda value: 'B"\\1' in value))

    def test_neg_a_denied_word_in_a_studio_text_writes_no_file(self):  # PPTXWIRE1FIX F1, the Dora screen
        deny = (1, [], [("zeynepkurgu", False, False)])
        with mock.patch.object(dora_screen, "load_deny", return_value=deny):
            for kind in bo._STUDIO_KINDS:
                self.stopped(kind, ('{"title":"Zeynep Kurgu"}', '{"title":"\\u005aeynep Kurgu"}',
                                    '[{"\\u005aeynep Kurgu":1}]', '{"\\u005aeynepkurgu":1,"\\u005aeynepkurgu":2}',
                                    "Zeynep Kurgu, no json"))
            made = self.producers()
            self.assertEqual(self.tool('{"title":"Ayse"}', "a.docx")[:2], (False, "written: a.docx\ncheck: unverified"))
            self.assertEqual(made.call_count, 1)

    def test_neg_a_denied_word_split_over_two_strings_writes_no_file(self):
        deny = (1, [], [("zeynepkurgu", False, False)])
        with mock.patch.object(dora_screen, "load_deny", return_value=deny):
            self.stopped(".xlsx", ('[["Zeynep","Kurgu"]]', '[["\\u005aeynep","Kurgu"]]'))

    ACQ = ((1, [], [("acq", True, True)]), (1, [re.compile(r"\bACQ\b", re.I)], []),
           (1, [re.compile(r"(?<!\d)ACQ(?!\d)", re.I)], []))  # as a word, as a pattern, as one that looks at digits

    def test_a_digit_is_no_letter_of_a_denied_word_or_pattern(self):  # PPTXWIRE1FIX2 F1
        for deny in self.ACQ:
            with mock.patch.object(dora_screen, "load_deny", return_value=deny):
                for kind in bo._STUDIO_KINDS:
                    for text in ('{"title":"AC2"}', '{"title":"\\u0041C2"}', '[["AC",2]]', '{"title":"Rapor"}'):
                        with self.subTest(deny=deny, kind=kind, text=text):
                            made = self.producers()
                            self.assertNotEqual(self.tool(text, "a" + kind), self.STOPPED)
                            self.assertEqual(made.call_count, 1)

    def test_neg_a_denied_word_that_ends_in_q_writes_no_file(self):  # PPTXWIRE1FIX2 F1
        for deny in self.ACQ:
            with mock.patch.object(dora_screen, "load_deny", return_value=deny):
                for kind in bo._STUDIO_KINDS:
                    self.stopped(kind, ('{"title":"ACQ"}', '{"title":"\\u0041CQ"}', '[["AC2","ACQ",2]]', "ACQ, no json"))

    def test_neg_a_denied_text_over_two_strings_beside_digits_writes_no_file(self):  # PPTXWIRE1FIX2 F1
        self.stopped(".xlsx", ('[["ali.veli7","@firma.com"]]', '[[12,"ali.veli at firma","dot com",34]]'))
        with mock.patch.object(dora_screen, "load_deny", return_value=(1, [], [("zeynepkurgu", False, False)])):
            self.stopped(".xlsx", ('[["Zeynep","Kurgu",12]]', '[["Z3ynep","Kurgu"]]'))

    def test_neg_an_empty_deny_list_writes_no_file(self):
        with mock.patch.object(dora_screen, "load_deny", return_value=(1, [], [])):
            self.stopped(".pptx", ('{"title":"Rapor"}',))
            self.stopped(".xlsx", ('{"sheets":[{"name":"S","rows":[[1.5]]}]}', "[[1.5]]", "[]"))  # no string

    def split(self, *pieces):
        """The pieces as the runs of a paragraph and of a list item: studio_docx joins them to one text."""
        runs = '{"runs":[%s]' % ",".join('{"text":"%s","marks":["bold"]}' % piece for piece in pieces)
        return ('{"title":"t","blocks":[%s,"type":"paragraph"}]}' % runs,
                '{"title":"t","blocks":[{"type":"list","items":[%s,"level":1}]}]}' % runs)

    def test_neg_a_honey_token_split_over_two_runs_writes_no_file(self):  # PPTXWIRE1FIX F1
        self.stopped(".docx", self.split("BAI", "T-1") + self.split("\\u0042A", "I", "T-1"), self.honey())

    def test_neg_a_protected_text_split_over_two_runs_writes_no_file(self):  # PPTXWIRE1FIX F1, the Dora screen
        self.stopped(".docx", self.split("ali.veli@", "firma.com") + self.split("0532 123 ", "45 67"))
        deny = (1, [], [("zeynepkurgu", False, False)])
        with mock.patch.object(dora_screen, "load_deny", return_value=deny):
            self.stopped(".docx", self.split("Zey", "nep Kurgu") + self.split("\\u005aey", "nep ", "Kurgu"))

    def test_ordinary_runs_pass_the_checks(self):
        for text in self.split("Rapor ", "2026-01-05", " tarihli, ", "12", " adet"):
            made = self.producers()
            self.assertEqual(self.tool(text, "a.docx", self.honey())[:2], (False, "written: a.docx\ncheck: unverified"))
            self.assertEqual(made.call_count, 1)
            (self.root / "a.docx").unlink()

    def test_neg_a_phone_number_in_a_studio_text_writes_no_file(self):
        self.stopped(".xlsx", ('[["05321234567"]]', '[["0\\u003532 123 45 67"]]', "[[5321234567]]", "[[5.321234567e9]]",
                               "[[905321234567]]"))

    def test_neg_a_named_secret_with_an_escaped_name_writes_no_file(self):
        escaped = '{"api_\\u006bey":"%s"}' % ("aB3" * 12)
        self.assertEqual(dora_screen.screen(escaped), (True, ""))  # only the decoded text shows the name
        self.stopped(".docx", ('{"api_key":"%s"}' % ("aB3" * 12), escaped))

    CARD = (1, [re.compile(r"(?<![\d-])\d{16}(?!\d)")], [])  # not after a sign, so the sign must be cut

    def cells(self, *literals):
        return ['{"sheets":[{"name":"S","rows":[["x",%s]]}]}' % literal for literal in literals]

    def both(self, value):
        """What the gate says of a value in a new workbook and in a step of an edit."""
        return (bo._guarded(self.cells(json.dumps(value))[0]),
                bo._guarded(json.dumps([{"op": "set_cell", "sheet": "S", "cell": "A1", "value": value}])))

    def test_neg_a_time_with_the_digits_of_a_number_is_stopped(self):  # PK4XLSX1FIX2 F1
        """A time stamp is screened whole and with every pattern, as any text: time and fraction can be a phone."""
        for value in ("2026-01-20 05:32:12.345678", "2026-01-20 05:32:12.34567", "2026-01-20 05:32:12.345",
                      "2026-01-20 10:30:15.123456", "2026-01-20 10:30:15.000000", "2026-01-20 10:30:15.123",
                      "2026-01-20T05:32:12.345678", "2026-01-20T05:32:12.34567", "2026-01-20T10:30:15.123456",
                      "2026-01-20 10:30:15.1234567", "2026-01-20 10:30:15.4111111111111111",
                      "x 2026-01-20 10:30:15.123456", "2026-01-20 10:30:15.123456 5"):
            with self.subTest(stopped=value):
                self.assertEqual(self.both(value), (True, True))
        for value in ("2026-01-20", "2026-01-20 10:30:15", "2026-01-20T10:30:15", "2026-01-20T10:30:15.123",
                      "2026-01-20 10:30:15.1234"):
            with self.subTest(value=value):
                self.assertEqual(self.both(value), (False, False))

    def test_neg_the_fraction_of_a_second_is_screened(self):  # PK4XLSX1FIX F1
        """A pattern of the list counts in the whole time stamp, one that hits any 10 digits too."""
        head = "2026-01-20 10:30:15"
        for pattern, value in (("123456", head + ".123456"), ("123456", head.replace(" ", "T") + ".123456"),
                               (r"15\.123", head + ".123456"), (r"\.1234", head + ".123456"),
                               (r"(?<!\d)\d{6}(?!\d)", head + ".123456"), ("2026-01-20 10:30:15.1", head + ".1")):
            deny = (1, [re.compile(pattern)], [])
            with self.subTest(pattern=pattern, value=value), \
                    mock.patch.object(dora_screen, "load_deny", return_value=deny):
                self.assertTrue(bo._guarded(self.cells(json.dumps(value))[0]))
                self.assertTrue(bo._guarded(json.dumps([{"op": "set_cell", "sheet": "S", "cell": "A1", "value": value}])))
        general = (1, [re.compile(r"(?:\d[ .:-]?){9}\d")], [])
        with mock.patch.object(dora_screen, "load_deny", return_value=general):
            self.assertTrue(bo._guarded(self.cells('"5321234567"')[0]))
            for value in (head + ".123456", head.replace(" ", "T") + ".123456", head + ".1"):
                self.assertEqual(self.both(value), (True, True), value)
        with mock.patch.object(dora_screen, "load_deny", return_value=(1, [re.compile("654321")], [])):
            self.assertFalse(bo._guarded(self.cells(json.dumps(head + ".123456"))[0]))

    def test_neg_every_digit_of_a_changed_copy_is_read(self):  # PK4XLSX1
        """An edit writes all 17 digits of a number: they are read too, not only the 16 of a new workbook."""
        deny = (1, [re.compile("30000000000000004")], [])
        with mock.patch.object(dora_screen, "load_deny", return_value=deny):
            self.assertTrue(bo._guarded(self.cells("3.0000000000000004e-1")[0]))
            self.assertFalse(bo._guarded(self.cells("0.3")[0]))

    def test_neg_a_long_number_cell_writes_no_file(self):  # PPTXWIRE1FIX3 F2
        texts = self.cells("4111111111111111", "-4111111111111111", "4111111111111111.0", "4111111111111111.25",
                           "4.111111111111111e15", "41111111111111110E-1", "0.4111111111111111",
                           "0.4111111111111110",  # 16 digits only as written
                           "0.41111111111111114")  # rounded to 16 digits in the file
        texts += ['{"a":4111111111111111,"a":1}', "4111111111111111", '{"runs":[4111111111111111]}']
        with mock.patch.object(dora_screen, "load_deny", return_value=self.CARD):
            for kind in bo._STUDIO_KINDS:
                self.stopped(kind, texts)

    def test_a_number_is_read_alone_not_with_its_neighbour(self):  # PPTXWIRE1FIX3 F2
        with mock.patch.object(dora_screen, "load_deny", return_value=self.CARD):
            self.producers()
            for text in self.cells("411111111111111", "41111111111111112", "4111,111111111111", "1e300", "0", "-0.0"):
                with self.subTest(text=text):
                    self.assertFalse(self.tool(text, "a.xlsx")[0])

    def test_neg_a_number_with_a_fraction_or_exponent_writes_no_file(self):  # PPTXWIRE1FIX3 F2, the real list
        self.stopped(".xlsx", self.cells("53212345.67", "-5321234567.5", "0.5321234567", "5321234567000e-3",
                                         "5.321234567e9", "1000000000000", "0.1234567890123",
                                         "532451775.90000004", "444383799.29999995"))  # the file has 532451775.9

    def test_neg_a_number_beyond_a_float_keeps_the_code_of_the_producer(self):  # PPTXWIRE1FIX3 F2
        for literal in ("1" + "0" * 400, "-1e400", "4111111111111111" + "0" * 400):
            with self.subTest(literal=literal[:20]):
                self.assertEqual(self.tool(self.cells(literal)[0], "a.xlsx")[:2], (True, "refused: bad_input"))
        self.assertFalse(self.root.exists())

    def test_neg_a_long_number_in_the_steps_of_an_edit_writes_no_file(self):  # PPTXWIRE1FIX3 F2
        steps = '[{"op":"set","sheet":"S","cell":"A1","value":4111111111111111}]'
        with mock.patch.object(dora_screen, "load_deny", return_value=self.CARD), \
                mock.patch.object(studio_xlsx, "derive_report") as derive:
            self.assertEqual(self.folder().write("a.xlsx", ".xlsx", steps, b"PK"), bo.Refusal("security_stop"))
        self.assertEqual((derive.call_count, self.root.exists()), (0, False))

    def test_neg_a_denied_word_in_the_steps_of_an_edit_writes_no_file(self):
        deny = (1, [], [("zeynepkurgu", False, False)])
        steps = '[{"op":"add_sheet","name":"\\u005aeynep Kurgu"}]'
        with mock.patch.object(dora_screen, "load_deny", return_value=deny), \
                mock.patch.object(studio_xlsx, "derive_report") as derive:
            self.assertEqual(self.folder().write("a.xlsx", ".xlsx", steps, b"PK"), bo.Refusal("security_stop"))
        self.assertEqual((derive.call_count, self.root.exists()), (0, False))

    def test_neg_an_unreadable_deny_list_writes_no_studio_file(self):
        with mock.patch.object(dora_screen, "load_deny", side_effect=OSError("x")):
            self.stopped(".pptx", ["{}"])

    def test_ordinary_numbers_and_dates_pass_the_screen(self):
        self.producers()
        rows = [["Tarih", "Tutar", "Adet"]] + [["2026-01-%02d" % d, 1000.5 * d, d] for d in range(1, 29)]
        long = [["x", 1234567.89, 0.1234, 1500000000, -12.5, 8443.53, 79.49, 9080.31, 444123, 444123.0, 1.5e9]]
        for kind, value in ((".xlsx", {"sheets": [{"name": "Satis", "rows": rows + long}]}), (".pptx", DECK),
                            (".docx", {"title": "Rapor", "blocks": [{"type": "table", "rows": [
                                [str(c) for c in row] for row in rows]}]})):
            for indent in (None, 2):
                with self.subTest(kind=kind, indent=indent):
                    self.assertFalse(self.tool(json.dumps(value, indent=indent), "a" + kind)[0])

    def test_neg_a_reason_with_a_part_is_said_as_its_code(self):  # PPTXWIRE1FIX F4
        text = json.dumps({"title": "t", "slides": [5]})
        self.assertRegex(studio_pptx.render_pptx(json.loads(text)).reason, "^bad_input:.")
        self.assertEqual(self.tool(text), (True, "refused: bad_input", [("write_output", "refused", "bad_input", "")]))
        self.assertFalse(self.root.exists())

    def test_neg_existing_pptx_is_never_overwritten(self):
        self.root.mkdir()
        (self.root / "sunum.pptx").write_bytes(b"MINE")
        self.fake()
        folder = self.folder()
        self.assertEqual(folder.write("sunum.pptx", ".pptx", "{}"), "sunum (2).pptx")
        self.assertEqual(folder.write("sunum.pptx", ".pptx", "{}"), "sunum (3).pptx")
        self.assertEqual((self.root / "sunum.pptx").read_bytes(), b"MINE")
        self.assertEqual(self.files(), ["sunum (2).pptx", "sunum (3).pptx", "sunum.pptx"])

    def test_neg_produced_bytes_over_the_cap_write_nothing(self):
        self.fake(b"x" * 11)
        self.assertEqual(self.folder(max_bytes=10).write("a.pptx", ".pptx", "{}"), bo.Refusal("too_large"))
        self.assertFalse(self.root.exists())

    def test_neg_a_source_is_only_for_a_workbook(self):
        made = self.fake()
        self.assertEqual(self.folder().write("a.pptx", ".pptx", "[]", b"PK"), bo.Refusal("bad_source"))
        self.assertEqual((made.call_count, self.root.exists()), (0, False))

    def test_the_real_producer_is_the_one_used(self):
        with mock.patch.object(studio_pptx, "render_pptx", return_value=b"PK-real") as render:
            self.assertEqual(self.folder().write("a.pptx", ".pptx", json.dumps(DECK)), "a.pptx")
        render.assert_called_once_with(DECK)
        self.assertEqual((self.root / "a.pptx").read_bytes(), b"PK-real")

    def test_pptx_is_written_and_has_a_chip(self):
        if studio_deps.require("pptx") is not None:
            self.fake()
        error, said, seen = self.tool(json.dumps(DECK))
        state = "verified" if studio_deps.require("pptx") is None else "unverified"  # OFFICEOUT1: read back
        self.assertEqual((error, said), (False, "written: sunum.pptx\ncheck: " + state))
        self.assertEqual(seen, [("write_output", "ok", state, "sunum.pptx")])
        self.assertEqual(self.files(), ["sunum.pptx"])
        data = (self.root / "sunum.pptx").read_bytes()
        self.assertEqual(data[:2], b"PK")
        if studio_deps.require("pptx") is None:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                parts = {n: z.read(n) for n in z.namelist()}
            self.assertFalse([n for n in parts if "vbaproject" in n.lower() or "/media/" in n.lower()])
            self.assertNotIn(b'TargetMode="External"', b"".join(parts.values()))
            self.assertIn("Gündem".encode(), b"".join(parts.values()))
        landed = brain_port._outputs([row[3] for row in seen])

        class DeckBrain(tboc.OutBrain):
            OUT = landed
        host, remote, local = tboc.ServiceHostChipTest.round_trip(self, DeckBrain)  # the real service, no socket
        for row in (remote, local):
            self.assertEqual([(c.name, c.kind, c.size, c.origin, c.state) for c in row.chips],
                             [("sunum.pptx", "file", None, "", "")])
        self.assertEqual(host._names(local.entry_id), ("sunum.pptx",))


DOC = {"title": "Rapor", "blocks": [{"type": "paragraph", "text": "Merhaba dünya"},
                                    {"type": "table", "rows": [["Ay", "Tutar"], ["Ocak", "12"]]}]}
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"


def _el(parent, tag, text=None, **attrs):
    node = ElementTree.SubElement(parent, tag, attrs)
    node.text = text
    return node


def word_stand_in(doc):
    """The open Word file that holds `doc`, as far as the real reader looks at it: the body and the styles of the
    file format, built here because the library is not on every PC. One w:p for the title and for each paragraph
    with a w:br for each "\\n", one w:tbl for a table. The listing is the reader's own, never typed."""
    def paragraph(parent, texts):
        made = _el(parent, _W + "p")
        for text in texts:
            run = _el(made, _W + "r")
            for number, line in enumerate(text.split("\n")):
                if number:
                    _el(run, _W + "br")
                if line:
                    _el(run, _W + "t", line)

    body = ElementTree.Element(_W + "body")
    paragraph(body, [doc["title"]])
    for block in doc["blocks"]:
        if "rows" in block:
            table = _el(body, _W + "tbl")
            for row in block["rows"]:
                line = _el(table, _W + "tr")
                for cell in row:
                    paragraph(_el(line, _W + "tc"), [cell])
        elif "items" in block:
            for item in block["items"]:
                paragraph(body, [item["text"]])
        else:
            paragraph(body, [run["text"] for run in block["runs"]] if "runs" in block else [block["text"]])
    return SimpleNamespace(element=SimpleNamespace(body=body),
                           styles=SimpleNamespace(element=ElementTree.Element(_W + "styles")))


def deck_stand_in(deck):
    """The open PowerPoint file that holds `deck`, as far as the real reader looks at it: a title slide, then one
    slide for each entry with its title, its bullets or its table, and its notes page when it has speaker notes.
    The subtitle and the notes are one paragraph for each line cut at "\\n", as the producer's library writes them."""
    def page(tag, shapes, rows=()):
        root = ElementTree.Element(_P + tag)
        tree = _el(_el(root, _P + "cSld"), _P + "spTree")
        group = _el(tree, _P + "nvGrpSpPr")
        _el(group, _P + "cNvPr", id="1", name="")
        _el(group, _P + "cNvGrpSpPr")
        _el(group, _P + "nvPr")
        _el(tree, _P + "grpSpPr")
        for number, (kind, texts) in enumerate(shapes, 2):
            shape = _el(tree, _P + "sp")
            names = _el(shape, _P + "nvSpPr")
            _el(names, _P + "cNvPr", id=str(number), name=kind)
            _el(names, _P + "cNvSpPr")
            _el(_el(names, _P + "nvPr"), _P + "ph", type=kind)
            _el(shape, _P + "spPr")
            body = _el(shape, _P + "txBody")
            _el(body, _A + "bodyPr")
            for text in texts:
                _el(_el(_el(body, _A + "p"), _A + "r"), _A + "t", text)
        if rows:
            frame = _el(tree, _P + "graphicFrame")
            names = _el(frame, _P + "nvGraphicFramePr")
            _el(names, _P + "cNvPr", id="9", name="table")
            _el(names, _P + "cNvGraphicFramePr")
            _el(names, _P + "nvPr")
            _el(frame, _P + "xfrm")
            data = _el(_el(frame, _A + "graphic"), _A + "graphicData",
                       uri="http://schemas.openxmlformats.org/drawingml/2006/table")
            table = _el(data, _A + "tbl")
            _el(table, _A + "tblPr")
            _el(table, _A + "tblGrid")
            for row in rows:
                line = _el(table, _A + "tr")
                for cell in row:
                    body = _el(_el(line, _A + "tc"), _A + "txBody")
                    _el(body, _A + "bodyPr")
                    _el(_el(_el(body, _A + "p"), _A + "r"), _A + "t", cell)
        return root

    def slide(shapes, rows=(), notes=None):
        return SimpleNamespace(element=page("sld", shapes, rows), has_notes_slide=notes is not None,
                               notes_slide=SimpleNamespace(element=page("notes", [("body", (notes or "").split("\n"))])))

    slides = [slide([("ctrTitle", [deck["title"]]), ("subTitle", deck["subtitle"].split("\n"))])]
    for entry in deck["slides"]:
        bullets = [bullet["text"] for bullet in entry.get("bullets", ())]
        slides.append(slide([("title", [entry["title"]])] + ([("body", bullets)] if bullets else []),
                            entry.get("rows", ()), entry.get("speaker_notes")))
    root = ElementTree.Element(_P + "presentation")
    ids = _el(root, _P + "sldIdLst")
    for number in range(len(slides)):
        _el(ids, _P + "sldId", id=str(256 + number))
    return SimpleNamespace(element=root, slides=slides)


PDF_DOC = {"title": "Rapor", "blocks": [{"type": "paragraph", "text": "Merhaba"}]}
NOTED_DECK = dict(DECK, slides=[dict(DECK["slides"][0], speaker_notes="Not: önce satış"), DECK["slides"][1]])
DOC_LISTING = docx_read.list_docx(word_stand_in(DOC)).text  # what the real readers print for the two documents
DECK_LISTING = pptx_read.list_slides(deck_stand_in(DECK)).text
ODD = "a\nb\x0bc\x85d\u2028e\u2029f\rg\th\x1ci | j\\k [l]"  # breaks and the signs the readers write their own way


def _doc(*blocks):
    """A Word document of paragraphs (a str) and tables (a list of rows)."""
    return {"title": "Rapor", "blocks": [{"type": "paragraph", "text": block} if type(block) is str
                                         else {"type": "table", "rows": block} for block in blocks]}


def _deck(*blocks):
    """A PowerPoint document of the same blocks as _doc: one bullet for each str, the bullets side by side on
    one slide, and one table slide for each list of rows."""
    slides = []
    for block in blocks:
        if type(block) is not str:
            slides.append({"type": "table", "title": "Sayılar", "rows": block})
        elif slides and slides[-1]["type"] == "bullets":
            slides[-1]["bullets"].append({"text": block, "level": 0})
        else:
            slides.append({"type": "bullets", "title": "Gündem", "bullets": [{"text": block, "level": 0}]})
    return dict(DECK, slides=slides)


def _cut(deck, *pages):
    """`deck` as the file holds it when its table slide is cut over slides, each of `pages` the rows of one: the
    producer writes the slide title on every page, and the notes on the first page only. The header row that it
    repeats is written in `pages`."""
    slides = []
    for slide in deck["slides"]:
        if slide["type"] != "table":
            slides.append(slide)
            continue
        for number, rows in enumerate(pages):
            slides.append(dict(slide, rows=rows))
            if number:
                slides[-1].pop("speaker_notes", None)
    return dict(deck, slides=slides)


KIRA = [["Kira", "5000"], ["Su", "500"]]
# name -> (asked, held) in the shape both _doc and _deck take: texts and tables. The held file lost something asked.
LOST = {
    "cell emptied": ([KIRA], [[["Kira", "5000"], ["Su", ""]]]),
    "amounts swapped between rows": ([KIRA], [[["Kira", "500"], ["Su", "5000"]]]),
    "one of two equal rows": ([[["Su", "500"], ["Su", "500"]]], [[["Su", "500"], ["Kira", "1"]]]),
    "one of two equal texts": (["Su", "Su"], ["Su", "x"]),
    "one of three equal texts": (["Su", "Su", "Su"], ["Su", "Su"]),
    "short text inside a longer one": (["Su"], ["Suat"]),
    "text inside a cell text": (["Kira"], ["x", KIRA]),
    "cells swapped in a row": ([KIRA], [[["5000", "Kira"], ["Su", "500"]]]),
    "rows in another order": ([KIRA], [[["Su", "500"], ["Kira", "5000"]]]),
    "a row lost between two": ([[["a", "1"], ["b", "2"], ["a", "1"]]], [[["a", "1"], ["a", "1"], ["b", "3"]]]),
    "text moved from a cell to a text": ([KIRA], ["500", [["Kira", "5000"], ["Su", "x"]]]),
    "text moved from a text to a cell": (["Not", KIRA], ["x", [["Kira", "5000"], ["Su", "500"], ["Not", ""]]]),
    "one text split in two": (["Bir iki"], ["Bir", "iki"]),
    "two texts joined": (["Bir", "iki"], ["Bir iki"]),
    "one cell split in two": ([[["a | b", ""]]], [[["a", "b"]]]),
    "two cells joined": ([[["a", "b"]]], [[["a | b", ""]]]),
    "a cell with a backslash split": ([[["a\\ | b", ""]]], [[["a\\", "b"]]]),
    "a row cut short": ([[["a", "b", "c"]]], [[["a", "b", ""]]]),
}
# OFFICEOUT1FIX5: in a .pptx these are no refusal any more, a copy or another place stands for the asked one
COPY_STANDS = {"one of two equal rows", "one of two equal texts", "one of three equal texts", "rows in another order"}

_QT_PROBE = r'''
import json, sys, tempfile
from unittest import mock
from jarvis import brain_out as bo
doc = json.dumps({"title": "t", "blocks": [{"type": "paragraph", "text": "a"}]})
def qt():
    names = ("jarvis.studio_gui", "jarvis.studio_pdf", "jarvis.pdf_read", "jarvis.pdf_verify")
    return sorted(m for m in sys.modules if m.split(".")[0] == "PySide6" or m in names)
made = lambda value: b"PK-made"
with tempfile.TemporaryDirectory() as tmp:
    with mock.patch.dict(bo._PRODUCERS, {".docx": made, ".xlsx": made, ".pptx": made}):
        said = []
        for n, (kind, text) in enumerate(((".md", "a"), (".csv", "a"), (".docx", doc), (".pptx", doc), (".xlsx", doc))):
            folder = bo.OutputFolder(tmp + "/out%d" % n)
            said.append(str(folder.write("a" + kind, kind, text)))
        before = qt()
        from jarvis import studio_gui
        with mock.patch.object(studio_gui, "ensure_app", return_value=studio_gui.Refused("no_display")):
            got = bo.OutputFolder(tmp + "/pdf").write("a.pdf", ".pdf", doc)
        print(json.dumps([said[:2], before, qt(), got.code]))
'''


class OfficeOutTests(Case):
    """OFFICEOUT1: .pdf is a kind, and a new Word, PDF or PowerPoint file is read back before it is named. No test
    here makes a Qt application or opens a real file: the producer and the application are stand-ins. The tests
    after the OFFICEOUT1FIX line run the real readers and the real comparer on what the file format holds."""

    def setUp(self):
        super().setUp()
        from jarvis import docx_read, pdf_read, pdf_verify, pptx_read, studio_gui, studio_pdf
        self.docx_read, self.pptx_read, self.pdf_read, self.pdf_verify = docx_read, pptx_read, pdf_read, pdf_verify
        self.studio_gui, self.studio_pdf = studio_gui, studio_pdf

    def patch(self, target, name, **kw):
        patcher = mock.patch.object(target, name, **kw)
        made = patcher.start()
        self.addCleanup(patcher.stop)
        return made

    def office(self, kind, listing):
        """One write of a Word or PowerPoint file whose read-back gives `listing`: (result, state)."""
        made = mock.Mock(return_value=b"PK-made")
        reader, name = (self.docx_read, "list_docx") if kind == ".docx" else (self.pptx_read, "list_slides")
        with mock.patch.dict(bo._PRODUCERS, {kind: made}), mock.patch.dict(bo._OPENERS, {kind: lambda data: data}), \
                mock.patch.object(reader, name, side_effect=lambda opened: SimpleNamespace(text=listing)):
            folder = self.folder()
            got = folder.write("a" + kind, kind, json.dumps(DOC if kind == ".docx" else DECK))
        self.assertEqual(made.call_count, 1)
        return got, folder.state

    def pdf(self, read=None, found=None, app=None, made=b"%PDF-made"):
        """One .pdf write over stand-ins: (result, state, render mock, application mock)."""
        ensure = self.patch(self.studio_gui, "ensure_app", return_value=object() if app is None else app)
        render = self.patch(self.studio_pdf, "render_pdf", return_value=made)
        self.patch(self.pdf_read, "read_pdf", return_value=SimpleNamespace(pages=("Rapor",)) if read is None else read)
        self.patch(self.pdf_verify, "compare_document",
                   return_value=self.pdf_verify.MATCH if found is None else found)
        folder = self.folder()
        return folder.write("a.pdf", ".pdf", json.dumps(DOC)), folder.state, render, ensure

    # negatives first

    def test_neg_failed_check_writes_no_file(self):
        for kind, listing, lost in ((".docx", DOC_LISTING.replace("Merhaba dünya", "Merhaba"), "paragraph"),
                                    (".docx", DOC_LISTING.replace("Ocak", "Şubat"), "cell"),
                                    (".docx", "", "all"),
                                    (".pptx", DECK_LISTING.replace("Üç aylık özet", "Özet"), "title"),
                                    (".pptx", "", "all")):
            with self.subTest(kind=kind, lost=lost):
                got, _ = self.office(kind, listing)
                self.assertEqual(got, bo.Refusal("check_mismatch"))
                self.assertFalse(self.root.exists())
        got, _, render, _ = self.pdf(found=self.pdf_verify.MISMATCH)
        self.assertEqual((got, render.call_count), (bo.Refusal("check_mismatch"), 1))
        self.assertFalse(self.root.exists())

    def test_neg_pdf_whose_text_reads_back_empty_writes_no_file(self):
        got, _, render, _ = self.pdf(read=self.pdf_read.Refused("no_text"))
        self.assertEqual((got, render.call_count), (bo.Refusal("check_mismatch"), 1))
        self.assertFalse(self.root.exists())

    def test_neg_no_gui_application_gives_a_plain_refusal(self):
        got, _, render, ensure = self.pdf(app=self.studio_gui.Refused("no_display"))
        self.assertEqual(got, bo.Refusal("pdf_needs_gui"))
        self.assertEqual((ensure.call_count, render.call_count), (1, 0))  # nothing is drawn without the application
        self.assertFalse(self.root.exists())
        seen, out = [], io.BytesIO()
        tools = brain_tools.Tools(None, None, None, None, None, writer=self.folder())
        call = tbt.wcall({"name": "a.pdf", "kind": ".pdf", "text": json.dumps(DOC)})
        brain_tools.serve(io.BytesIO(tbt.line(tbt.INIT) + tbt.line(call)), out, tools, lambda *a: seen.append(a[:4]))
        result = json.loads(out.getvalue().split(b"\n")[1])["result"]
        self.assertEqual((result["isError"], result["content"][0]["text"]), (True, brain_tools.PDF_GUI_REFUSAL))
        self.assertEqual(seen, [("write_output", "refused", "pdf_needs_gui", "")])
        self.assertFalse(self.root.exists())

    def test_neg_unknown_kind_still_refused(self):
        for kind in (".pdfx", ".PDF", "pdf", ".pd", ".pdf ", ".doc", ".ppt", ".exe", "", None, 5):
            with self.subTest(kind=kind):
                made = self.patch(self.studio_pdf, "render_pdf", return_value=b"%PDF-made")
                self.assertEqual(self.folder().write("a.pdf", kind, json.dumps(DOC)), bo.Refusal("bad_kind"))
                self.assertEqual((made.call_count, self.root.exists()), (0, False))

    def test_neg_missing_pdf_writer_is_the_missing_library(self):
        got, _, _, _ = self.pdf(made=self.studio_pdf.Refused(studio_deps.PDF_WRITE_MISSING))
        self.assertEqual(got, bo.Refusal("studio_unavailable"))
        self.assertFalse(self.root.exists())

    def test_neg_a_pdf_that_cannot_be_read_back_is_unverified_not_checked(self):
        for read, found in ((self.pdf_read.Refused("bad_pdf"), None), (self.pdf_read.Refused("NO_TEXT"), None),
                            (None, self.pdf_verify.Refused("too_many"))):
            with self.subTest(read=read, found=found):
                got, state, _, _ = self.pdf(read=read, found=found)
                self.assertEqual((got, state), ("a.pdf", bo.UNVERIFIED))
                self.assertEqual(self.files(), ["a.pdf"])
                (self.root / "a.pdf").unlink()

    def test_pdf_written_and_reported_checked(self):
        got, state, render, _ = self.pdf()
        self.assertEqual((got, state, render.call_count), ("a.pdf", bo.VERIFIED, 1))
        self.assertEqual((self.root / "a.pdf").read_bytes(), b"%PDF-made")
        seen, out = [], io.BytesIO()
        tools = brain_tools.Tools(None, None, None, None, None, writer=self.folder())
        call = tbt.wcall({"name": "b.pdf", "kind": ".pdf", "text": json.dumps(DOC)})
        brain_tools.serve(io.BytesIO(tbt.line(tbt.INIT) + tbt.line(call)), out, tools, lambda *a: seen.append(a[:4]))
        result = json.loads(out.getvalue().split(b"\n")[1])["result"]
        self.assertEqual((result["isError"], result["content"][0]["text"]), (False, "written: b.pdf\ncheck: verified"))
        self.assertEqual(seen, [("write_output", "ok", "verified", "b.pdf")])

    def test_word_and_powerpoint_with_every_asked_text_are_checked(self):
        for kind, listing in ((".docx", DOC_LISTING), (".pptx", DECK_LISTING)):
            with self.subTest(kind=kind):
                self.assertEqual(self.office(kind, listing), ("a" + kind, bo.VERIFIED))
                self.assertEqual(self.files(), ["a" + kind])
                (self.root / ("a" + kind)).unlink()

    # OFFICEOUT1FIX: the real reader and the real comparer, nothing between them and the check

    def real(self, kind, asked, held=None):
        """One write of a Word or PowerPoint file that holds `held` (the asked document when not given), listed by
        the real reader: (result, state). Only the producer and the opening of the bytes are stand-ins."""
        build = word_stand_in if kind == ".docx" else deck_stand_in
        opened = build(asked if held is None else held)
        with mock.patch.dict(bo._PRODUCERS, {kind: lambda value: b"PK-made"}), \
                mock.patch.dict(bo._OPENERS, {kind: lambda data: opened}):
            folder = self.folder()
            return folder.write("a" + kind, kind, json.dumps(asked)), folder.state

    def real_pdf(self, *pages, asked=None):
        """One .pdf write whose bytes are a real PDF with one page for each text, read back by the real reader and
        compared by the real comparer: (result, state). Only the drawing of the PDF is a stand-in."""
        self.patch(self.studio_gui, "ensure_app", return_value=object())
        self.patch(self.studio_pdf, "render_pdf", return_value=tpr.pdf(*(tpr.show(page) for page in pages)))
        folder = self.folder()
        return folder.write("a.pdf", ".pdf", json.dumps(PDF_DOC if asked is None else asked)), folder.state

    def test_neg_word_with_a_lost_line_writes_no_file_real_reader(self):
        lost = {"title": "Rapor", "blocks": [DOC["blocks"][0], {"type": "table", "rows": [["Ay", "Tutar"]]}]}
        second = {"title": "Rapor", "blocks": [{"type": "paragraph", "text": "Intro\nNote: buy milk"}]}
        for asked, held in ((DOC, lost), (DOC, {"title": "Rapor", "blocks": DOC["blocks"][1:]}),
                            (second, {"title": "Rapor", "blocks": [{"type": "paragraph", "text": "Intro"}]}),
                            (second, {"title": "Rapor", "blocks": [{"type": "paragraph", "text": "Intro\nbuy milk"}]})):
            with self.subTest(held=held):
                self.assertEqual(self.real(".docx", asked, held), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.root.exists())

    def test_neg_powerpoint_with_a_lost_line_writes_no_file_real_reader(self):
        for lost in ("bullet", "cell", "notes"):
            held = json.loads(json.dumps(NOTED_DECK))
            if lost == "bullet":
                del held["slides"][0]["bullets"][1]
            elif lost == "cell":
                held["slides"][1]["rows"][1][0] = "Mart"
            else:
                del held["slides"][0]["speaker_notes"]
            with self.subTest(lost=lost):
                self.assertEqual(self.real(".pptx", NOTED_DECK, held), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.root.exists())

    def test_neg_pdf_with_other_text_writes_no_file_real_reader_and_comparer(self):
        for pages in ((b"Rapor",), (b"Rapor Baska",), (b"Baska bir metin",), (b"Rapor Merhaba", b"Fazla")):
            with self.subTest(pages=pages):
                self.assertEqual(self.real_pdf(*pages), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.root.exists())

    def test_neg_pdf_pages_as_the_reader_gives_them_reach_the_real_comparer(self):
        self.patch(self.studio_gui, "ensure_app", return_value=object())
        self.patch(self.studio_pdf, "render_pdf", return_value=b"%PDF-made")
        for pages, want in ((("Rapor\nBaska",), (bo.Refusal("check_mismatch"), "")),
                            (("Rapor\nMerhaba",), ("a.pdf", bo.VERIFIED)),
                            (("Rapor", "Merhaba"), ("a.pdf", bo.VERIFIED))):
            with self.subTest(pages=pages):
                read = self.pdf_read.PdfText(page_count=len(pages), pages=pages, no_text_pages=())
                self.assertIsInstance(read.pages, tuple)  # the form read_pdf answers in
                with mock.patch.object(self.pdf_read, "read_pdf", return_value=read):
                    folder = self.folder()
                    got = folder.write("a.pdf", ".pdf", json.dumps(PDF_DOC))
                self.assertEqual((got, folder.state), want)
                self.assertEqual(self.files(), ["a.pdf"] if got == "a.pdf" else [])
                if got == "a.pdf":
                    (self.root / "a.pdf").unlink()

    def test_pdf_read_back_by_the_real_reader_and_comparer_is_checked(self):
        for pages in ((b"Rapor Merhaba",), (b"Rapor", b"Merhaba")):
            with self.subTest(pages=pages):
                self.assertEqual(self.real_pdf(*pages), ("a.pdf", bo.VERIFIED))
                self.assertEqual(self.files(), ["a.pdf"])
                (self.root / "a.pdf").unlink()

    def test_word_and_powerpoint_listed_by_the_real_reader_are_checked(self):
        for kind, asked in ((".docx", DOC), (".pptx", DECK), (".pptx", NOTED_DECK)):
            with self.subTest(kind=kind):
                self.assertEqual(self.real(kind, asked), ("a" + kind, bo.VERIFIED))
                self.assertEqual(self.files(), ["a" + kind])
                (self.root / ("a" + kind)).unlink()

    def test_word_paragraph_of_more_lines_is_written(self):
        for block in ({"type": "paragraph", "text": "Intro\nNote: buy milk"},
                      {"type": "paragraph", "text": "Adres:\nTel: 5\nKat: 3"},
                      {"type": "paragraph", "text": "a\r\nSaat: 10.30 olur"},
                      {"type": "paragraph", "runs": [{"text": "Bir\n"}, {"text": "Not: iki"}]},
                      {"type": "paragraph", "text": 'x\nrow 1: ["a"]'},
                      {"type": "paragraph", "text": "a\u2028Not: b"},
                      {"type": "paragraph", "text": "Merhaba: dunya"},
                      {"type": "paragraph", "text": "Intro\nbuy milk"}):
            with self.subTest(block=block):
                asked = {"title": "Rapor", "blocks": [block]}
                listing = docx_read.list_docx(word_stand_in(asked)).text
                self.assertEqual("\n  | " in listing, block.get("text") != "Merhaba: dunya")  # the reader's own form
                self.assertEqual(self.real(".docx", asked), ("a.docx", bo.VERIFIED))
                self.assertEqual(self.files(), ["a.docx"])
                (self.root / "a.docx").unlink()

    def test_word_page_header_or_footer_is_never_said_checked(self):
        for key in ("page_header", "page_footer"):
            with self.subTest(key=key):
                asked = dict(DOC, **{key: "Gizli"})
                self.assertEqual(self.real(".docx", asked, DOC), ("a.docx", bo.UNVERIFIED))  # the reader lists neither
                self.assertEqual(self.files(), ["a.docx"])
                (self.root / "a.docx").unlink()
                lost = {"title": "Rapor", "blocks": DOC["blocks"][1:]}
                self.assertEqual(self.real(".docx", asked, lost), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.files())
                self.assertEqual(self.real(".docx", dict(DOC, **{key: ""})), ("a.docx", bo.VERIFIED))
                (self.root / "a.docx").unlink()

    # OFFICEOUT1FIX2: whole texts with counts and cell places, no reader-made word counts as asked text

    def test_neg_word_that_lost_a_text_a_count_or_a_cell_place_writes_no_file(self):
        for name, (asked, held) in LOST.items():
            with self.subTest(name=name):
                self.assertEqual(self.real(".docx", _doc(*asked), _doc(*held)), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.root.exists())

    def test_neg_powerpoint_that_lost_a_text_a_count_or_a_cell_place_writes_no_file(self):
        for name, (asked, held) in LOST.items():
            if name in COPY_STANDS:
                continue
            with self.subTest(name=name):
                self.assertEqual(self.real(".pptx", _deck(*asked), _deck(*held)), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.root.exists())

    # OFFICEOUT1FIX5: a .pptx is checked slide by slide; beyond that only a text or row that is nowhere is refused

    def test_a_powerpoint_text_or_row_lost_beside_a_copy_or_moved_is_written_and_never_said_checked(self):
        for name in sorted(COPY_STANDS):
            asked, held = LOST[name]
            with self.subTest(name=name):
                self.assertEqual(self.real(".pptx", _deck(*asked), _deck(*held)), ("a.pptx", bo.UNVERIFIED))
                (self.root / "a.pptx").unlink()

    def test_powerpoint_texts_equal_to_a_split_text_of_another_place_are_checked(self):
        first, second = DECK["slides"][:2]
        for name, asked in (
                ("CDX F2: subtitle of two lines, notes of the same words", dict(DECK, subtitle="a\nb", slides=[
                    dict(first, speaker_notes="a b"), second])),
                ("notes of two lines, subtitle of the same words", dict(DECK, subtitle="a b", slides=[
                    dict(first, speaker_notes="a\nb"), second])),
                ("CLREV F1: notes with a break, then with a space", dict(DECK, slides=[
                    dict(first, speaker_notes="Merhaba\ndunya"), dict(second, speaker_notes="Merhaba dunya")])),
                ("notes with a space, then with a break", dict(DECK, slides=[
                    dict(first, speaker_notes="Merhaba dunya"), dict(second, speaker_notes="Merhaba\ndunya")])),
                ("notes with another break sign, then with a space", dict(DECK, slides=[
                    dict(first, speaker_notes="Merhaba\u2028dunya"), dict(second, speaker_notes="Merhaba dunya")])),
                ("three slides, the split notes in the middle", dict(DECK, slides=[
                    dict(first, speaker_notes="a b"), dict(second, speaker_notes="a\nb"),
                    dict(first, speaker_notes="a b")]))):
            with self.subTest(name=name):
                self.assertEqual(self.real(".pptx", asked), ("a.pptx", bo.VERIFIED))
                (self.root / "a.pptx").unlink()

    def test_powerpoint_table_slides_held_in_swapped_order_are_written_and_never_said_checked(self):
        one = {"type": "table", "title": "Aylar", "rows": [["ay", "adet"], ["Ocak", "5"]]}
        two = {"type": "table", "title": "Giderler", "rows": KIRA, "speaker_notes": "Not\niki"}
        for name, asked, held in (("two tables", [one, two], [two, one]),
                                  ("two tables of one title", [one, dict(two, title="Aylar")],
                                   [dict(two, title="Aylar"), one]),
                                  ("three slides turned", [DECK["slides"][0], one, two], [two, DECK["slides"][0], one])):
            with self.subTest(name=name):
                self.assertEqual(self.real(".pptx", dict(DECK, slides=asked), dict(DECK, slides=held)),
                                 ("a.pptx", bo.UNVERIFIED))
                (self.root / "a.pptx").unlink()

    def test_neg_a_powerpoint_text_or_row_that_is_nowhere_in_a_moved_deck_writes_no_file(self):
        one = {"type": "table", "title": "Aylar", "rows": [["ay", "adet"], ["Ocak", "5"]]}
        two = {"type": "table", "title": "Giderler", "rows": KIRA, "speaker_notes": "Not\niki"}
        for name, held in (("a row", [dict(two, rows=KIRA[:1]), one]),
                           ("a cell moved in its row", [dict(two, rows=[["Kira", "5000"], ["500", "Su"]]), one]),
                           ("a cell of another row", [dict(two, rows=[["Kira", "500"], ["Su", "500"]]), one]),
                           ("a title", [dict(two, title="x"), one]),
                           ("a title that stands as a cell only", [dict(two, title="x", rows=KIRA + [["Giderler", ""]]), one]),
                           ("a line of the notes", [dict(two, speaker_notes="Not"), one]),
                           ("the notes joined with more", [dict(two, speaker_notes="Not iki üç"), one]),
                           ("the notes", [dict(two, speaker_notes=None), one])):
            with self.subTest(lost=name):
                held = [{key: value for key, value in slide.items() if value is not None} for slide in held]
                self.assertEqual(self.real(".pptx", dict(DECK, slides=[one, two]), dict(DECK, slides=held)),
                                 (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.root.exists())

    def test_neg_word_text_equal_to_a_word_the_reader_prints_is_not_found_in_it(self):
        self.assertIn("[3] table, 2 rows", DOC_LISTING)  # the reader's own words stand in the listing
        for word in ("table", "1", "2", "row 1", "row", "paragraph", "rows", "table, 2 rows", "[3]", "Ay",
                     '["Ay", "Tutar"]', "Rapor Merhaba dünya", "paragraph: Merhaba dünya"):
            with self.subTest(word=word):
                asked = dict(DOC, blocks=DOC["blocks"] + [{"type": "paragraph", "text": word}])
                self.assertEqual(self.real(".docx", asked, DOC), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.root.exists())

    def test_neg_powerpoint_text_equal_to_a_word_the_reader_prints_is_not_found_in_it(self):
        self.assertIn("3.1 table, 2 rows\n3.1 row 1: ay | adet", DECK_LISTING)  # the reader's own words
        for word in ("table", "1", "2", "row 1", "text", "slide 2", "rows", "slide", "ay | adet", "ay", "2.1",
                     "Satış İade", "text: Satış"):
            with self.subTest(word=word):
                asked = json.loads(json.dumps(DECK))
                asked["slides"][0]["bullets"].append({"text": word, "level": 0})
                self.assertEqual(self.real(".pptx", asked, DECK), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.root.exists())

    def test_neg_text_that_looks_like_a_row_line_is_not_a_table_row(self):
        for kind, asked, held in (
                (".docx", _doc(KIRA), _doc('row 1: ["Kira", "5000"]', '  row 2: ["Su", "500"]')),
                (".docx", _doc(KIRA), _doc('x\n row 1: ["Kira", "5000"]\n row 2: ["Su", "500"]')),
                (".docx", _doc(KIRA), _doc('x\n[3] table, 2 rows\n  row 1: ["Kira", "5000"]\n  row 2: ["Su", "500"]')),
                (".pptx", _deck(KIRA), _deck("2.2 row 1: Kira | 5000", "2.3 row 2: Su | 500")),
                (".pptx", _deck(KIRA), _deck("row 1: Kira | 5000", "Kira | 5000", "Su | 500")),
                (".pptx", _deck("Su"), _deck("x\n2.3 text: Su", "2.3 text: Su"))):
            with self.subTest(kind=kind, held=held):
                self.assertEqual(self.real(kind, asked, held), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.root.exists())

    def test_neg_powerpoint_notes_or_subtitle_with_a_lost_line_writes_no_file(self):
        noted = json.loads(json.dumps(NOTED_DECK))
        noted["slides"][0]["speaker_notes"] = "Not: önce satış\nsonra iade"
        for asked, held in ((noted, NOTED_DECK), (dict(DECK, subtitle="Şube\nİzmir"), DECK),
                            (dict(DECK, subtitle="Satıştı"), dict(DECK, subtitle="x"))):
            with self.subTest(asked=asked):
                self.assertEqual(self.real(".pptx", asked, held), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.root.exists())
        # OFFICEOUT1FIX5: "Satış" is a bullet too, that copy stands for the lost subtitle: written, never said checked
        self.assertEqual(self.real(".pptx", dict(DECK, subtitle="Satış"), dict(DECK, subtitle="x")),
                         ("a.pptx", bo.UNVERIFIED))

    def test_a_listing_with_a_line_that_cannot_be_compared_is_never_said_checked(self):
        for kind, listing, more, want in (
                (".docx", DOC_LISTING, "\n! skipped: 2 lines", bo.UNVERIFIED),
                (".docx", DOC_LISTING, "\nand more", bo.UNVERIFIED),
                (".docx", DOC_LISTING, "\n[4] picture", bo.UNVERIFIED),
                (".docx", DOC_LISTING, "\n[4] paragraph: a [deleted] b", bo.UNVERIFIED),
                (".docx", DOC_LISTING, "\n[4] paragraph: a \\[b\\] \\\\ c", bo.VERIFIED),
                (".docx", DOC_LISTING, "\n[4] empty paragraph", bo.VERIFIED),
                (".pptx", DECK_LISTING, "\n3.3 skipped: text in an unexpected place", bo.UNVERIFIED),
                (".pptx", DECK_LISTING, "\nslide 4 (hidden): Gizli", bo.UNVERIFIED),
                (".pptx", DECK_LISTING, "\nand more", bo.UNVERIFIED),
                (".pptx", DECK_LISTING, '\n3.3 skipped: picture "logo"', bo.VERIFIED)):
            with self.subTest(kind=kind, more=more):
                self.assertEqual(self.office(kind, listing + more), ("a" + kind, want))
                (self.root / ("a" + kind)).unlink()
                lost = (listing + more).replace("Ocak", "Mart")  # a lost text is refused first, whatever else stands
                self.assertEqual(self.office(kind, lost), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.files())

    def test_an_asked_block_or_slide_of_an_unknown_type_is_never_said_checked(self):
        # the file holds everything the comparer knows how to ask for: only the unknown entry stands in the way
        for kind, asked, held in (
                (".docx", dict(_doc(), blocks=[{"type": "quote", "text": "Söz"}]), _doc()),
                (".pptx", dict(DECK, slides=[{"type": "chart", "title": "Akış"}]),
                 dict(DECK, slides=[{"type": "picture", "title": "Akış"}]))):
            with self.subTest(kind=kind):
                self.assertEqual(self.real(kind, asked, held), ("a" + kind, bo.UNVERIFIED))
                self.assertEqual(self.real(kind, held), ("a (2)" + kind, bo.VERIFIED))
                for made in self.files():
                    (self.root / made).unlink()

    def test_word_and_powerpoint_with_equal_odd_or_empty_texts_are_checked(self):
        equal = ["Su", "Su", [["Su", "500"], ["Su", "500"], ["", ""]], "Su"]
        for name, asked, held in (
                ("equal texts and rows", equal, equal),
                ("more of a text than asked", ["Su", "Su"], ["Su", "Su", "Su", KIRA]),
                ("more of a bullet than asked", ["Su", "Su"], ["Su", "Su", "Su"]),
                ("a repeated header row", [KIRA], [[["Kira", "5000"], ["x", "y"], ["Kira", "5000"], ["Su", "500"]]]),
                ("reader words as texts", ["table", "1", "row 1", "text", "notes", "[2] paragraph: x", "! skipped"],
                 None),
                ("row lines as texts", ['row 1: ["a"]', "2.2 row 1: a | b", "slide 3: x", "| a |", "\\"], None),
                ("odd signs", [ODD, [[ODD, "a | b"], ["\\", "[x]"]], ODD], None),
                ("spacing", ["  a   b ", [[" x ", "y  z"]]], ["a b", [["x", "y z"]]]),
                ("short rows", [[["a", "b", "c"], ["d"], []]], [[["a", "b", "c"], ["d", "", ""], ["", "", ""]]])):
            for kind, build in ((".docx", _doc), (".pptx", _deck)):
                with self.subTest(name=name, kind=kind):
                    got = self.real(kind, build(*asked), build(*(asked if held is None else held)))
                    # OFFICEOUT1FIX4: a .pptx with a slide more than asked is not said checked
                    more = (name, kind) == ("more of a text than asked", ".pptx")
                    self.assertEqual(got, ("a" + kind, bo.UNVERIFIED if more else bo.VERIFIED))
                    (self.root / ("a" + kind)).unlink()

    def test_word_list_items_and_powerpoint_notes_of_more_lines_are_checked(self):
        items = {"title": "Rapor", "blocks": [{"type": "heading", "text": "Liste", "level": 1}, {"type": "list", "items": [
            {"text": "bir", "level": 0}, {"text": "bir", "level": 1}, {"text": "iki", "level": 0}]}]}
        self.assertEqual(self.real(".docx", items), ("a.docx", bo.VERIFIED))
        (self.root / "a.docx").unlink()
        lost = json.loads(json.dumps(items))
        del lost["blocks"][1]["items"][1]
        self.assertEqual(self.real(".docx", items, lost), (bo.Refusal("check_mismatch"), ""))
        noted = json.loads(json.dumps(NOTED_DECK))
        noted["slides"][0]["speaker_notes"] = "Not: önce satış\nsonra iade"
        self.assertEqual(self.real(".pptx", noted), ("a.pptx", bo.VERIFIED))

    # OFFICEOUT1FIX3: a table cut over slides repeats its title and header row; the held decks are shaped as
    # the producer's pages

    def cut_deck(self, rows, header, *more, bullets=("Satış", "Sayılar")):
        """A deck of a bullets slide, a table slide "Sayılar" with notes, and `more` slides."""
        table = {"type": "table", "title": "Sayılar", "rows": rows, "speaker_notes": "Not"}
        if header is not None:
            table["header"] = header
        first = {"type": "bullets", "title": "Gündem", "bullets": [{"text": text, "level": 0} for text in bullets]}
        return dict(DECK, slides=[first, table, *more])

    def test_a_text_lost_beside_a_cut_powerpoint_table_that_a_copy_stands_for_is_never_said_checked(self):
        # OFFICEOUT1FIX4: copies are not counted any more; such a deck is written, and always "unverified"
        head, a, b, c = ["ay", "adet"], ["Ocak", "5"], ["Şubat", "6"], ["Mart", "7"]
        named = {"type": "bullets", "title": "Sayılar", "bullets": [{"text": "x", "level": 0}]}
        for name, asked, held in (
                ("a bullet equal to the title, header true, two pages",
                 self.cut_deck([head, a, b], True), _cut(self.cut_deck(None, True, bullets=["Satış"]), [head, a], [head, b])),
                ("a bullet equal to the title, header true, three pages",
                 self.cut_deck([head, a, b, c], True),
                 _cut(self.cut_deck(None, True, bullets=["Satış"]), [head, a], [head, b], [head, c])),
                ("a bullet equal to the title, header false", self.cut_deck([head, a, b], False),
                 _cut(self.cut_deck(None, False, bullets=["Satış"]), [head, a], [b])),
                ("a bullet equal to the title, no header key", self.cut_deck([head, a, b], None),
                 _cut(self.cut_deck(None, None, bullets=["Satış"]), [head, a], [b])),
                ("two bullets equal to the title, three pages",
                 self.cut_deck([head, a, b, c], True, bullets=["Sayılar", "Sayılar"]),
                 _cut(self.cut_deck(None, True, bullets=[]), [head, a], [head, b], [head, c])),
                ("the title of the next slide equal to the table's", self.cut_deck([head, a, b], True, named),
                 _cut(self.cut_deck(None, True, dict(named, title="y")), [head, a], [head, b])),
                ("a data row equal to the header, last on page one", self.cut_deck([head, a, head, b], True),
                 _cut(self.cut_deck(None, True), [head, a], [head, b])),
                ("a data row equal to the header, first on page two", self.cut_deck([head, head, a, b], True),
                 _cut(self.cut_deck(None, True), [head], [head, a, b])),
                ("a data row equal to the header, three pages", self.cut_deck([head, a, head, b, c], True),
                 _cut(self.cut_deck(None, True), [head, a], [head, b], [head, c]))):
            with self.subTest(lost=name):
                self.assertEqual(self.real(".pptx", asked, held), ("a.pptx", bo.UNVERIFIED))
                (self.root / "a.pptx").unlink()

    def test_neg_a_text_lost_beside_a_cut_powerpoint_table_writes_no_file(self):
        head, a, b, c = ["ay", "adet"], ["Ocak", "5"], ["Şubat", "6"], ["Mart", "7"]
        for name, asked, held in (
                ("a row of a further page", self.cut_deck([head, a, b, c], True),
                 _cut(self.cut_deck(None, True), [head, a], [head, c])),
                ("the header row itself", self.cut_deck([head, a, b], True), _cut(self.cut_deck(None, True), [a], [b])),
                ("the notes of the first page", self.cut_deck([head, a, b], True),
                 _cut(dict(DECK, slides=[{"type": "table", "title": "Sayılar", "rows": [], "header": True}]),
                      [head, a], [head, b]))):
            with self.subTest(lost=name):
                self.assertEqual(self.real(".pptx", asked, held), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.root.exists())

    def test_a_whole_powerpoint_table_cut_over_slides_is_written_and_never_said_checked(self):
        head, a, b, c = ["ay", "adet"], ["Ocak", "5"], ["Şubat", "6"], ["Mart", "7"]
        named = {"type": "bullets", "title": "Sayılar", "bullets": [{"text": "x", "level": 0}]}
        for name, asked, pages in (
                ("header true, two pages", self.cut_deck([head, a, b], True), ([head, a], [head, b])),
                ("header true, three pages", self.cut_deck([head, a, b, c], True), ([head, a], [head, b], [head, c])),
                ("header false", self.cut_deck([head, a, b, c], False), ([head, a], [b], [c])),
                ("no header key", self.cut_deck([head, a, b], None), ([head, a], [b])),
                ("one page", self.cut_deck([head, a, b], True), ([head, a, b],)),
                ("a data row equal to the header", self.cut_deck([head, a, head, b], True), ([head, a], [head, head, b])),
                ("header false, a page that starts with the first row", self.cut_deck([a, b, a, c], False),
                 ([a, b], [a, c])),
                ("a header of odd spacing and a short row", self.cut_deck([[" ay ", "adet  x"], ["Ocak"], b], True),
                 ([["ay", "adet x"], ["Ocak", ""]], [["ay", "adet x"], b])),
                ("a bullets slide of the same title after it", self.cut_deck([head, a, b], True, named),
                 ([head, a], [head, b])),
                ("no bullet equal to the title", self.cut_deck([head, a, b], True, bullets=["Satış"]),
                 ([head, a], [head, b]))):
            with self.subTest(name=name):
                state = bo.VERIFIED if len(pages) == 1 else bo.UNVERIFIED  # OFFICEOUT1FIX4: only the uncut one
                self.assertEqual(self.real(".pptx", asked, _cut(asked, *pages)), ("a.pptx", state))
                (self.root / "a.pptx").unlink()

    def test_neg_a_powerpoint_title_lost_beside_a_copy_of_a_cut_table_is_never_said_checked(self):
        # CLREV-OFFICEOUT1FIX3 F1: the title a cut table repeats on its second page stood for a lost one
        head, a, b, c = ["ay", "adet"], ["Ocak", "5"], ["Şubat", "6"], ["Mart", "7"]
        one = {"type": "table", "title": "Aylar", "rows": [head, a, b], "header": True}
        two = dict(one, rows=[head, c])
        pages = [dict(one, rows=[head, a]), dict(one, rows=[head, b])]
        for form, asked, cut in (("a: two tables of one title in a row, the first cut", [one, two], pages + [two]),
                                 ("b: one table, cut", [one], pages)):
            for name, at in (("the second table", -1), ("the first page", 0)) if len(asked) == 2 else (("page one", 0),):
                for title in ("x", "Aylar x", "Ayla"):
                    with self.subTest(form=form, lost=name, title=title):
                        held = list(cut)
                        held[at] = dict(held[at], title=title)
                        self.assertEqual(self.real(".pptx", dict(DECK, slides=asked), dict(DECK, slides=held)),
                                         ("a.pptx", bo.UNVERIFIED))
                        (self.root / "a.pptx").unlink()
                        whole = list(asked)  # no table cut: a title that is nowhere any more writes no file
                        whole[at] = dict(whole[at], title=title)
                        # OFFICEOUT1FIX5: beside a second table of the same title that copy stands: not said checked
                        want = ("a.pptx", bo.UNVERIFIED) if len(asked) == 2 else (bo.Refusal("check_mismatch"), "")
                        self.assertEqual(self.real(".pptx", dict(DECK, slides=asked), dict(DECK, slides=whole)), want)
                        (self.root / "a.pptx").unlink(missing_ok=len(asked) != 2)
                        self.assertEqual(list(self.files()), [])
            with self.subTest(form=form, lost="nothing"):
                self.assertEqual(self.real(".pptx", dict(DECK, slides=asked), dict(DECK, slides=cut)),
                                 ("a.pptx", bo.UNVERIFIED))
                (self.root / "a.pptx").unlink()
                self.assertEqual(self.real(".pptx", dict(DECK, slides=asked)), ("a.pptx", bo.VERIFIED))
                (self.root / "a.pptx").unlink()

    def test_powerpoint_texts_on_another_slide_than_asked_are_never_said_checked(self):
        first, second = DECK["slides"][:2]
        for name, held in (("slides swapped", [second, first] + DECK["slides"][2:]),
                           ("a slide more", DECK["slides"] + [first]),
                           ("titles swapped", [dict(first, title=second["title"]), dict(second, title=first["title"])]
                            + DECK["slides"][2:])):
            with self.subTest(name=name):
                self.assertEqual(self.real(".pptx", DECK, dict(DECK, slides=held)), ("a.pptx", bo.UNVERIFIED))
                (self.root / "a.pptx").unlink()

    def test_two_asked_powerpoint_tables_of_one_title_with_more_pages_are_never_said_checked(self):
        head, a, b, c = ["ay", "adet"], ["Ocak", "5"], ["Şubat", "6"], ["Mart", "7"]
        first, second = self.cut_deck([head, a, b], True)["slides"][:2]
        other = dict(second, rows=[head, c])
        other.pop("speaker_notes")
        asked = dict(DECK, slides=[first, second, other])
        self.assertEqual(self.real(".pptx", asked), ("a.pptx", bo.VERIFIED))
        (self.root / "a.pptx").unlink()
        pages = [dict(second, rows=[head, a]), dict(other, rows=[head, b]), other]
        self.assertEqual(self.real(".pptx", asked, dict(DECK, slides=[first] + pages)), ("a.pptx", bo.UNVERIFIED))
        (self.root / "a.pptx").unlink()
        lost = dict(first, bullets=first["bullets"][:1])  # the bullet "Sayılar" is lost: a page title stands for it
        self.assertEqual(self.real(".pptx", asked, dict(DECK, slides=[lost] + pages)), ("a.pptx", bo.UNVERIFIED))
        (self.root / "a.pptx").unlink()
        # OFFICEOUT1FIX5: without a cut table too the titles stand for the lost bullet: written, never said checked
        self.assertEqual(self.real(".pptx", asked, dict(DECK, slides=[lost, second, other])), ("a.pptx", bo.UNVERIFIED))
        (self.root / "a.pptx").unlink()
        gone = [lost, dict(second, title="x"), dict(other, title="x")]  # no copy of "Sayılar" anywhere: no file
        self.assertEqual(self.real(".pptx", asked, dict(DECK, slides=gone)), (bo.Refusal("check_mismatch"), ""))

    def test_powerpoint_notes_and_subtitle_of_mixed_line_breaks_are_checked(self):
        for text in ("a\nb\u2028c", "a\nb\x85c", "a\u2029b\nc\nd", "a\nb", "a\u2028b", "a\x85b\u2029c"):
            for place, asked in (("notes", dict(DECK, slides=[dict(DECK["slides"][0], speaker_notes=text)])),
                                 ("subtitle", dict(DECK, subtitle=text))):
                with self.subTest(text=text, place=place):
                    self.assertEqual(self.real(".pptx", asked), ("a.pptx", bo.VERIFIED))
                    (self.root / "a.pptx").unlink()

    def test_neg_powerpoint_notes_or_subtitle_of_mixed_line_breaks_with_a_lost_line_writes_no_file(self):
        for text, held in (("a\nb\u2028c", "a\nb"), ("a\nb\u2028c", "a"), ("a\nb\x85c", "b\x85c"), ("a\nb\x85c", "a\nc"),
                           ("a\na\u2028b", "a\u2028b"), ("Satıştı\nb\u2028c", "x\nb\u2028c"),
                           ("Satış\nb\u2028c", "x\nb\u2028c")):  # "Satış" is a bullet too
            for place, key, base in (("notes", "speaker_notes", DECK["slides"][0]), ("subtitle", "subtitle", DECK)):
                asked, lost = dict(base, **{key: text}), dict(base, **{key: held})
                if place == "notes":
                    asked, lost = dict(DECK, slides=[asked, DECK["slides"][1]]), dict(DECK, slides=[lost, DECK["slides"][1]])
                with self.subTest(text=text, held=held, place=place):
                    if text.startswith("Satış\n"):  # OFFICEOUT1FIX5: the bullet stands for the lost line: not said checked
                        self.assertEqual(self.real(".pptx", asked, lost), ("a.pptx", bo.UNVERIFIED))
                        (self.root / "a.pptx").unlink()
                        continue
                    self.assertEqual(self.real(".pptx", asked, lost), (bo.Refusal("check_mismatch"), ""))
                    self.assertFalse(self.root.exists())

    def test_qt_loads_only_for_pdf(self):
        ensure = self.patch(self.studio_gui, "ensure_app", return_value=object())
        render = self.patch(self.studio_pdf, "render_pdf", return_value=b"%PDF-made")
        read = self.patch(self.pdf_read, "read_pdf", return_value=self.pdf_read.Refused("bad_pdf"))
        self.office(".docx", DOC_LISTING)
        self.office(".pptx", DECK_LISTING)
        self.folder().write("a.md", ".md", "a")
        self.assertEqual((ensure.call_count, render.call_count, read.call_count), (0, 0, 0))
        self.folder().write("a.pdf", ".pdf", json.dumps(DOC))
        self.assertEqual((ensure.call_count, render.call_count, read.call_count), (1, 1, 1))
        done = subprocess.run([sys.executable, "-c", _QT_PROBE], cwd=REPO, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        said, before, after, code = json.loads(done.stdout)
        self.assertEqual(said, ["a.md", "a.csv"])
        self.assertEqual(before, [])  # five other kinds written or tried: no Qt, no PDF module
        self.assertEqual(after, ["jarvis.studio_gui", "jarvis.studio_pdf"])  # asked for a .pdf: still no Qt without it
        self.assertEqual(code, "pdf_needs_gui")


class CapTests(Case):
    def test_default_caps(self):
        self.assertEqual((bo.MAX_TEXT_BYTES, bo.MAX_WRITES, bo.MAX_TOTAL_BYTES, bo.MAX_NAME),
                         (2 * 1024 * 1024, 10, 20 * 1024 * 1024, 100))
        self.assertEqual(bo.KINDS, (".csv", ".md", ".html", ".svg", ".docx", ".xlsx", ".pptx", ".pdf"))
        self.assertTrue(bo.DEFAULT_ROOT.endswith("\\Documents\\JARVIS\\ciktilar"))
        self.assertEqual(bo.DEFAULT_ROOT, os.path.expanduser("~") + "\\Documents\\JARVIS\\ciktilar")

    def test_two_mib_plus_one_is_too_large(self):
        self.assertEqual(self.folder().write("x.md", ".md", "a" * (2 * 1024 * 1024 + 1)), bo.Refusal("too_large"))
        self.assertFalse(self.root.exists())

    def test_the_size_cap_counts_utf8_bytes(self):
        out = self.folder(max_bytes=4)
        self.assertEqual(out.write("a.md", ".md", "çç"), "a.md")  # 2 chars, 4 bytes
        self.assertEqual(out.write("b.md", ".md", "çça"), bo.Refusal("too_large"))  # 3 chars, 5 bytes

    def test_the_eleventh_write_is_turn_cap_and_refusals_do_not_count(self):
        out = self.folder()
        for _ in range(10):
            self.assertEqual(out.write("CON.md", ".md", "x"), bo.Refusal("bad_name"))
        for i in range(10):
            self.assertEqual(out.write("w.md", ".md", "x"), "w.md" if i == 0 else "w (%d).md" % (i + 1))
        self.assertEqual(out.write("z.md", ".md", "x"), bo.Refusal("turn_cap"))
        self.assertEqual(len(self.files()), 10)

    def test_a_spent_cap_never_calls_the_producer(self):  # PPTXWIRE1FIX F2
        for caps, code in (({"max_writes": 1}, "turn_cap"), ({"max_total": 1}, "session_cap")):
            for kind in bo._STUDIO_KINDS:
                with self.subTest(code=code, kind=kind):
                    made = mock.Mock(return_value=b"PK")
                    out = self.folder(**caps)
                    self.assertIsInstance(out.write("w.md", ".md", "x"), str)
                    with mock.patch.dict(bo._PRODUCERS, {kind: made}):
                        self.assertEqual(out.write("a" + kind, kind, "{}"), bo.Refusal(code))
                    self.assertEqual(made.call_count, 0)
        out = self.folder(max_writes=1)
        out.write("w.md", ".md", "x")
        with mock.patch.object(studio_xlsx, "derive_report") as derive:
            self.assertEqual(out.write("a.xlsx", ".xlsx", "[]", b"PK"), bo.Refusal("turn_cap"))
        self.assertEqual(derive.call_count, 0)

    def test_the_session_total_is_capped(self):
        out = self.folder(max_total=10)
        self.assertEqual(out.write("a.md", ".md", "123456"), "a.md")
        self.assertEqual(out.write("b.md", ".md", "12345"), bo.Refusal("session_cap"))
        self.assertEqual(out.write("c.md", ".md", "1234"), "c.md")
        self.assertEqual(out.write("d.md", ".md", "1"), bo.Refusal("session_cap"))


class TurnCapTests(Case):
    """BRAINOUTCAP1: one brain_serve process serves one turn; 10 writes and 20 MiB per turn, 2 MiB per file."""

    REFUSED = (("CON.md", ".md", "x", "bad_name"), ("a.md", ".csv", "x", "kind_mismatch"),
               ("a.exe", ".exe", "x", "bad_kind"), ("a.md", ".md", None, "bad_text"),
               ("a.md", ".md", "\ud800", "bad_text"), ("a.md", ".md", "a" * (2 * 1024 * 1024 + 1), "too_large"))

    def test_ten_writes_land_and_the_eleventh_is_turn_cap(self):
        out = self.folder()
        for i in range(10):
            self.assertEqual(out.write("t%d.md" % i, ".md", "x"), "t%d.md" % i)
        self.assertEqual(out.write("t10.md", ".md", "x"), bo.Refusal("turn_cap"))
        self.assertEqual(out.write("t10.csv", ".csv", "x"), bo.Refusal("turn_cap"))
        self.assertEqual(self.files(), sorted("t%d.md" % i for i in range(10)))

    def test_refusals_between_writes_do_not_count_toward_the_turn(self):
        out = self.folder()
        for i in range(10):
            for name, kind, text, code in self.REFUSED:
                self.assertEqual(out.write(name, kind, text), bo.Refusal(code))
            self.assertEqual(out.write("t%d.md" % i, ".md", "x"), "t%d.md" % i)
        self.assertEqual(out.write("t10.md", ".md", "x"), bo.Refusal("turn_cap"))
        self.assertEqual(len(self.files()), 10)

    def test_twenty_mib_land_and_one_byte_more_is_session_cap(self):
        out = self.folder(max_writes=11)  # 10 x 2 MiB is exactly the default total; the 11th write tests the byte cap
        full = "a" * bo.MAX_TEXT_BYTES
        for i in range(10):
            self.assertEqual(out.write("t%d.md" % i, ".md", full), "t%d.md" % i)
        self.assertEqual(out.write("t10.md", ".md", "a"), bo.Refusal("session_cap"))
        self.assertEqual(sum(os.path.getsize(self.root / n) for n in self.files()), 20 * 1024 * 1024)
        self.assertEqual(len(self.files()), 10)


class RootTests(Case):
    def setUp(self):
        super().setUp()
        self.read = self.tmp / "brain"
        self.read.mkdir()
        self.forbidden = [str(REPO), str(REPO / "data"), str(Path.home() / ".jarvis"), str(self.read)]

    def test_forbidden_roots_and_their_insides_and_parents(self):
        for root in (REPO, REPO / "data", REPO / "data" / "x", REPO / "jarvis", Path.home() / ".jarvis",
                     Path.home() / ".jarvis" / "out", self.read, self.read / "out", self.tmp,
                     str(REPO).upper(), str(REPO) + "\\", str(REPO / "data") + "\\.\\x"):
            with self.subTest(root=root):
                self.assertEqual(bo.root_refusal(str(root), self.forbidden), bo.Refusal("root_forbidden"))

    def test_malformed_roots(self):
        for root in (None, 5, "", "out", "a\\b", "C:out", str(self.tmp) + "\\..\\x", str(self.tmp) + "/../x",
                     "\\\\host\\share\\o", "//host/share/o", "\\\\?\\C:\\o", str(self.tmp) + "\x00"):
            with self.subTest(root=root):
                self.assertEqual(bo.root_refusal(root, self.forbidden), bo.Refusal("bad_root"))

    def test_a_temp_sibling_is_allowed(self):
        self.assertIsNone(bo.root_refusal(str(self.root), self.forbidden))
        self.assertIsNone(bo.root_refusal(str(self.tmp / "brain2"), self.forbidden))  # a prefix is not a parent

    def test_a_bad_forbidden_entry_fails_closed(self):
        self.assertEqual(bo.root_refusal(str(self.root), [None]), bo.Refusal("bad_root"))

    def test_a_protected_name_in_the_root_is_forbidden(self):  # BRAINOUT1FIX F3: the caller's shared list
        seen = []

        def protected(path):
            seen.append(path)
            return "secret" in path.lower()
        self.assertEqual(bo.root_refusal(str(self.tmp / "SECRET" / "o"), self.forbidden, protected),
                         bo.Refusal("root_forbidden"))
        self.assertIsNone(bo.root_refusal(str(self.root), self.forbidden, protected))
        self.assertIn(str(self.root), seen)
        self.assertEqual(bo.root_refusal(str(self.root), self.forbidden, lambda p: 1 / 0), bo.Refusal("bad_root"))


class ReadBackTests(Case):
    """XLSXCHECK1: a made .xlsx is read back before it is named. The producer and the reader are fakes
    (no openpyxl needed); the comparer is the real one."""

    BOOK = {"sheets": [{"name": "S", "header": True, "rows": [["ad", 5], ["x", 2.5]]}]}
    READ = {"sheets": [{"name": "S", "rows": [["ad", 5], ["x", 2.5]]}]}
    DATA = b"PK-made"

    def make(self, read, *, date1904=False, folder=None, name="a.xlsx", book=None, compared=None):
        """(result, state) of one write; the reader answers `read` (raised when it is an exception)."""
        def load(data):
            self.assertEqual(data, self.DATA)  # the made bytes are what is read back
            if isinstance(read, Exception):
                raise read
            return read
        folder = folder or self.folder()
        patches = [mock.patch.dict(bo._PRODUCERS, {".xlsx": lambda value: self.DATA}),
                   mock.patch.object(studio_xlsx, "load_xlsx", load),
                   mock.patch.object(xlsx_verify, "read_date1904", lambda data: date1904)]
        if compared is not None:
            patches.append(mock.patch.object(xlsx_verify, "compare_books", lambda asked, got: compared))
        for patch in patches:
            patch.start()
        try:
            return folder.write(name, ".xlsx", json.dumps(book or self.BOOK)), folder.state
        finally:
            for patch in patches:
                patch.stop()

    def test_mismatch_writes_no_file(self):
        for read in ({"sheets": [{"name": "S", "rows": [["ad", 6], ["x", 2.5]]}]},
                     {"sheets": [{"name": "T", "rows": self.READ["sheets"][0]["rows"]}]},
                     {"sheets": [{"name": "S", "rows": [["ad", 5]]}]}):
            with self.subTest(read=read):
                self.assertEqual(self.make(read), (bo.Refusal("check_mismatch"), ""))
                self.assertFalse(self.root.exists())  # no file, no placeholder, no folder

    def test_mismatch_counts_as_no_write(self):
        folder = self.folder(max_writes=1)
        self.assertEqual(self.make({"sheets": [{"name": "S", "rows": []}]}, folder=folder)[0],
                         bo.Refusal("check_mismatch"))
        self.assertEqual(self.make(self.READ, folder=folder), ("a.xlsx", "verified"))

    def test_reader_refusal_is_unverified(self):
        for i, read in enumerate((studio_xlsx.Refused("bad_file"), RuntimeError("SECRET"), RecursionError(), None, {}, 5)):
            with self.subTest(read=repr(read)):
                name = "r%d.xlsx" % i
                self.assertEqual(self.make(read, name=name), (name, "unverified"))
                self.assertEqual((self.root / name).read_bytes(), self.DATA)

    def test_comparer_refusal_or_unknown_word_is_unverified(self):
        for i, word in enumerate((xlsx_verify.Refused("unverifiable:formula"), "perhaps", True, "")):
            with self.subTest(word=repr(word)):
                self.assertEqual(self.make(self.READ, name="w%d.xlsx" % i, compared=word)[1], "unverified")

    def test_disk_bytes_differ_is_not_verified(self):
        real = os.replace
        for i, other in enumerate((b"PK-else", b"PK-made-and-more", b"PK", b"")):
            def swap(part, target, other=other):
                real(part, target)
                Path(target).write_bytes(other)
            with self.subTest(other=other), mock.patch.object(bo.os, "replace", swap):
                name = "d%d.xlsx" % i
                self.assertEqual(self.make(self.READ, name=name), (name, "unverified"))

    def test_an_unreadable_file_on_disk_is_a_landed_unverified_write(self):
        real = os.replace

        def gone(part, target):
            real(part, target)
            os.unlink(target)
        folder = self.folder(max_writes=1)
        with mock.patch.object(bo.os, "replace", gone):
            self.assertEqual(self.make(self.READ, folder=folder), ("a.xlsx", "unverified"))
        self.assertEqual(folder.write("b.md", ".md", "x"), bo.Refusal("turn_cap"))  # it counted

    def test_docx_that_cannot_be_opened_never_says_verified(self):  # OFFICEOUT1: it is read back now
        folder = self.folder()
        self.assertEqual(folder.state, "")
        self.assertEqual(self.make(self.READ, folder=folder), ("a.xlsx", "verified"))
        with mock.patch.dict(bo._PRODUCERS, {".docx": lambda value: self.DATA}), \
                mock.patch.object(studio_xlsx, "load_xlsx", side_effect=AssertionError):
            self.assertEqual((folder.write("a.docx", ".docx", "{}"), folder.state), ("a.docx", "unverified"))
            self.assertEqual((folder.write("a.md", ".md", "x"), folder.state), ("a.md", ""))

    def test_a_refusal_clears_the_state_of_the_write_before(self):
        folder = self.folder()
        self.assertEqual(self.make(self.READ, folder=folder)[1], "verified")
        self.assertEqual((folder.write("../a.xlsx", ".xlsx", "{}"), folder.state), (bo.Refusal("bad_name"), ""))

    def test_checked_file_is_verified(self):
        self.assertEqual(self.make(self.READ), ("a.xlsx", "verified"))
        self.assertEqual(self.make(self.READ), ("a (2).xlsx", "verified"))
        self.assertEqual(self.files(), ["a (2).xlsx", "a.xlsx"])
        self.assertEqual((self.root / "a.xlsx").read_bytes(), self.DATA)

    def test_date_system_is_handed_on_and_its_refusal_only_matters_for_a_date(self):
        refused = xlsx_verify.Refused("unverifiable:date_system")
        self.assertEqual(self.make(self.READ, date1904=refused, name="p.xlsx")[1], "verified")
        asked = {"sheets": [{"name": "S", "rows": [["2026-12-25"]]}]}
        seen = []
        real = xlsx_verify.compare_books
        with mock.patch.object(xlsx_verify, "compare_books", lambda a, r: seen.append(r) or real(a, r)):
            self.make(asked, date1904=True, book=asked, name="q.xlsx")
            self.make(asked, date1904=refused, book=asked, name="r.xlsx")
        self.assertEqual([r.get("date1904") for r in seen], [True, None])

    def test_the_producer_cannot_change_what_is_compared(self):
        def render(value):
            value["sheets"][0]["rows"] = []
            return self.DATA
        folder = self.folder()
        with mock.patch.dict(bo._PRODUCERS, {".xlsx": render}), \
                mock.patch.object(studio_xlsx, "load_xlsx", lambda data: {"sheets": [{"name": "S", "rows": []}]}):
            self.assertEqual(folder.write("a.xlsx", ".xlsx", json.dumps(self.BOOK)), bo.Refusal("check_mismatch"))

    def test_the_real_producer_and_reader(self):
        """In-body branch, never a skip: without openpyxl the producer refuses and nothing is written."""
        rows = [["ad", "sayı", None], ["Ömer <&> \"q\"", 5, 2.5], [True, -1e-7, 0.1], ["", None, "a\nb"], ["007", " x ", 10**9]]
        folder = self.folder()
        got = folder.write("g.xlsx", ".xlsx", json.dumps({"sheets": [
            {"name": "Gider", "header": True, "rows": rows}, {"name": "Boş", "rows": []}]}))
        if got == bo.Refusal("studio_unavailable"):
            self.assertEqual((self.files(), folder.state), ([], ""))
        else:
            self.assertEqual((got, folder.state), ("g.xlsx", "verified"))

    def test_neg_real_workbook_with_a_lost_row_writes_no_file_real_reader_and_comparer(self):
        """OFFICEOUT1FIX2: the real producer writes the book without its last row, the real reader and the real
        comparer see it. In-body branch, never a skip: without openpyxl the producer refuses."""
        rows = [["ad", "sayı"], ["Kira", 5000], ["Su", 500]]
        for name, held in (("row", rows[:2]), ("cell", rows[:2] + [["Su", None]]), ("amount", rows[:2] + [["Su", 501]])):
            with self.subTest(lost=name):
                render = mock.Mock(side_effect=lambda book: studio_xlsx.render_xlsx(
                    {"sheets": [dict(book["sheets"][0], rows=held)]}))
                folder = self.folder()
                with mock.patch.dict(bo._PRODUCERS, {".xlsx": render}):
                    got = folder.write("g.xlsx", ".xlsx", json.dumps({"sheets": [
                        {"name": "Gider", "header": True, "rows": rows}]}))
                self.assertEqual(render.call_count, 1)
                if got != bo.Refusal("studio_unavailable"):
                    self.assertEqual(got, bo.Refusal("check_mismatch"))
                self.assertEqual((self.files(), folder.state), ([], ""))


class EditTests(Case):
    """XLSXFROM1: write(..., source) makes a changed copy and checks it against the source and the landings.
    The producer and the reader are fakes; the comparison is the real one."""

    BOOK, DATA = b"PK-source", b"PK-made"
    ROWS = [["ad", 5], ["x", 2.5]]
    STEPS = [{"op": "set_cell", "sheet": "S", "cell": "B2", "value": 7}]
    SEVEN = (L("S", (2, 2), "number", 7.0),)
    ADD = [{"op": "append_rows", "sheet": "S", "rows": [["y", 1], [None, True]]}]
    ADDED = (L("S", (3, 1), "text", "y"), L("S", (3, 2), "number", 1.0), L("S", (4, 2), "bool", True))

    @staticmethod
    def cells(rows):
        """Rows as read_cells names them: "=..." is a formula, a tuple stands as it is."""
        kinds = {bool: "bool", str: "text", int: "number", float: "number"}
        found = {}
        for r, row in enumerate(rows, 1):
            for c, value in enumerate(row, 1):
                if type(value) is tuple:
                    found[r, c] = value
                elif type(value) is str and value[:1] == "=":
                    found[r, c] = "formula", value[1:]
                elif value is not None and value != "":
                    found[r, c] = kinds[type(value)], float(value) if type(value) is int else value
        return found

    def edit(self, read, steps=None, *, landed=SEVEN, rows=None, made=None, name="a.xlsx", source=BOOK,
             date1904=False, text=None):
        """(result, state) of one edit. rows: the source sheet; read: what the copy reads back as;
        landed: where the editor says it wrote; date1904: of both books, or a pair."""
        def load(data):
            found = {self.BOOK: rows or self.ROWS, self.DATA: read}[data]
            if isinstance(found, Exception):
                raise found
            if type(found) is studio_xlsx.Refused:
                return found
            return {n: self.cells(r) for n, r in (found if type(found) is dict else {"S": found}).items()}

        def base(data):
            return date1904[data == self.DATA] if type(date1904) is tuple else date1904
        folder = self.folder()
        self.asked = []

        def edit(source, steps):
            self.asked.append((source, steps))
            return studio_xlsx.Derived(self.DATA, landed=landed) if made is None else made
        with mock.patch.dict(bo._PRODUCERS, {"edit": edit}), mock.patch.object(studio_xlsx, "read_cells", load), \
                mock.patch.object(xlsx_verify, "read_date1904", base):
            text = json.dumps(self.STEPS if steps is None else steps) if text is None else text
            got = folder.write(name, ".xlsx", text, source)
        self.reason = folder.reason
        return got, folder.state

    def refused(self, got, code):
        self.assertEqual(got, (bo.Refusal(code), ""))
        self.assertFalse(self.root.exists())

    def verified(self, got):
        self.assertEqual((got[1], self.reason), ("verified", ""))
        self.assertIs(type(got[0]), str)

    def test_neg_a_wrong_landing_is_a_mismatch(self):
        """The file holds what was asked for; the landing says something else, in one field each."""
        good = [["ad", 5], ["x", 7]]
        for wrong in (L("T", (2, 2), "number", 7.0), L("S", (2, 1), "number", 7.0), L("S", (1, 2), "number", 7.0),
                      L("S", None, "number", 7.0), L("S", (2, 2), "text", 7.0), L("S", (2, 2), "bool", 7.0),
                      L("S", (2, 2), "number", 7), L("S", (2, 2), "number", 8.0), L("S", (2, 2), "text", "7"),
                      L("S", (2, 2), "date", 7.0), L("S", (2, 2), "empty"), L("S", None, "sheet")):
            with self.subTest(landing=wrong):
                self.refused(self.edit(good, landed=(wrong,)), "check_mismatch")
        for landed in ((), self.SEVEN * 2, None):  # too few, too many, none at all
            with self.subTest(landed=landed):
                self.refused(self.edit(good, landed=landed), "check_mismatch")

    def test_neg_file_and_landing_wrong_alike_is_a_mismatch(self):
        """They agree, but the step named another cell, or a text and not an error."""
        self.refused(self.edit([*self.ROWS, [None, 7]], landed=(L("S", (3, 2), "number", 7.0),)), "check_mismatch")
        steps = [{**self.STEPS[0], "value": "#N/A"}]
        self.refused(self.edit([["ad", 5], ["x", ("error", "#N/A")]], steps,
                               landed=(L("S", (2, 2), "error", "#N/A"),)), "check_mismatch")

    def test_a_text_of_spaces_alone_is_no_mismatch(self):
        """The file may hold it whole or shortened; the landing says the text that was asked."""
        for text, asked, short in ((" ", " ", ""), ("\r\n\t", "\n\t", ""), (" \xa0", " \xa0", "\xa0"),
                                   (" x ", " x ", " x ")):
            for held in (asked, short):
                with self.subTest(text=text, held=held):
                    self.verified(self.edit([["ad", 5], ["x", held]], [{**self.STEPS[0], "value": text}],
                                            landed=(L("S", (2, 2), "text", asked),)))

    def test_neg_another_form_of_a_text_of_spaces_is_a_mismatch(self):
        for text, held in ((" ", "  "), ("  ", " "), (" \xa0 ", " \xa0"), (" \xa0 ", ""), ("\xa0", ""), (" x ", "x"),
                           (" x ", ""), ("", " "), (" ", 5), (" ", ("error", " ")), (" ", ("formula", ""))):
            with self.subTest(text=text, held=held):
                self.refused(self.edit([["ad", 5], ["x", held]], [{**self.STEPS[0], "value": text}],
                                       landed=(L("S", (2, 2), "text", text),)), "check_mismatch")
        for text, said in ((" ", ""), (" \xa0 ", "\xa0")):  # the landing says the short form
            with self.subTest(text=text, said=said):
                self.refused(self.edit([["ad", 5], ["x", said]], [{**self.STEPS[0], "value": text}],
                                       landed=(L("S", (2, 2), "text", said),)), "check_mismatch")

    def test_neg_only_a_place_whose_last_value_is_a_text_has_two_forms(self):
        for held, short in ((" ", ""), (" \xa0 ", "\xa0")):  # a text of the source, at a place no step wrote to
            rows = [[held, 5], ["x", 2.5]]
            with self.subTest(held=held):
                self.verified(self.edit([[held, 5], ["x", 7]], rows=rows))
                self.assertEqual(self.edit([[short, 5], ["x", 7]], rows=rows)[0], bo.Refusal("check_mismatch"))
        steps = [{**self.STEPS[0], "value": value} for value in (" ", 7, " ", None)]
        landed = (L("S", (2, 2), "text", " "), *self.SEVEN, L("S", (2, 2), "text", " "), L("S", (2, 2), "empty"))
        for count, good, wrong in ((2, 7, (" ", "")), (4, "", (" ", 7))):
            self.verified(self.edit([["ad", 5], ["x", good]], steps[:count], landed=landed[:count]))
            for read in wrong:
                with self.subTest(count=count, read=read):
                    self.assertEqual(self.edit([["ad", 5], ["x", read]], steps[:count], landed=landed[:count])[0],
                                     bo.Refusal("check_mismatch"))

    def test_a_row_under_an_added_text_of_spaces_is_verified(self):
        steps = [{"op": "append_rows", "sheet": "S", "rows": [[value]]} for value in (" ", "y")]
        landed = (L("S", (3, 1), "text", " "), L("S", (4, 1), "text", "y"))
        for held in (" ", ""):
            with self.subTest(held=held):
                self.assertEqual(self.edit([*self.ROWS, [held], ["y"]], steps, landed=landed)[1], "verified")

    def test_neg_a_wrong_landing_of_an_added_row_is_a_mismatch(self):
        """The file agrees with the landing, both are wrong: a column, a row, a place over what is filled."""
        y, one, true = self.ADDED
        shifted = (L("S", (3, 2), "text", "y"), L("S", (3, 3), "number", 1.0), L("S", (4, 3), "bool", True))
        apart = (y, one, L("S", (5, 2), "bool", True))
        split = (y, L("S", (4, 2), "number", 1.0), true)
        self.refused(self.edit([*self.ROWS, [None, "y", 1], [None, None, True]], self.ADD, landed=shifted),
                     "check_mismatch")
        self.refused(self.edit([*self.ROWS, ["y", 1], [], [None, True]], self.ADD, landed=apart), "check_mismatch")
        self.refused(self.edit([*self.ROWS, ["y"], [None, True]], self.ADD, landed=split), "check_mismatch")
        rows = [["ad", 5], [], [None, None, "z"]]  # row 2 is free, but it is not under the last filled one
        self.refused(self.edit([["ad", 5], ["y"], [None, None, "z"]], [{"op": "append_rows", "sheet": "S",
                                                                         "rows": [["y"]]}],
                               landed=(L("S", (2, 1), "text", "y"),), rows=rows), "check_mismatch")
        self.verified(self.edit([*self.ROWS, ["y", 1], [None, True]], self.ADD, landed=self.ADDED))

    def test_neg_a_wrong_landing_of_a_new_sheet_is_a_mismatch(self):
        steps, read = [{"op": "add_sheet", "name": "T"}], {"S": self.ROWS, "T": []}
        self.verified(self.edit(read, steps, landed=(L("T", None, "sheet"),)))
        for landing in (L("U", None, "sheet"), L("T", (1, 1), "sheet"), L("T", None, "empty")):
            with self.subTest(landing=landing):
                self.assertEqual(self.edit(read, steps, landed=(landing,))[0], bo.Refusal("check_mismatch"))
        again = [{"op": "add_sheet", "name": "S"}]  # it would empty the sheet that is there
        self.assertEqual(self.edit({"S": []}, again, landed=(L("S", None, "sheet"),))[0],
                         bo.Refusal("check_mismatch"))
        self.assertEqual(self.edit({"T": [], "S": self.ROWS}, steps, landed=(L("T", None, "sheet"),))[0],
                         bo.Refusal("check_mismatch"))  # not at the end

    def test_neg_a_text_in_a_date_cell_is_a_mismatch(self):
        day, steps = ("date", 45000.0), [{"op": "set_cell", "sheet": "S", "cell": "B2", "value": "2023-03-15"}]
        landed, rows = (L("S", (2, 2), "text", "2023-03-15"),), [["ad", 5], ["x", day]]
        self.refused(self.edit(rows, steps, landed=landed, rows=rows), "check_mismatch")  # never written
        for read in ("2023-03-15", ("number", 45000.0), ("date", 45001.0)):  # a neighbour that was a date
            with self.subTest(read=read):
                self.refused(self.edit([["ad", read], ["x", 7]], rows=[["ad", day], ["x", 2.5]]), "check_mismatch")
        self.verified(self.edit([["ad", day], ["x", 7]], rows=[["ad", day], ["x", 2.5]]))

    def test_neg_a_moved_row_is_a_mismatch(self):
        steps = [{"op": "append_rows", "sheet": "S", "rows": [["new"]]}]
        for read, place in (([self.ROWS[0], [], self.ROWS[1], ["new"]], 4), ([[], *self.ROWS, ["new"]], 4),
                            ([*self.ROWS, [], ["new"]], 3), ([*self.ROWS, ["new"]], 4)):
            with self.subTest(read=read):
                self.refused(self.edit(read, steps, landed=(L("S", (place, 1), "text", "new"),)), "check_mismatch")

    def test_neg_a_changed_neighbour_cell_is_a_mismatch(self):
        for row in (["ad", 5.5], ["ad", "5"], ["ad", True], ["ad"], ["ad", 5, "more"], ["AD", 5], ["ad", "=5"],
                    ["ad", ("error", "#N/A")], [None, "ad", 5]):
            with self.subTest(row=row):
                self.refused(self.edit([row, ["x", 7]]), "check_mismatch")
        self.refused(self.edit([["ad", 5], ["x", 7], [None, "low"]]), "check_mismatch")

    def test_edit_mismatch_writes_no_file(self):
        for read in ([["ad", 5], ["x", 2.5]], [["ad", 5], ["x", 8]], [["ad", 6], ["x", 7]], [["ad", 5]],
                     {"S": [["ad", 5], ["x", 7]], "T": []}, {"T": [["ad", 5], ["x", 7]]},
                     [["ad", 5], ["x", 7], ["more"]]):
            with self.subTest(read=read):
                self.refused(self.edit(read), "check_mismatch")

    def test_a_source_that_is_no_bytes_or_for_another_kind_is_refused(self):
        for source in ("PK", 5, [], bytearray(b"PK"), str(self.tmp / "a.xlsx")):
            with self.subTest(source=source):
                self.refused(self.edit(self.ROWS, source=source), "bad_source")
                self.assertEqual(self.asked, [])
        for kind, text in ((".docx", "{}"), (".md", "x"), (".csv", "a,b")):
            with self.subTest(kind=kind):
                self.assertEqual(self.folder().write("a" + kind, kind, text, b"PK"), bo.Refusal("bad_source"))
        self.assertFalse(self.root.exists())

    def test_steps_that_are_no_strict_json_are_refused(self):
        for text in ("", "[", "nope", "[NaN]", '[{"op": 1, "op": 2}]', "[" * 100000):
            with self.subTest(text=text[:30]):
                self.refused(self.edit(self.ROWS, text=text), "bad_json")
                self.assertEqual(self.asked, [])

    def test_a_producer_refusal_is_one_plain_code(self):
        missing = studio_xlsx.studio_deps.STUDIO_MISSING
        for reason, code in ((missing, "studio_unavailable"), ("macro", "not_editable"),
                             ("not_editable:picture", "not_editable"), ("load_failed", "load_failed"),
                             ("bad_step:3", "bad_step"), (None, "render_failed"), (5, "render_failed")):
            with self.subTest(reason=reason):
                self.refused(self.edit(self.ROWS, made=SimpleNamespace(reason=reason)), code)

    def test_edited_copy_is_verified(self):
        self.assertEqual(self.edit([["ad", 5], ["x", 7]]), ("a.xlsx", "verified"))
        self.assertEqual(self.asked, [(self.BOOK, self.STEPS)])
        self.assertEqual((self.root / "a.xlsx").read_bytes(), self.DATA)

    def test_every_step_kind_is_followed(self):
        steps = [{"op": "set_cell", "sheet": "S", "cell": "AA4", "value": "far"},
                 {"op": "append_rows", "sheet": "S", "rows": [[None, True], [None], ["z"]]},
                 {"op": "append_rows", "sheet": "S", "rows": [[None, None]]},
                 {"op": "append_rows", "sheet": "S", "rows": [["after"]]},
                 {"op": "add_sheet", "name": "T"},
                 {"op": "append_rows", "sheet": "T", "rows": [[1]]}]
        landed = (L("S", (4, 27), "text", "far"), L("S", (5, 2), "bool", True), L("S", (7, 1), "text", "z"),
                  L("S", (9, 1), "text", "after"), L("T", None, "sheet"), L("T", (1, 1), "number", 1.0))
        read = {"S": [["ad", 5], ["x", 2.5], [], [None] * 26 + ["far"], [None, True], [], ["z"], [], ["after"]],
                "T": [[1]]}
        self.assertEqual(self.edit(read, steps, landed=landed), ("a.xlsx", "verified"))
        read["S"][3] = [None] * 25 + ["far"]
        self.assertEqual(self.edit(read, steps, landed=landed), (bo.Refusal("check_mismatch"), ""))

    def test_the_last_value_of_a_place_counts(self):
        steps = [{"op": "set_cell", "sheet": "S", "cell": "B2", "value": v} for v in (1, None, "a\r\nb\rc")]
        landed = (L("S", (2, 2), "number", 1.0), L("S", (2, 2), "empty"), L("S", (2, 2), "text", "a\nb\nc"))
        self.verified(self.edit([["ad", 5], ["x", "a\nb\nc"]], steps, landed=landed))
        self.assertEqual(self.edit([["ad", 5], ["x", 1]], steps, landed=landed)[0], bo.Refusal("check_mismatch"))
        self.verified(self.edit([["ad", 5], ["x"]], steps[:2], landed=landed[:2]))
        self.verified(self.edit([["ad", 5], ["x"]], [{**steps[0], "value": ""}], landed=(L("S", (2, 2), "text", ""),)))

    def test_edit_never_overwrites_the_source(self):
        self.root.mkdir()
        (self.root / "a.xlsx").write_bytes(self.BOOK)
        self.assertEqual(self.edit([["ad", 5], ["x", 7]]), ("a (2).xlsx", "verified"))
        self.assertEqual((self.root / "a.xlsx").read_bytes(), self.BOOK)
        self.assertEqual(self.files(), ["a (2).xlsx", "a.xlsx"])

    def test_a_number_in_a_date_cell_is_verified_and_a_wrong_one_is_refused(self):
        """Each wrong read-back is held against its own number."""
        for value, wrong in ((45000, (45001.0, 44999.0)), (0.5, (13 / 24, 0.0)), (0.0625, (2.5 / 24, -0.0625))):
            steps = [{"op": "set_cell", "sheet": "S", "cell": "B2", "value": value}]
            landed, rows = (L("S", (2, 2), "date", float(value)),), [["ad", 5], ["x", ("date", 1.0)]]
            with self.subTest(value=value):
                self.verified(self.edit([["ad", 5], ["x", ("date", float(value))]], steps, landed=landed, rows=rows))
            for read in (*(("date", number) for number in wrong), ("number", float(value)), "2023-03-15", "text"):
                with self.subTest(value=value, read=read):
                    self.assertEqual(self.edit([["ad", 5], ["x", read]], steps, landed=landed, rows=rows),
                                     (bo.Refusal("check_mismatch"), ""))

    def test_a_step_never_makes_a_day_of_a_number(self):
        """The format of a cell stays: a landing and a file that agree on another one are both wrong."""
        for held, landing in ((2.5, "date"), (("date", 2.5), "number")):
            read = ("date", 7.0) if landing == "date" else 7
            with self.subTest(landing=landing):
                self.refused(self.edit([["ad", 5], ["x", read]], landed=(L("S", (2, 2), landing, 7.0),),
                                       rows=[["ad", 5], ["x", held]]), "check_mismatch")

    def test_added_rows_in_another_place_and_wrong_values_are_refused(self):
        steps, landed = [{"op": "append_rows", "sheet": "S", "rows": [["y", 1]]}], self.ADDED[:2]
        for read in ([*self.ROWS, [], ["y", 1]], [*self.ROWS, [], ["y", 2]], [*self.ROWS, ["y", 2]]):
            with self.subTest(read=read):
                self.assertEqual(self.edit(read, steps, landed=landed), (bo.Refusal("check_mismatch"), ""))
        # no row was added to this sheet: a moved row in it is a wrong book
        other = {"S": [["ad", 5], [], ["x", 2.5]], "T": [["y", 1]]}
        steps = [{"op": "add_sheet", "name": "T"}, {"op": "append_rows", "sheet": "T", "rows": [["y", 1]]}]
        landed = (L("T", None, "sheet"), L("T", (1, 1), "text", "y"), L("T", (1, 2), "number", 1.0))
        self.verified(self.edit({"S": self.ROWS, "T": [["y", 1]]}, steps, landed=landed))
        self.assertEqual(self.edit(other, steps, landed=landed), (bo.Refusal("check_mismatch"), ""))

    def test_a_check_that_cannot_run_is_unverified(self):
        self.assertEqual(self.edit(RuntimeError("SECRET")), ("a.xlsx", "unverified"))
        self.assertEqual(self.reason, "check_failed")
        self.assertEqual(self.edit(studio_xlsx.Refused("cells_unread:SECRET")), ("a (2).xlsx", "unverified"))
        self.assertEqual(self.reason, "cells_unread")
        self.assertEqual(self.edit(self.ROWS, rows=studio_xlsx.Refused("cells_unread"))[1], "unverified")

    def test_a_formula_is_compared_as_it_is_written(self):
        self.assertEqual(self.edit([["ad", 5], ["x", 7]], rows=[["ad", "=1+1"], ["x", 2.5]])[1], "")  # a formula lost by the copy
        steps, landed = [{"op": "set_cell", "sheet": "S", "cell": "A1", "value": "no"}], (L("S", (1, 1), "text", "no"),)
        rows = [["ad", 5], ["x", "=1+1"]]
        self.assertEqual(self.edit([["no", 5], ["x", "=1+2"]], steps, landed=landed, rows=rows)[1], "")
        self.verified(self.edit([["no", 5], ["x", "=1+1"]], steps, landed=landed, rows=rows))

    def test_the_date_base_of_the_copy_is_used(self):
        steps = [{"op": "set_cell", "sheet": "S", "cell": "B2", "value": 45000}]
        landed, rows = (L("S", (2, 2), "date", 45000.0),), [["ad", 5], ["x", ("date", 1.0)]]
        read = [["ad", 5], ["x", ("date", 45000.0)]]
        unknown = xlsx_verify.Refused("unverifiable:date_system")
        for base in ((True, False), (False, True)):  # the same number is another day
            with self.subTest(base=base):
                self.refused(self.edit(read, steps, landed=landed, rows=rows, date1904=base), "check_mismatch")
        self.verified(self.edit(read, steps, landed=landed, rows=rows, date1904=True))
        for base in (unknown, (unknown, False), (False, unknown)):
            with self.subTest(base=base):
                self.assertEqual(self.edit(read, steps, landed=landed, rows=rows, date1904=base)[1], "unverified")
                self.assertEqual(self.reason, "date_system")
        self.assertEqual(self.edit([["ad", 5], ["x", 7]], date1904=unknown)[1], "verified")  # no day in it
        wrong = self.edit([["ad", 5], ["x", 8]], date1904=unknown)
        self.assertEqual(wrong, (bo.Refusal("check_mismatch"), ""))

    def test_only_an_answer_of_the_editor_with_bytes_is_taken(self):
        for made in (self.DATA, SimpleNamespace(data=self.DATA, landed=self.SEVEN), studio_xlsx.Derived("PK"),
                     studio_xlsx.Derived(None)):
            with self.subTest(made=made):
                self.refused(self.edit([["ad", 5], ["x", 7]], made=made), "render_failed")

    def test_a_file_that_does_not_hold_the_checked_bytes_is_unverified(self):
        with mock.patch.object(bo, "_holds", return_value=False):
            self.assertEqual(self.edit([["ad", 5], ["x", 7]]), ("a.xlsx", "unverified"))
        self.assertEqual(self.reason, "not_held")

    def test_the_real_editor_and_reader(self):
        """In-body branch, never a skip: without openpyxl the editor refuses and nothing is written."""
        source = studio_xlsx.render_xlsx({"sheets": [{"name": "Gider", "header": True,
                                                      "rows": [["ad", "tutar"], ["Ömer", 5], ["_x0041_", 2.5]]}]})
        steps = [{"op": "set_cell", "sheet": "Gider", "cell": "B2", "value": 7.25},
                 {"op": "append_rows", "sheet": "Gider", "rows": [["yeni", True]]}, {"op": "add_sheet", "name": "Boş"}]
        folder = self.folder()
        got = folder.write("g.xlsx", ".xlsx", json.dumps(steps), source if type(source) is bytes else editable_bytes())
        if type(source) is not bytes:
            self.assertEqual((got, self.files()), (bo.Refusal("studio_unavailable"), []))
            return
        self.assertEqual((got, folder.state), ("g.xlsx", "verified"))
        self.assertEqual(bo.sheet_text((self.root / "g.xlsx").read_bytes()),
                         "sheet: Gider\n1\tad\ttutar\n2\tÖmer\t7.25\n3\t_x0041_\t2.5\n4\tyeni\tTRUE\nsheet: Boş")
        self.assertEqual(folder.write("h.xlsx", ".xlsx", json.dumps(steps), b"no workbook"), bo.Refusal("not_xlsx"))


class RealEditTests(unittest.TestCase):
    """The faults of the replayed check, on workbooks of the real library: (bytes, answer) of an edit, less the
    file. In-body branch, never a skip: without openpyxl the one plain refusal is asserted instead."""

    @staticmethod
    def book(fill):
        import openpyxl
        wb, out = openpyxl.Workbook(), io.BytesIO()
        wb.active.title = "S"
        fill(wb.active)
        wb.save(out)
        return out.getvalue()

    def absent(self):
        if type(studio_xlsx.render_xlsx({"sheets": [{"name": "S", "rows": [["a"]]}]})) is bytes:
            return False
        self.assertEqual(bo._derive(editable_bytes(), json.dumps([self.put("A1", 1)])),
                         (bo.Refusal("studio_unavailable"), None))
        return True

    @staticmethod
    def put(cell, value):
        return {"op": "set_cell", "sheet": "S", "cell": cell, "value": value}

    @staticmethod
    def add(*rows):
        return {"op": "append_rows", "sheet": "S", "rows": [list(row) for row in rows]}

    def run_steps(self, fill, *steps):
        """The cells of the copy, after its check said "verified"."""
        self.source, self.text = self.book(fill), json.dumps(steps)
        self.made, self.landed = bo._derive(self.source, self.text)
        self.assertIs(type(self.made), bytes)
        self.assertEqual(bo._check_edit(self.source, self.text, self.made, self.landed), "verified")
        return studio_xlsx.read_cells(self.made)["S"]

    def test_neg_a_number_a_float_would_round_is_refused(self):  # PK4XLSX1FIX F4
        if self.absent():
            return
        source, step = self.book(lambda ws: ws.append(["x"])), json.dumps([self.put("B1", 0)])
        self.assertIn('"value": 0}', step)
        for literal in ("9007199254740993.0", "-9007199254740993.0", "9007199254740993e0", "9.007199254740993E15",
                        "900719925474099.30e1", "0.1000000000000000055", "1e-400", "1e400", "1e-" + "9" * 5000):
            with self.subTest(literal=literal[:24]):
                self.assertEqual(bo._derive(source, step.replace("0}", literal + "}")), (bo.Refusal("bad_input"), None))
        rows = json.dumps([self.add([0])]).replace("[[0]]", "[[9007199254740993.0]]")
        self.assertIn("9007199254740993.0", rows)
        self.assertEqual(bo._derive(source, rows), (bo.Refusal("bad_input"), None))
        for literal in ("9007199254740992.0", "0.30000000000000004", "65536.01", "100.00", "1E+2", "1.0e-05", "-0.0", "0e-400"):
            with self.subTest(literal=literal):
                text = step.replace("0}", literal + "}")
                made, landed = bo._derive(source, text)
                self.assertIs(type(made), bytes)
                self.assertEqual(bo._check_edit(source, text, made, landed), "verified")
                self.assertEqual(studio_xlsx.read_cells(made)["S"][1, 2], ("number", float(literal)))

    def test_append_after_an_empty_text_is_verified(self):
        if self.absent():
            return
        found = self.run_steps(lambda ws: ws.append(["x"]), self.put("A2", ""), self.add(["tail"]), self.put("A2", "mid"))
        self.assertEqual(found, {(1, 1): ("text", "x"), (2, 1): ("text", "mid"), (3, 1): ("text", "tail")})

    def test_a_text_of_spaces_is_verified_with_each_writer(self):
        """openpyxl writes with lxml where that is installed, else with etree; the two hold such a text otherwise."""
        if self.absent():
            return
        from openpyxl.cell import _writer as cells
        from openpyxl.worksheet import _writer as sheets
        for name, write in (("installed", sheets.write_cell), ("etree", cells.etree_write_cell), ("lxml", cells.lxml_write_cell)):
            with self.subTest(writer=name), mock.patch.object(sheets, "write_cell", write):
                found = self.run_steps(lambda ws: ws.append(["x"]), self.put("B1", " "), self.put("C1", "\n\t"),
                                       self.put("D1", " \xa0 "), self.add([" "]), self.add(["tail"]))
                if name != "installed":
                    whole = {(1, 2): ("text", " "), (1, 3): ("text", "\n\t"), (2, 1): ("text", " ")}
                    self.assertEqual(found, {(1, 1): ("text", "x"), (3, 1): ("text", "tail"), **(
                        {(1, 4): ("text", " \xa0 "), **whole} if name == "lxml" else {(1, 4): ("text", "\xa0")})})

    def test_append_below_a_merged_range_is_verified(self):
        if self.absent():
            return

        def fill(ws):
            ws["A1"] = "x"
            ws.merge_cells("C1:C3")
        found = self.run_steps(fill, self.add(["tail"]), self.put("A2", "mid"))
        self.assertEqual(found, {(1, 1): ("text", "x"), (2, 1): ("text", "mid"), (4, 1): ("text", "tail")})

    def test_appended_dates_are_verified(self):
        if self.absent():
            return

        def fill(ws):
            ws["A1"] = "x"
            ws.merge_cells("C1:C3")
            ws["A4"].number_format = "yyyy-mm-dd"
        found = self.run_steps(fill, self.add([45000]), self.add([45001.5]))
        self.assertEqual(found, {(1, 1): ("text", "x"), (4, 1): ("date", 45000.0), (5, 1): ("number", 45001.5)})

    def test_a_source_that_was_not_changed_is_a_mismatch(self):
        if self.absent():
            return
        found = self.run_steps(lambda ws: ws.append([date(2026, 1, 20), 5]), self.put("A1", "2026-01-20"))
        self.assertEqual(found, {(1, 1): ("text", "2026-01-20"), (1, 2): ("number", 5.0)})
        self.assertEqual(bo._check_edit(self.source, self.text, self.source, self.landed), bo.Refusal("check_mismatch"))

    def test_a_row_of_the_source_that_moved_is_a_mismatch(self):
        if self.absent():
            return
        self.run_steps(lambda ws: [ws.append([v]) for v in "ab"], self.add(["new"]))
        moved = self.book(lambda ws: [ws.append([v]) for v in ("a", None, "b", "new")])
        self.assertEqual(bo._check_edit(self.source, self.text, moved, self.landed), bo.Refusal("check_mismatch"))

    def test_a_mixed_sheet_is_verified(self):
        if self.absent():
            return

        def fill(ws):
            for n in range(40):
                ws.append(["n%d" % n, n, n * 0.1, date(2026, 1, 1) + timedelta(n), "=B1*2", True])
        self.run_steps(fill, self.add(["q", 1e15, 0.1 + 0.2, None, False], [None], [""]), self.put("AA50", "far"),
                       self.add(["z"]), self.put("D3", 46000), self.put("E5", None), self.put("A2", "a_x000D_b\r\nc"),
                       {"op": "add_sheet", "name": "N"}, {"op": "append_rows", "sheet": "N", "rows": [[None], [None, 1.1]]})

    def test_integer_above_2_53_that_differs_is_refused(self):  # PK4XLSX1
        """2**53 + 1 is no float: a copy with the float beside it holds another number."""
        if self.absent():
            return
        big = 2 ** 53 + 1

        def exact(data):  # the library writes 16 digits, Excel all of them
            out = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(data)) as old, zipfile.ZipFile(out, "w") as new:
                for name in old.namelist():
                    new.writestr(name, old.read(name).replace(b"<v>%d</v>" % (big - 1), b"<v>%d</v>" % big))
            return out.getvalue()
        source = exact(self.book(lambda ws: ws.append([big])))
        with mock.patch.object(self, "book", return_value=source):
            found = self.run_steps(None, self.put("B1", 5))
        self.assertEqual(found, {(1, 1): ("number", big), (1, 2): ("number", 5.0)})
        for other in (big - 1, big + 1):
            with self.subTest(other=other):
                near = self.book(lambda ws: ws.append([other, 5]))
                self.assertEqual(bo._check_edit(self.source, self.text, near, self.landed), bo.Refusal("check_mismatch"))

    def test_too_many_cells_are_refused(self):
        """A copy too large to compare is never called verified."""
        if self.absent():
            return
        self.run_steps(lambda ws: ws.append([1, 2, 3]), self.put("B1", 5))
        with mock.patch.object(studio_xlsx, "MAX_TOTAL_CELLS", 2):
            self.assertEqual(bo._check_edit(self.source, self.text, self.made, self.landed), "unverified:too_large")

    def test_formula_with_other_format_is_refused(self):
        if self.absent():
            return

        def fill(code, *more):
            def write(ws):
                ws.append(["=B1+1", *more])
                ws["A1"].number_format = code
            return write
        for code, other in (("0.00", "yyyy-mm-dd"), ("0.00", "0%"), ("General", "0.00"), ("0.00", "General")):
            with self.subTest(code=code, other=other):
                self.run_steps(fill(code), self.put("B1", 5))
                self.assertEqual(bo._check_edit(self.source, self.text, self.book(fill(other, 5)), self.landed),
                                 bo.Refusal("check_mismatch"))

    def test_formula_in_the_other_date_system_is_refused(self):
        """A formula may give a day too: in the other date system it is another one."""
        if self.absent():
            return
        import openpyxl
        from openpyxl.utils.datetime import CALENDAR_MAC_1904

        def fill(ws):
            ws["A1"] = "=B1+1"
            ws["A1"].number_format = "yyyy-mm-dd"
        self.run_steps(fill, self.put("B1", 5))
        wb, out = openpyxl.load_workbook(io.BytesIO(self.made)), io.BytesIO()
        wb.epoch = CALENDAR_MAC_1904
        wb.save(out)
        self.assertEqual(studio_xlsx.read_cells(out.getvalue()), studio_xlsx.read_cells(self.made))
        self.assertEqual(bo._check_edit(self.source, self.text, out.getvalue(), self.landed), bo.Refusal("check_mismatch"))

    def test_65536_01_is_accepted(self):
        """The copy holds what was asked, not its 16 digits; the noise of a sum is part of the number."""
        if self.absent():
            return
        found = self.run_steps(lambda ws: ws.append([65536.01, "x"]), self.put("B1", 65536.01), self.put("C1", 0.1 + 0.2))
        self.assertEqual(found, {(1, 1): ("number", 65536.01), (1, 2): ("number", 65536.01), (1, 3): ("number", 0.1 + 0.2)})
        near = self.book(lambda ws: ws.append([65536.01, 65536.01, 0.3]))
        self.assertEqual(bo._check_edit(self.source, self.text, near, self.landed), bo.Refusal("check_mismatch"))

    def test_clear_then_set_keeps_date_format(self):
        if self.absent():
            return
        found = self.run_steps(lambda ws: ws.append([date(2026, 1, 20), 5]), self.put("A1", None), self.put("A1", 46000))
        self.assertEqual(found, {(1, 1): ("date", 46000.0), (1, 2): ("number", 5.0)})
        lost = self.book(lambda ws: ws.append([46000, 5]))  # the format went with the value, and the landing says so too
        landed = tuple(replace(one, kind="number") if one.kind == "date" else one for one in self.landed)
        self.assertNotEqual(landed, self.landed)
        self.assertEqual(bo._check_edit(self.source, self.text, lost, landed), bo.Refusal("check_mismatch"))


class SheetTextTests(unittest.TestCase):
    """XLSXFROM1: what the brain may see of a workbook."""

    def text(self, book, screen=lambda text: (True, "")):
        seen = []

        def gate(text):
            seen.append(text)
            return screen(text)
        load = mock.Mock(side_effect=book) if isinstance(book, Exception) else mock.Mock(return_value=book)
        with mock.patch.object(studio_xlsx, "load_xlsx", load), mock.patch.object(dora_screen, "screen", gate):
            return bo.sheet_text(b"PK"), seen

    @staticmethod
    def book(*rows, name="S"):
        return {"sheets": [{"name": name, "rows": list(rows)}]}

    def test_a_hit_of_the_outbound_gate_is_not_read(self):
        for verdict in ((False, "name"), (None, ""), ("yes", "")):  # only a plain True lets it through
            with self.subTest(verdict=verdict):
                self.assertEqual(self.text(self.book(["x"]), lambda text, v=verdict: v)[0], bo.Refusal("dora"))
        late = self.book(["x" * 100000], ["LAST"])  # past every cut
        self.assertEqual(self.text(late, lambda text: ("LAST" not in text, "")), (bo.Refusal("dora"), mock.ANY))

    def test_bytes_that_are_no_workbook_are_refused_before_the_gate(self):
        for reason, code in (("load_failed", "load_failed"), ("macro", "not_editable"),
                             (studio_xlsx.studio_deps.STUDIO_MISSING, "studio_unavailable")):
            with self.subTest(reason=reason):
                self.assertEqual(self.text(SimpleNamespace(reason=reason)), (bo.Refusal(code), []))

    def test_an_error_is_a_code_without_its_text(self):
        def broken(_text):
            raise RuntimeError("SECRET")
        self.assertEqual(self.text(RuntimeError("SECRET"))[0], bo.Refusal("sheet_failed"))
        self.assertEqual(self.text(self.book(["x"]), broken)[0], bo.Refusal("sheet_failed"))

    def test_the_form_of_the_text(self):
        got, seen = self.text(self.book(["a", None, True, False, 2.5], [None, ""], [None, "b"]))
        self.assertEqual(got, "sheet: S\n1\ta\t\tTRUE\tFALSE\t2.5\n3\t\tb")
        # the gate sees what the brain sees, less the row numbers that are no text of the workbook
        self.assertEqual(seen, ["\nrow\n".join(
            ("S", "a\t\tTRUE\tFALSE\t2.5", "a", "TRUE", "FALSE", "2.5", "\tb", "b", "S\na\t\tTRUE\tFALSE\tq.q\n\tb"))])

    def shipped(self, *rows, name="S"):
        """sheet_text of these rows behind the real gate with the shipped deny list."""
        with mock.patch.object(studio_xlsx, "load_xlsx", return_value=self.book(*rows, name=name)):
            return bo.sheet_text(b"PK")

    def test_a_long_dated_sheet_passes_the_shipped_shapes(self):
        days = [date(2026, 1, 1) + timedelta(n) for n in range(100)]
        forms = {"iso": str, "moment": "{} 00:00:00".format, "dotted": "{:%d.%m.%Y}".format, "date": lambda day: day}
        for form, cell in forms.items():
            for size in (19, 20, 100):
                with self.subTest(form=form, size=size):
                    got = self.shipped(["tarih", "not"], *([cell(day), "market"] for day in days[:size]))
                    self.assertIsInstance(got, str)
                    lines = got.split("\n")  # the brain still gets every row number
                    self.assertEqual([line.split("\t")[0] for line in lines[1:]], [str(n + 1) for n in range(size + 1)])

    def test_a_row_number_makes_no_phone_number(self):
        for column in (lambda n: n, lambda n: 1000 + n, lambda n: 202600 + n):
            rows = [[column(n), "market"] for n in range(90)]
            with self.subTest(first=rows[0][0]):
                self.assertIsInstance(self.shipped(*rows), str)

    def test_a_phone_number_in_the_cells_is_still_refused(self):
        head, mid, tail = "05" + "55", "000", "11" + "22"  # made up
        whole = head + mid + tail
        filler = [["market", "not"]] * 24
        cases = {"one cell": [["x", whole]], "spaced": [["x", f"{head} {mid} {tail}"]],
                 "a number": [["x", int(whole)]], "country code": [["x", "+90 " + whole[1:]]],
                 "two cells": [["x", head, mid + tail]], "three cells": [["x", head, mid, tail]],
                 "over an empty cell": [["x", head, None, mid + tail]], "column A": [[whole, "x"]],
                 "stored break": [[head + "_x000A_" + mid + tail]]}
        for case, rows in cases.items():
            for before in ([], filler):  # also where the row number has two digits
                with self.subTest(case=case, before=len(before)):
                    self.assertEqual(self.shipped(*before, *rows), bo.Refusal("dora"))
        self.assertEqual(self.shipped(["x"], name="tel " + whole), bo.Refusal("dora"))

    def test_digits_of_two_rows_never_join(self):
        """A phone number written over rows is not looked for: a year above a count would read as one as well."""
        head, mid, tail = "05" + "55", "000", "11" + "22"  # made up
        for rows in ([["x", head], [mid + tail, "x"]], [[head], [mid], [tail]], [["x", head], [None], [mid + tail]]):
            with self.subTest(rows=len(rows)):
                self.assertIsInstance(self.shipped(*rows), str)
                self.assertEqual(self.shipped(*rows, ["x", head, mid + tail]), bo.Refusal("dora"))
        self.assertIsInstance(self.shipped([mid + tail], name="n" + head), str)  # nor the name of the sheet

    def test_a_year_and_a_count_are_no_dora_hit(self):
        for rows in ([[2024, 20], [2025, 31]], [[2024, 120], [2025, 131], [2026, 207]],
                     [[n % 12 + 2014, 100 + n * 7] for n in range(40)], [[2024], [120], [2025], [131]]):
            with self.subTest(rows=len(rows)):
                self.assertIsInstance(self.shipped(["yıl", "adet"], *rows), str)

    def test_a_number_beside_a_date_is_no_dora_hit(self):
        day = date(2026, 1, 20)
        for rows in ([[20, day, "market"]], [[n, day, "market"] for n in range(1, 29)], [[day, 1250.5]],
                     [["market", day, 48]], [[20, "20.01.2026", 48]], [[20, "2026-01-20", 48]], [[day, day, 48]]):
            with self.subTest(rows=len(rows), first=rows[0]):
                self.assertIsInstance(self.shipped(*rows), str)

    def test_neg_an_id_over_two_cells_is_refused(self):
        """Every shipped digit shape, in one cell, cut at every place over two cells of a row, a date before,
        between and after: what the gate refuses in the row alone is refused in the sheet. All made up."""
        shapes = ("1234567" + "8950", "123 456 78" + " 950", "12345 678" + " 950",
                  "TR33 0006 1005 1978" + " 6457 8413 26", "TR3300061005" + "19786457841326", "0555 000" + " 11 22",
                  "0555000" + "1122", "+90 555 000" + " 11 22", "555000" + "1122", "0212 000" + " 11 22", "444 0" + " 111")
        day, refused = date(2026, 1, 20), 0
        for shape in shapes:
            rows = [[shape]] + [[shape[:n], shape[n:]] for n in range(1, len(shape))]
            rows += [[int(a), int(b)] for a, b in (r for r in rows[1:]) if a.isdigit() and b.isdigit()]
            self.assertFalse(dora_screen.screen(shape)[0], len(shape))
            for row in rows:
                if dora_screen.screen("\t".join(map(str, row)))[0]:
                    continue  # the gate does not know this cut as an identifier
                refused += 1
                sheets = [row, ["x", *row, "x"], [day, *row], [*row, day], [row[0], day, *row[1:]],
                          [row[0], "20.01.2026", *row[1:]], [row[0], None, *row[1:]]]
                for sheet in sheets:
                    with self.subTest(cells=len(row), cut=len(str(row[0])), shape=shapes.index(shape),
                                      form=sheets.index(sheet)):
                        self.assertEqual(self.shipped(["ad", "no"], sheet, ["y", 5]), bo.Refusal("dora"))
        self.assertGreater(refused, 100)

    def test_a_date_with_more_in_its_cell_is_no_date_cell(self):
        """Only a cell that is a date and nothing else stands apart."""
        head, tail = "05" + "55", "00" + "11" + "22"
        for first in ("20.01.2026 " + head, head + " 20.01.2026", "2026-01-20" + head, "20.01.1826", "2026-1-20"):
            row = [first, tail]
            if dora_screen.screen("\t".join(row))[0]:
                continue
            with self.subTest(first=len(first)):
                self.assertEqual(self.shipped(row), bo.Refusal("dora"))

    def test_a_denied_name_split_over_rows_is_refused(self):
        deny = (1, [], [("zeynepkurgu", False, False)])
        with mock.patch.object(dora_screen, "load_deny", return_value=deny):
            for rows in ([["Zeynep Kurgu"]], [["Zeynep", "Kurgu"]], [["x", "Zeynep"], ["Kurgu", "x"]]):
                with self.subTest(rows=rows):
                    self.assertEqual(self.shipped(*rows), bo.Refusal("dora"))
            self.assertEqual(self.shipped(["Zeynep"], ["x"]), "sheet: S\n1\tZeynep\n2\tx")

    def test_a_cell_cannot_break_its_line_or_hide_a_character(self):
        got, _ = self.text(self.book(["a\nb\r\tc", "Do_x0072_a", "x_x000A_y", "s\ud800e", "u\u2028v"], name="N\nM"))
        self.assertEqual(got, "sheet: N M\n1\ta b  c\tDora\tx y\ts e\tu v")
        got.encode("utf-8")


class StaticTests(unittest.TestCase):
    def test_no_delete_move_run_or_network(self):
        banned = {"remove", "unlink", "rename", "renames", "rmtree", "rmdir", "removedirs", "startfile",
                  "subprocess", "system", "popen", "shutil", "socket", "urllib", "http", "requests"}
        seen = set()
        for node in ast.walk(ast.parse(SOURCE)):
            if isinstance(node, ast.Attribute):
                seen.add(node.attr)
            elif isinstance(node, ast.Name):
                seen.add(node.id)
            elif isinstance(node, ast.Import):
                seen.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                seen.add((node.module or "").split(".")[0])
        self.assertEqual(seen & banned, set())

    def test_only_stdlib_and_the_three_producers_imported_lazily(self):
        tree = ast.parse(SOURCE)
        top = {a.name for n in tree.body if isinstance(n, ast.Import) for a in n.names}
        top |= {n.module for n in tree.body if isinstance(n, ast.ImportFrom)}
        self.assertEqual(top, {"__future__", "json", "os", "re", "uuid", "dataclasses"})
        nested = [(f.name, getattr(n, "module", None), sorted(a.name for a in n.names))
                  for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                  for n in ast.walk(f) if isinstance(n, (ast.Import, ast.ImportFrom))]
        self.assertEqual(nested, [("_produce", "jarvis", ["studio_docx", "studio_pptx", "studio_xlsx"]),
                                  ("_pdf", "jarvis", ["studio_gui", "studio_pdf"]),  # OFFICEOUT1, and the 5 below
                                  ("_guarded", "jarvis", ["dora_screen"]),  # PPTXWIRE1FIX F1
                                  ("_check", "jarvis", ["studio_xlsx", "xlsx_verify"]),  # XLSXCHECK1
                                  ("_check_pdf", "jarvis", ["pdf_read", "pdf_verify"]),
                                  ("_check_text", "jarvis", ["docx_read", "pptx_read"]),
                                  ("_open", None, ["io"]),
                                  ("_open", "pptx", ["Presentation"]),
                                  ("_open", "docx", ["Document"]),
                                  ("_derive", "jarvis", ["studio_xlsx"]),  # XLSXFROM1, and all below
                                  ("_check_edit", "jarvis", ["studio_xlsx", "xlsx_verify"]),
                                  ("sheet_text", "jarvis", ["dora_screen", "studio_xlsx"])])
        for word in ("brain" + "_fs", "brain" + "_tools", "talk" + "_card", "environ", "getenv"):
            self.assertNotIn(word, SOURCE)

    def test_module_import_pulls_no_studio_or_third_party_module(self):
        probe = ("import sys, jarvis\nbefore = set(sys.modules)\nimport jarvis.brain_out\n"
                 "print('\\n'.join(sorted(set(sys.modules) - before)))")
        out = subprocess.run([sys.executable, "-c", probe], cwd=REPO, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr[-300:])
        new = set(out.stdout.split())
        self.assertIn("jarvis.brain_out", new)
        extra = sorted(m for m in new - {"jarvis.brain_out"} if m.split(".")[0] not in sys.stdlib_module_names)
        self.assertEqual(extra, [])

    def test_public_functions_never_raise(self):
        self.assertEqual(bo.name_refusal(object(), object()), bo.Refusal("bad_kind"))
        self.assertEqual(bo.root_refusal(object(), object()), bo.Refusal("bad_root"))
        for data in (None, 5, "PK", b"", b"PK", [], object()):  # XLSXFROM1
            with self.subTest(data=data):
                self.assertIsInstance(bo.sheet_text(data), bo.Refusal)
        folder = bo.OutputFolder("")
        for source in (5, "PK", b"PK", object()):
            for text in (None, 5, "", "[]", "{}", "[1]"):
                with self.subTest(source=source, text=text):
                    self.assertIsInstance(folder.write("a.xlsx", ".xlsx", text, source), bo.Refusal)


if __name__ == "__main__":
    unittest.main()
