"""DORASHOT1: the pure "ask before a screenshot is sent?" rule."""
from __future__ import annotations

import dataclasses
import typing
import unittest
from collections import namedtuple
from unittest import mock

from jarvis import dora_shot
from jarvis.dora_shot import MAX_TITLE, Ask, ask_first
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


if __name__ == "__main__":
    unittest.main()
