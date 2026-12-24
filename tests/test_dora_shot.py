"""DORASHOT1: the pure "ask before a screenshot is sent?" rule."""
from __future__ import annotations

import dataclasses
import typing
import unittest
from collections import namedtuple
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import dora_shot
from jarvis.desktop import DesktopWindow
from jarvis.dora_shot import MAX_TITLE, Ask, ask_first, look
from jarvis.dora_window import MAX_FIELD, Refused, load_terms
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT

WORD = ("Belge1 - Word", "winword.exe", r"C:\Program Files\Office\winword.exe")
CALC = ("Hesap Makinesi", "calc.exe", r"C:\Windows\System32\calc.exe")
DESK = ("Program Manager", "explorer.exe", r"C:\Windows\explorer.exe")
DORA = ("Dora - Siparişler", "app.exe", r"C:\Apps\app.exe")
UNKNOWN = Ask("unknown", "")


class TestDora(unittest.TestCase):
    def test_dora_window_behind_another_asks(self):
        self.assertEqual(ask_first([WORD, CALC, DORA, DESK], ()), Ask("dora", "Dora - Siparişler"))

    def test_first_dora_window_names_the_question(self):
        other = ("DORA stok", "b.exe", r"C:\b.exe")
        self.assertEqual(ask_first((WORD, other, DORA), ()), Ask("dora", "DORA stok"))

    def test_each_field_and_an_extra_term_ask(self):
        rows = (  # (window, terms, title in the question)
            (("Adsız", "DoraClient.exe", r"C:\x.exe"), (), "Adsız"),
            (("Adsız", "x.exe", r"C:\Dora\x.exe"), (), "Adsız"),
            (("", "DoraClient.exe", ""), (), ""),
            ((None, "DoraClient.exe", None), (), ""),
            (("Kartal raporu", "x.exe", r"C:\x.exe"), ("kartal",), "Kartal raporu"),
            (("d0ra", "x.exe", r"C:\x.exe"), (), "d0ra"),
        )
        for window, terms, title in rows:
            with self.subTest(window=window):
                self.assertEqual(ask_first([WORD, window], terms), Ask("dora", title))

    def test_title_is_cut_and_clean(self):
        for raw, want in (
                ("Dora " + "x" * 200, "Dora " + "x" * 75),
                ("\x00" * 100 + "Dora", "Dora"),  # cleaned first, then cut
                ("Do\x07ra\r\nSatır\x1b[31m\x7f\x85", "DoraSatır[31m"),
                ("\u202eDora\u2066 a\u200bb\ufeff\u2028c\u2029d", "Dora abcd"),
                ("Dora\ud800 1", "Dora 1"),
                ("Dora Müşteri ğıİ", "Dora Müşteri ğıİ")):
            with self.subTest(raw=repr(raw)[:80]):
                self.assertEqual(ask_first([(raw, "a.exe", r"C:\a.exe")], ()), Ask("dora", want))
        self.assertEqual(MAX_TITLE, 80)

    def test_over_long_title_asks_and_is_cut(self):  # is_dora: too long to check is Dora
        got = ask_first([("y" * (MAX_FIELD + 1), "a.exe", r"C:\a.exe")], ())
        self.assertEqual(got, Ask("dora", "y" * MAX_TITLE))


class TestQuiet(unittest.TestCase):
    def test_clean_screen_asks_nothing(self):
        self.assertIsNone(ask_first([WORD, CALC, DESK], ()))
        self.assertIsNone(ask_first((list(WORD), CALC), ["kartal"]))
        row = namedtuple("row", "title process path")
        self.assertIsNone(ask_first([row(*WORD)], ("kartal",)))

    def test_unknown_program_does_not_ask(self):
        for window in (("Zzyx 3", "zzyx.exe", r"D:\Araçlar\zzyx.exe"), ("Zzyx 3", "", ""),
                       ("Zzyx 3", None, None)):  # None: an elevated process hides its path
            with self.subTest(window=window):
                self.assertIsNone(ask_first([WORD, window], ()))

    def test_empty_title_does_not_ask(self):
        for title in ("", " ", "\u200b", None):
            with self.subTest(title=repr(title)):
                self.assertIsNone(ask_first([(title, "x.exe", r"C:\x.exe"), WORD], ()))
        self.assertIsNone(ask_first([("", "", "")], ()))


class TestUnknown(unittest.TestCase):
    def test_failed_window_list_asks(self):
        for windows in (None, False, 0, "", "abc", b"abc", {}, {WORD}, iter([WORD]), Refused("x"),
                        OSError("denied"), (), []):
            with self.subTest(windows=repr(windows)[:80]):
                self.assertEqual(ask_first(windows, ()), UNKNOWN)

    def test_list_with_no_field_read_asks(self):
        blind = (None, None, None)
        for windows in ([blind], [blind] * 3, (blind, list(blind))):
            with self.subTest(windows=windows):
                self.assertEqual(ask_first(windows, ()), UNKNOWN)

    def test_one_field_read_anywhere_keeps_an_unread_window_quiet(self):
        blind = (None, None, None)
        for read in (WORD, ("", None, None), (None, "", None), (None, None, ""),
                     (None, "x.exe", None), (None, None, r"C:\x.exe")):
            for windows in ([read], [blind, read], [read, blind]):
                with self.subTest(windows=windows):
                    self.assertIsNone(ask_first(windows, ()))
        self.assertEqual(ask_first([blind, DORA], ()), Ask("dora", DORA[0]))

    def test_malformed_window_asks_wherever_it_stands(self):
        for bad in (None, "abc", 7, (), WORD[:2], (*WORD, "x"), {"title": "a"},
                    (b"Dora", "a.exe", "C:\\a"), (1, "a.exe", "C:\\a"), ("a", 1, "C:\\a"),
                    ("a", "a.exe", object())):
            for windows in ([bad], [bad, WORD], [WORD, bad], [DORA, bad]):
                with self.subTest(windows=repr(windows)[:80]):
                    self.assertEqual(ask_first(windows, ()), UNKNOWN)

    def test_refused_terms_ask(self):
        refused = load_terms("not-absolute.txt")  # the real producer; refused before any disk access
        self.assertIsInstance(refused, Refused)
        for windows in ([WORD], [DORA], [("", "", "")]):
            with self.subTest(windows=windows):
                self.assertEqual(ask_first(windows, refused), UNKNOWN)

    def test_malformed_terms_ask_and_name_no_window(self):
        for terms in (None, "kartal", b"x", {"kartal"}, 3, (1,), [None], ("",), ("--",),
                      ("ok", "x" * (MAX_FIELD + 1))):
            with self.subTest(terms=repr(terms)[:80]):
                self.assertEqual(ask_first([WORD], terms), UNKNOWN)

    def test_an_error_inside_asks(self):
        class Broken(list):
            def __iter__(self):
                raise RuntimeError("gone")
        self.assertEqual(ask_first(Broken([WORD]), ()), UNKNOWN)
        self.assertEqual(ask_first([WORD], Broken(["kartal"])), UNKNOWN)
        with mock.patch.object(dora_shot, "is_dora", side_effect=OSError("x")):
            self.assertEqual(ask_first([WORD], ()), UNKNOWN)

    def test_inputs_are_copied_before_they_are_checked(self):
        row, terms, seen = list(WORD), ["kartal"], []

        def edit_while_checking(title, process_name, path, extra):
            row[0], terms[0] = "changed", "changed"
            seen.append((title, tuple(extra)))
            return False
        with mock.patch.object(dora_shot, "is_dora", side_effect=edit_while_checking):
            self.assertIsNone(ask_first([row], terms))
        self.assertEqual(seen, [("", ("kartal",)), (WORD[0], ("kartal",))])

    def test_list_changed_during_the_copy_does_not_hide_dora(self):
        changes = {"reverse": lambda rows: rows.reverse(), "clear": lambda rows: rows.clear(),
                   "remove": lambda rows: rows.remove(DORA),
                   "to front": lambda rows: rows.insert(0, rows.pop())}
        for name, change in changes.items():
            windows = []

            class Row(list):  # reading the first row is the moment another thread edits the list
                def __iter__(self, change=change, windows=windows):
                    if DORA in windows[1:]:
                        change(windows)
                    return super().__iter__()
            windows += [Row(WORD), CALC, DORA]
            with self.subTest(change=name):
                self.assertEqual(ask_first(windows, ()), Ask("dora", DORA[0]))
                self.assertNotEqual(windows[2:], [DORA])  # the edit did happen

    def test_no_result_ever_blocks(self):
        hints = typing.get_type_hints(Ask)
        self.assertEqual(set(typing.get_args(hints["reason"])), {"dora", "unknown"})
        self.assertEqual([f.name for f in dataclasses.fields(Ask)], ["reason", "title"])
        values = [None, (), [], [WORD], [DORA], [None], Refused("path"), *HOSTILE_NUMBERS,
                  *([(t, t, t)] for t in HOSTILE_TEXT), *((t,) for t in HOSTILE_TEXT)]
        seen = set()
        for windows in values:
            for terms in (*values[:7], ("kartal",), *HOSTILE_NUMBERS):
                got = ask_first(windows, terms)
                if got is not None:
                    self.assertIs(type(got), Ask)
                    self.assertLessEqual(len(got.title), MAX_TITLE)
                seen.add(got and got.reason)
        self.assertEqual(seen, {None, "dora", "unknown"})


def win(title, image, minimized=False):
    return NS(title=title, image=image, minimized=minimized)


HOME = {"USERPROFILE": r"C:\Users\dora-ali"}
WORD_WIN, DORA_WIN = win(WORD[0], WORD[2]), win(DORA[0], DORA[2])


class TestLook(unittest.TestCase):
    """DORASHOT2: look() reads the screen and asks the rule above."""

    def test_visible_dora_window_asks_and_others_do_not(self):
        self.assertEqual(look(lambda: [WORD_WIN, DORA_WIN]), Ask("dora", DORA[0]))
        self.assertIsNone(look(lambda: (WORD_WIN, win("", CALC[2]))))

    def test_failed_window_list_asks(self):
        class NoFields:
            minimized = False

        def fails():
            raise OSError("no desktop")
        lists = {"raises": fails, "none": lambda: None, "empty": lambda: [], "text": lambda: "abc",
                 "generator": lambda: (w for w in [WORD_WIN]), "no fields": lambda: [WORD_WIN, NoFields()],
                 "nothing read": lambda: [win(None, None)], "not callable": 5}
        for name, lister in lists.items():
            with self.subTest(name):
                self.assertEqual(look(lister), UNKNOWN)

    def test_minimized_dora_window_does_not_ask(self):
        self.assertIsNone(look(lambda: [win(DORA[0], DORA[2], minimized=True), WORD_WIN]))

    def test_minimized_that_is_not_a_bool_asks(self):
        for odd in (None, 0, 1, "", "False", *(n for n in HOSTILE_NUMBERS if type(n) is not bool)):
            with self.subTest(minimized=repr(odd)[:40]):
                self.assertEqual(look(lambda odd=odd: [WORD_WIN, win(CALC[0], CALC[2], odd)]), UNKNOWN)

    def test_the_rule_gets_title_file_name_and_image(self):
        seen = []
        with mock.patch.object(dora_shot, "ask_first", side_effect=lambda rows, terms: seen.append((rows, terms))):
            look(lambda: [WORD_WIN, win("a", "C:/x/y.exe"), win("b", "z.exe"), win(None, None)])
        self.assertEqual(seen, [([(WORD[0], "winword.exe", WORD[2]), ("a", "y.exe", "C:/x/y.exe"),
                                  ("b", "z.exe", "z.exe"), (None, None, None)], ())])

    def test_term_list_is_read_only_when_a_path_is_given(self):
        kartal = win("Kartal raporu", r"C:\x.exe")
        with TemporaryDirectory() as folder:
            terms = Path(folder).resolve() / "terms.txt"
            terms.write_text("kartal\n", encoding="utf-8")
            loaded = load_terms(terms)
            if isinstance(loaded, Refused):
                loaded = load_terms(str(terms))
            self.assertNotIsInstance(loaded, Refused)
            self.assertEqual(look(lambda: [kartal], str(terms)), Ask("dora", "Kartal raporu"))
            self.assertIsNone(look(lambda: [WORD_WIN], str(terms)))
            self.assertEqual(look(lambda: [WORD_WIN], str(Path(folder).resolve() / "missing.txt")), UNKNOWN)
        with mock.patch.object(dora_shot, "load_terms", side_effect=AssertionError("read")):
            self.assertIsNone(look(lambda: [kartal]))

    def test_default_list_is_the_desktops_and_is_made_only_on_call(self):
        with mock.patch("jarvis.desktop_win32.Win32Desktop") as desktop:
            desktop.return_value.windows.return_value = [
                DesktopWindow(1, 2, 3, DORA[2], DORA[0], "Qt", False, False)]
            self.assertEqual(look(), Ask("dora", DORA[0]))
            desktop.return_value.windows.assert_called_once_with(keep_unread=True)
            desktop.side_effect = OSError("no desktop")
            self.assertEqual(look(), UNKNOWN)
        head = Path(dora_shot.__file__).read_text(encoding="utf-8").split("def ")[0]
        self.assertNotIn("import Win32Desktop", head)

    def test_own_profile_prefix_is_no_dora(self):
        for profile, image in (
                (r"C:\Users\dora-ali", r"C:\Users\dora-ali\AppData\Local\Programs\code.exe"),
                (r"C:\Users\dora-ali", r"c:\USERS\Dora-Ali\x.exe"),
                ("C:\\Users\\dora-ali\\", r"C:\Users\dora-ali\x.exe"),
                ("C:\\Users\\dora-ali\\\\", r"C:\Users\dora-ali\x.exe"),
                ("C:/Users/dora-ali", r"C:\Users\dora-ali\x.exe"),
                (r"C:\Users\dora-ali", "C:/Users/dora-ali/x.exe"),
                (r"\\srv\home\dora-ali", r"\\srv\home\dora-ali\x.exe"),
                (r"\\srv\dora-ali", r"\\srv\dora-ali\x.exe"),  # the share itself is the profile
                ("\\\\srv\\dora-ali\\", r"\\SRV\Dora-Ali\x.exe"),
                ("//srv/dora-ali", r"\\srv\dora-ali\x.exe")):
            with self.subTest(profile=profile, image=image):
                self.assertIsNone(look(lambda image=image: [win("Kod", image)], environ={"USERPROFILE": profile}))

    def test_neg_another_profile_or_a_later_folder_still_asks(self):
        for title, image in (
                ("a", r"C:\Users\dora-veli\x.exe"),  # another user
                ("a", r"C:\Users\dora-ali2\x.exe"),  # the name only begins the same
                ("a", r"C:\Users\dora-ali"),  # no separator behind it
                ("a", r"D:\Yedek\C:\Users\dora-ali\x.exe"),  # not at the start
                ("a", r"D:\Users\dora-ali\x.exe"),
                ("a", r"C:\Users\dora-ali\Dora\x.exe"),  # the rest counts
                ("a", r"C:\Users\dora-ali\C:\Users\dora-ali\x.exe"),  # once
                ("a", r"C:\Users\dora-ali\DoraClient.exe"),
                (r"C:\Users\dora-ali\not.txt", r"C:\x.exe")):  # a title is asked as it is
            with self.subTest(title=title, image=image):
                self.assertEqual(look(lambda t=title, i=image: [win(t, i)], environ=HOME), Ask("dora", title))

    def test_neg_a_share_profile_takes_only_itself_off(self):
        for home, image in (
                (r"\\srv\dora-ali", r"\\srv\dora-ali\Dora\x.exe"),  # the rest counts
                (r"\\srv\dora-ali", r"\\srv\dora-ali2\x.exe"),
                (r"\\srv\dora-ali", r"\\srv2\dora-ali\x.exe"),
                (r"\\dora-ali", r"\\dora-ali\c\x.exe"),  # a server without a share is no folder
                ("\\\\dora-ali\\", r"\\dora-ali\c\x.exe"),
                (r"\\\dora-ali", r"\\\dora-ali\x.exe"),
                (r"\\.\dora-ali", r"\\.\dora-ali\x.exe"),  # device names
                (r"\\?\dora-ali", r"\\?\dora-ali\x.exe")):
            with self.subTest(home=home, image=image):
                self.assertEqual(look(lambda i=image: [win("Kod", i)], environ={"USERPROFILE": home}), Ask("dora", "Kod"))

    def test_neg_a_missing_or_not_absolute_profile_takes_nothing_off(self):
        for environ, image in (
                ({}, r"C:\Users\dora-ali\x.exe"),
                *(({"USERPROFILE": home}, home + r"\x.exe") for home in (
                    "", r"Users\dora-ali", r"\Users\dora-ali", "C:dora-ali", "dora-ali")),
                ({"USERPROFILE": None}, r"C:\Users\dora-ali\x.exe"),
                ({"USERPROFILE": rb"C:\Users\dora-ali"}, r"C:\Users\dora-ali\x.exe")):
            with self.subTest(environ=environ):
                got = look(lambda image=image: [win("a", image)], environ=environ)
                self.assertEqual(got, Ask("dora", "a") if "dora" in image else None)

    def test_the_profile_comes_from_this_process_by_default(self):
        with mock.patch.dict("os.environ", HOME):
            self.assertIsNone(look(lambda: [win("Kod", r"C:\Users\dora-ali\x.exe")]))
        with mock.patch.dict("os.environ", {"USERPROFILE": r"C:\Users\veli"}):
            self.assertEqual(look(lambda: [win("Kod", r"C:\Users\dora-ali\x.exe")]), Ask("dora", "Kod"))

    def test_a_cut_title_asks(self):
        smile = "\U0001f600"  # two of the 511 places Windows counts, one character here
        for title, want in (
                ("x" * 510, None), ("x" * 511, UNKNOWN), ("x" * 600, UNKNOWN), ("x" * 508 + "dor", UNKNOWN),
                (None, None), ("\ud83d", None), (smile * 255, None), (smile * 255 + "x", UNKNOWN), (smile * 255 + "\ud83d", UNKNOWN),
                ("Dora " + "x" * 506, Ask("dora", "Dora " + "x" * 75)),
                ("x" * 507 + "dora", Ask("dora", "x" * 80))):
            with self.subTest(title=ascii(title)[-20:], length=len(title or "")):
                self.assertEqual(look(lambda title=title: [WORD_WIN, win(title, CALC[2])]), want)

    def test_a_cut_title_neither_hides_a_dora_window_nor_counts_when_minimized(self):
        cut = "x" * 511
        self.assertEqual(look(lambda: [win(cut, CALC[2]), DORA_WIN]), Ask("dora", DORA[0]))
        self.assertIsNone(look(lambda: [win(cut, CALC[2], minimized=True), WORD_WIN]))

    def test_a_window_without_a_read_process_is_asked_by_its_title(self):
        self.assertEqual(look(lambda: [WORD_WIN, win(DORA[0], "")]), Ask("dora", DORA[0]))
        self.assertIsNone(look(lambda: [WORD_WIN, win("Görev Yöneticisi", "")]))

    def test_a_list_without_any_read_process_asks(self):
        unread = win("Hasta listesi", "")
        for rows in ([unread], [unread, win("", "")], [unread, win(WORD[0], WORD[2], minimized=True)]):
            with self.subTest(rows=len(rows)):
                self.assertEqual(look(lambda rows=rows: rows), UNKNOWN)
        self.assertEqual(look(lambda: [win(DORA[0], "")]), Ask("dora", DORA[0]))


if __name__ == "__main__":
    unittest.main()
