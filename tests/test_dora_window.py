"""CUSEDORA1: the fail-closed Dora window / process / path classifier."""
from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import dora_window as dw
from jarvis.dora_window import MAX_FIELD, MAX_LIST_BYTES, Refused, is_dora, load_terms
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

CLEAN = ("Belge1 - Word", "winword.exe", r"C:\Users\salih\Documents\plan.docx")


class TestBuiltin(unittest.TestCase):
    def test_clean_window_is_not_dora(self):
        self.assertIs(is_dora(*CLEAN), False)
        self.assertIs(is_dora("", "", ""), False)

    def test_builtin_caught_in_each_field(self):
        for i in range(3):
            fields = list(CLEAN)
            fields[i] = fields[i] + " dora"
            with self.subTest(field=i):
                self.assertIs(is_dora(*fields), True)

    def test_separation_table(self):
        table = (  # (title, process, path) -> Dora?
            ("Dora - Notlar", "notepad.exe", r"C:\Windows\notepad.exe", True),
            ("Adsız", "DoraClient.exe", r"C:\Program Files\X\x.exe", True),
            ("Belge", "winword.exe", r"C:\Users\salih\Dora\plan.docx", True),
            ("Belge", "explorer.exe", r"D:\Work\dora_notes\a.txt", True),
            ("Gelen kutusu - DORA", "outlook.exe", r"C:\Program Files\Outlook.exe", True),
            ("Hesap Makinesi", "calc.exe", r"C:\Windows\System32\calc.exe", False),
            ("Andorra haritası", "msedge.exe", r"C:\Program Files\Edge\msedge.exe", False),
            ("Door app", "door.exe", r"C:\Apps\door.exe", False),
        )
        for title, proc, path, want in table:
            with self.subTest(title=title, proc=proc, path=path):
                self.assertIs(is_dora(title, proc, path), want)


class TestFolding(unittest.TestCase):
    def test_case_and_disguise_folding(self):
        for title in ("DORA", "DoRa", "D.O.R.A", "d0ra", "do\u200bra", "Dor\u0430",
                      "ᴅora", "Ｄｏｒａ", "D o r a"):
            with self.subTest(title=title):
                self.assertIs(is_dora(title, "app.exe", r"C:\a.exe"), True)

    def test_turkish_dotted_and_dotless_i(self):
        for title in ("ŞİRKET RAPORU", "SIRKET raporu", "şırket", "Şi\u0307rket", "sirket"):
            with self.subTest(title=title):
                self.assertIs(is_dora(title, "app.exe", r"C:\a.exe", ("şirket",)), True)
        for term in ("ŞIRKET", "şırket", "Şİrket"):
            with self.subTest(term=term):
                self.assertIs(is_dora("sirket notu", "a.exe", r"C:\a.exe", [term]), True)

    def test_term_and_field_fold_alike_whatever_surrounds_them(self):
        rows = (  # (term, title): digit / hex runs fold the same glued or separated
            ("10050123", "musteri10050123.xlsx"), ("10050123", "musteri 10050123"),
            ("TR10050123", "TR 10050123"), ("TR10050123", "iban TR10050123 x"),
            ("a7eb1f0c", "build a7eb1f0cz"), ("a7eb1f0c", "build a7eb1f0c"),
            ("5551234", "tel:05551234567"),
        )
        for term, title in rows:
            with self.subTest(term=term, title=title):
                self.assertIs(is_dora(title, "a.exe", r"C:\a.exe", (term,)), True)
        self.assertIs(is_dora("musteri 10050124", "a.exe", r"C:\a.exe", ("10050123",)), False)

    def test_hex_run_cannot_hide_the_builtin(self):
        for title in ("aaaaad0 ra", "abcdef0d0ra", "c0ffee d0ra", "x-deadbeefd0ra"):
            with self.subTest(title=title):
                self.assertIs(is_dora(title, "a.exe", r"C:\a.exe"), True)

    def test_blank_letters_and_lookalikes(self):
        for title in ("do\u3164ra", "do\uffa0ra", "do\u115fra", "do\u1160ra", "dor\u0251"):
            with self.subTest(title=repr(title)):
                self.assertIs(is_dora(title, "a.exe", r"C:\a.exe"), True)
        for term, field in (("salih", "SaIih"), ("SaIih", "salih"), ("salih", "sa1ih"),
                            ("murat", "rnurat"), ("rnurat", "Murat"), ("kadir", "kadirnet"),
                            ("kadir", "x kadir")):
            with self.subTest(term=term, field=field):
                self.assertIs(is_dora(field, "a.exe", r"C:\a.exe", (term,)), True)
        for term, field in (("murat", "nurat"), ("kadir", "kadin"), ("salih", "satih")):
            with self.subTest(term=term, field=field):
                self.assertIs(is_dora(field, "a.exe", r"C:\a.exe", (term,)), False)

    def test_rn_for_m_at_any_position_of_the_term(self):
        hits = (("mimar", "rnimarnot"), ("mimar", "rnimar"), ("mimar", "rnirnar"),
                ("mimar", "mirnarnot"), ("mimar", "xrnimarn"), ("mimar", "RNIMARNOT"),
                ("mimar", "rn-i-m-a-rn-ot"), ("mimar", "rnimarnın"), ("murat", "rrnurat"),
                ("kamal", "karnalnot"), ("kornet", "komet"), ("komet", "kornet"),
                ("kornet", "kornetnot"), ("rnimar", "mimarnot"), ("mm", "rnrn"),
                ("kadir", "kadirnet"))
        for term, field in hits:
            with self.subTest(term=term, field=field):
                self.assertIs(is_dora(field, "a.exe", r"C:\a.exe", (term,)), True)
        for term, field in (("mimar", "nimarnot"), ("mimar", "rimarnot"), ("mimar", "rnmar"),
                            ("kornet", "konet"), ("mimar", "rn imr")):
            with self.subTest(term=term, field=field):
                self.assertIs(is_dora(field, "a.exe", r"C:\a.exe", (term,)), False)

    def test_terms_are_snapshotted_before_folding(self):
        terms, real, calls = ["aaa", "kartal"], dw._fold, []

        def fold(text):  # another thread deletes the first term mid-loop
            if not calls:
                del terms[0]
            calls.append(text)
            return real(text)
        with mock.patch.object(dw, "_fold", side_effect=fold):
            self.assertIs(is_dora("Kartal", "a.exe", r"C:\a.exe", terms), True)


class TestExtraTerms(unittest.TestCase):
    def test_extra_terms_only_add(self):
        self.assertIs(is_dora("Proje Kartal", "a.exe", r"C:\a.exe"), False)
        self.assertIs(is_dora("Proje Kartal", "a.exe", r"C:\a.exe", ("kartal",)), True)
        for extra in ((), [], ("kartal",), ["kartal", "atlas"]):
            with self.subTest(extra=extra):
                self.assertIs(is_dora("dora", "a.exe", r"C:\a.exe", extra), True)

    def test_malformed_extra_terms_mean_dora(self):
        bad = (None, "dora", "kartal", {"kartal"}, ("",), ("   ",), ("---",), ("ok", 5),
               ("ok", None), ("x" * (MAX_FIELD + 1),), Refused("decode"), b"kartal", 1)
        each(self, bad, lambda e: self.assertIs(is_dora(*CLEAN, e), True))

    def test_term_at_the_cap_is_accepted(self):
        self.assertIs(is_dora(*CLEAN, ("q" * MAX_FIELD,)), False)


class TestFailClosed(unittest.TestCase):
    def test_none_and_non_str_fields_mean_dora(self):
        values = (None, b"title", bytearray(b"x"), Path("C:/a"), ["a"]) + tuple(
            v for v in HOSTILE_NUMBERS if type(v) is not str)
        for i in range(3):
            def check(v, i=i):
                fields = list(CLEAN)
                fields[i] = v
                self.assertIs(is_dora(*fields), True)
            each(self, values, check)

    def test_field_length_cap(self):
        for i in range(3):
            fields = list(CLEAN)
            fields[i] = "a" * MAX_FIELD
            self.assertIs(is_dora(*fields), False)
            fields[i] = "a" * (MAX_FIELD + 1)
            with self.subTest(field=i):
                self.assertIs(is_dora(*fields), True)

    def test_hostile_text_never_raises(self):
        each(self, HOSTILE_TEXT + HOSTILE_PATH_PARTS,
             lambda v: self.assertIn(is_dora(v, v, v), (True, False)))
        each(self, HOSTILE_NUMBERS, lambda v: self.assertIsInstance(load_terms(v), Refused))
        with tempfile.TemporaryDirectory() as tmp:  # hostile names stat'ed under a temp dir
            each(self, HOSTILE_TEXT + HOSTILE_PATH_PARTS, lambda v: self.assertIsInstance(
                load_terms(os.path.join(tmp, v)), (tuple, Refused)))

    def test_internal_error_means_dora(self):
        with mock.patch.object(dw, "_fold", side_effect=RuntimeError("boom")):
            self.assertIs(is_dora(*CLEAN), True)

    def test_is_dora_opens_nothing(self):
        with mock.patch("builtins.open", side_effect=AssertionError("opened")), \
                mock.patch.object(os, "stat", side_effect=AssertionError("stat")):
            self.assertIs(is_dora(*CLEAN, ("kartal",)), False)


class TestLoadTerms(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _file(self, data: bytes) -> Path:
        p = self.dir / "terms.txt"
        p.write_bytes(data)
        return p

    def test_reads_terms_one_per_line(self):
        p = self._file("kartal\r\n\n  Şirket X \nATLAS\n".encode("utf-8"))
        self.assertEqual(load_terms(p), ("kartal", "Şirket X", "ATLAS"))
        self.assertEqual(load_terms(str(p)), ("kartal", "Şirket X", "ATLAS"))
        self.assertEqual(load_terms(self._file(b"")), ())

    def test_loaded_terms_feed_is_dora_and_keep_builtin(self):
        terms = load_terms(self._file(b"kartal\n"))
        self.assertIs(is_dora("KARTAL rapor", "a.exe", r"C:\a.exe", terms), True)
        self.assertIs(is_dora("dora", "a.exe", r"C:\a.exe", terms), True)
        self.assertIs(is_dora(*CLEAN, terms), False)

    def test_list_at_cap_is_read_and_over_cap_refused(self):
        p = self._file(b"kartal\n")
        os.truncate(p, MAX_LIST_BYTES)  # NUL padding: refused for bytes, not size
        self.assertEqual(load_terms(p), Refused("bytes"))
        p.write_bytes(b"k" * 1000 + b"\n" + b"a\n" * 32267 + b"b")
        self.assertEqual(p.stat().st_size, MAX_LIST_BYTES)
        self.assertIsInstance(load_terms(p), tuple)
        os.truncate(p, MAX_LIST_BYTES + 1)
        self.assertEqual(load_terms(p), Refused("oversize"))

    def test_undecodable_list_refused(self):
        self.assertEqual(load_terms(self._file(b"kartal\n\xff\xfe\n")), Refused("decode"))

    def test_control_bytes_refused(self):
        for data in (b"kar\x00tal\n", b"a\x1bb\n", b"a\x7f\x00"):
            with self.subTest(data=data):
                self.assertEqual(load_terms(self._file(data)), Refused("bytes"))
        self.assertEqual(load_terms(self._file(b"a\tb\n")), ("a\tb",))

    def test_malformed_term_refused(self):
        for data in (b"kartal\n---\n", ("x" * (MAX_FIELD + 1)).encode()):
            with self.subTest(data=data[:20]):
                self.assertEqual(load_terms(self._file(data)), Refused("term"))

    def test_missing_folder_and_bad_path_refused(self):
        self.assertEqual(load_terms(self.dir / "nope.txt"), Refused("unreadable"))
        self.assertEqual(load_terms(self.dir), Refused("not_file"))
        for bad in ("", "x" * (MAX_FIELD + 1), r"\\server\share\t.txt", "//server/share/t.txt",
                    r"\\?\C:\t.txt", r"\??\C:\t.txt", r"\??\UNC\host\share\t.txt",
                    "/??/C:/t.txt", r"\/host\share\t.txt", "/\\host/share/t.txt",
                    r"\\.\C:\t.txt", r"\t.txt", "t.txt", "C:t.txt", r"C:\\host\share\t.txt",
                    "C:/\\host/t.txt", "1:\\t.txt", "ÇA:\\t.txt", None, b"t.txt", 5):
            with self.subTest(bad=bad):
                self.assertEqual(load_terms(bad), Refused("path"))
        p = self._file(b"kartal\n")  # the probe: an NT prefix to a real local file
        for bad in ("\\??\\" + str(p), "\\\\?\\" + str(p), "\\\\.\\" + str(p)):
            with self.subTest(bad=bad[:8]):
                self.assertEqual(load_terms(bad), Refused("path"))
        self.assertEqual(load_terms(str(p).replace("\\", "/")), ("kartal",))

    def test_link_is_not_read(self):
        p = self._file(b"kartal\n")
        link = SimpleNamespace(st_mode=stat.S_IFLNK, st_file_attributes=0)
        with mock.patch.object(dw.os, "lstat", return_value=link), \
                mock.patch("builtins.open", side_effect=AssertionError("opened")):
            self.assertEqual(load_terms(p), Refused("not_file"))

    def test_network_drive_refused_before_any_lookup(self):
        p = self._file(b"kartal\n")
        for kind in (0, 1, 2, 4, 5, 6):  # unknown, no root, removable, remote, cd, ram disk
            with self.subTest(kind=kind), mock.patch.object(dw, "_drive_type", return_value=kind), \
                    mock.patch.object(dw.os, "lstat", side_effect=AssertionError("lstat")):
                self.assertEqual(load_terms(p), Refused("path"))
        with mock.patch.object(dw, "_drive_type", side_effect=OSError):
            self.assertEqual(load_terms(p), Refused("unreadable"))

    def test_link_or_placeholder_on_the_path_stops_the_walk(self):
        (self.dir / "a" / "b").mkdir(parents=True)
        p = self.dir / "a" / "b" / "terms.txt"
        p.write_bytes(b"kartal\n")
        for hit, attr in ((self.dir / "a", 0x400), (self.dir / "a", 0x1000), (p, 0x400),
                          (p, 0x40000), (p, 0x400000), (self.dir, 0x400 | 0x20)):
            seen, real = [], os.lstat

            def fake(q, hit=hit, attr=attr, seen=seen, real=real):
                seen.append(Path(q))
                st = real(q)
                return SimpleNamespace(st_mode=st.st_mode,
                                       st_file_attributes=attr if Path(q) == hit else 0)
            with self.subTest(hit=hit.name, attr=hex(attr)), \
                    mock.patch.object(dw.os, "lstat", side_effect=fake), \
                    mock.patch("builtins.open", side_effect=AssertionError("opened")):
                self.assertEqual(load_terms(p), Refused("not_file"))
                self.assertEqual(seen[-1], hit)  # nothing below the hit was looked up
                self.assertEqual(seen[0], Path(p.anchor))
        self.assertEqual(load_terms(p), ("kartal",))

    def test_every_line_terminator_splits_terms(self):
        for sep in ("\n", "\r\n", "\r", "\x85", "\u2028", "\u2029"):
            data = ("kartal" + sep + "atlas" + sep).encode("utf-8")
            with self.subTest(sep=repr(sep)):
                terms = load_terms(self._file(data))
                self.assertEqual(terms, ("kartal", "atlas"))
                self.assertIs(is_dora("Kartal", "a.exe", r"C:\a.exe", terms), True)
        mixed = load_terms(self._file("a1\rb1\nc1\r\nd1\u2028e1".encode("utf-8")))
        self.assertEqual(mixed, ("a1", "b1", "c1", "d1", "e1"))
        bom = load_terms(self._file("\ufeffkartal\r\natlas".encode("utf-8")))
        self.assertEqual(bom, ("kartal", "atlas"))
        self.assertEqual(load_terms(self._file("\ufeff\nkartal\n".encode("utf-8"))), ("kartal",))
        self.assertEqual(load_terms(self._file("\ufeff".encode("utf-8"))), ())
        self.assertIs(is_dora("Kartal", "a.exe", r"C:\a.exe", bom), True)
        self.assertIs(is_dora("Atlas", "a.exe", r"C:\a.exe", bom), True)

    def test_handle_that_is_not_a_regular_file_refused(self):
        p = self._file(b"kartal\n")
        fake = os.stat_result((stat.S_IFCHR, 0, 0, 0, 0, 0, 0, 0, 0, 0))
        with mock.patch.object(dw.os, "fstat", return_value=fake):
            self.assertEqual(load_terms(p), Refused("not_file"))

    def test_read_error_refused_never_raises(self):
        p = self._file(b"kartal\n")
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            self.assertEqual(load_terms(p), Refused("unreadable"))

    def test_refused_list_means_dora(self):
        refused = load_terms(self._file(b"\xff"))
        self.assertIsInstance(refused, Refused)
        self.assertIs(is_dora(*CLEAN, refused), True)


if __name__ == "__main__":
    unittest.main()
