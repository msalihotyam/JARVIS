"""BRAINOUT1: the output folder writes one new text file, never overwrites, never leaves its root."""

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_out as bo
from jarvis import studio_xlsx, xlsx_verify
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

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


class CapTests(Case):
    def test_default_caps(self):
        self.assertEqual((bo.MAX_TEXT_BYTES, bo.MAX_WRITES, bo.MAX_TOTAL_BYTES, bo.MAX_NAME),
                         (2 * 1024 * 1024, 10, 20 * 1024 * 1024, 100))
        self.assertEqual(bo.KINDS, (".csv", ".md", ".html", ".svg", ".docx", ".xlsx"))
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

    def test_docx_never_says_verified(self):
        folder = self.folder()
        self.assertEqual(folder.state, "")
        self.assertEqual(self.make(self.READ, folder=folder), ("a.xlsx", "verified"))
        with mock.patch.dict(bo._PRODUCERS, {".docx": lambda value: self.DATA}), \
                mock.patch.object(studio_xlsx, "load_xlsx", side_effect=AssertionError):
            self.assertEqual((folder.write("a.docx", ".docx", "{}"), folder.state), ("a.docx", ""))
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
        rows = [["ad", "sayı", None], ["Ömer <&> \"q\"", 5, 2.5], [True, -1e-7, 0.1], ["", None, "a\nb"], ["007", " x ", 10**12]]
        folder = self.folder()
        got = folder.write("g.xlsx", ".xlsx", json.dumps({"sheets": [
            {"name": "Gider", "header": True, "rows": rows}, {"name": "Boş", "rows": []}]}))
        if got == bo.Refusal("studio_unavailable"):
            self.assertEqual((self.files(), folder.state), ([], ""))
        else:
            self.assertEqual((got, folder.state), ("g.xlsx", "verified"))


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

    def test_only_stdlib_and_the_two_producers_imported_lazily(self):
        tree = ast.parse(SOURCE)
        top = {a.name for n in tree.body if isinstance(n, ast.Import) for a in n.names}
        top |= {n.module for n in tree.body if isinstance(n, ast.ImportFrom)}
        self.assertEqual(top, {"__future__", "json", "os", "re", "uuid", "dataclasses"})
        nested = [(f.name, getattr(n, "module", None), sorted(a.name for a in n.names))
                  for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                  for n in ast.walk(f) if isinstance(n, (ast.Import, ast.ImportFrom))]
        self.assertEqual(nested, [("_produce", "jarvis", ["studio_docx", "studio_xlsx"]),
                                  ("_check", "jarvis", ["studio_xlsx", "xlsx_verify"])])  # XLSXCHECK1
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


if __name__ == "__main__":
    unittest.main()
