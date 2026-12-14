import json
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import patch

from jarvis.talk_glossary import DEFAULT_GLOSSARY_PATH, Glossary, GlossaryRow, Replacement


class TalkGlossaryTests(unittest.TestCase):
    def load_rows(self, rows):
        with patch.object(Path, "read_text", return_value=json.dumps(rows)):
            return Glossary.load()

    def test_seed_and_ordered_replacements(self):
        glossary = Glossary.load()
        terms = {row.canonical for row in glossary.rows}
        self.assertGreaterEqual(len(terms), 40)
        self.assertTrue({"N6", "key1", "INT", "CLREV", "konveyör", "Devir B"} <= terms)
        self.assertEqual(
            glossary.correct("en altı, EN ALTI!"),
            ("N6, N6!", [Replacement("en altı", "N6"), Replacement("EN ALTI", "N6")]),
        )

    def test_misheard_jarvis_in_any_case_becomes_jarvis_as_a_whole_word_only(self):
        glossary = Glossary.load()
        for heard in ("şarvis", "Şarvis", "ŞARVIS", "ŞARVİS", "jarvis", "Jarvis", "JARVİS", "carvis", "Carvis", "CARVIS"):
            with self.subTest(heard=heard):
                self.assertEqual(glossary.correct(f"{heard} ile başla"), ("JARVIS ile başla", [Replacement(heard, "JARVIS")]))
        # The tokenizer splits at the apostrophe, so a suffix after it stays (existing rule).
        self.assertEqual(glossary.correct("Şarvis'le konuş"), ("JARVIS'le konuş", [Replacement("Şarvis", "JARVIS")]))
        for text in ("şarvisler geldi", "jarvisi aç", "JARVIS ile", "carvisçi", "aşarvis"):
            with self.subTest(text=text):
                self.assertEqual(glossary.correct(text), (text, []))
        # A file without a JARVIS row gets no built-in row.
        self.assertEqual(self.load_rows([{"canonical": "N6", "aliases": []}]).correct("şarvis"), ("şarvis", []))

    def test_builtin_alias_held_by_another_row_is_skipped_and_the_file_still_loads(self):
        jarvis = {"canonical": "JARVIS", "aliases": []}
        # (other row, heard word with the held key, its owner or None when a canonical keeps it, a free built-in)
        cases = (
            ({"canonical": "Jarvis", "aliases": []}, "jarvis", None, "şarvis"),
            ({"canonical": "jarvis", "aliases": []}, "JARVİS", None, "carvis"),
            ({"canonical": "JARVİS", "aliases": []}, "Jarvis", None, "carvis"),
            ({"canonical": "Şarvis", "aliases": []}, "şarvis", None, "jarvis"),
            ({"canonical": "ŞARVIS", "aliases": []}, "şarvıs", None, "jarvis"),
            ({"canonical": "Carvis", "aliases": []}, "CARVİS", None, "jarvis"),
            ({"canonical": "CARVIS", "aliases": []}, "carvıs", None, "jarvis"),
            ({"canonical": "Şarvis", "aliases": []}, "Şarvis", None, "jarvis"),
            ({"canonical": "Bot", "aliases": ["jarvis"]}, "Jarvis", "Bot", "şarvis"),
            ({"canonical": "Bot", "aliases": ["Carvis"]}, "carvis", "Bot", "şarvis"),
            ({"canonical": "Bot", "aliases": ["ŞARVİS"]}, "şarvis", "Bot", "jarvis"),
            ({"canonical": "Bot", "aliases": ["şarvıs"]}, "ŞARVIS", "Bot", "jarvis"),
        )
        for other, heard, owner, free in cases:
            for rows in ([jarvis, other], [other, jarvis]):
                with self.subTest(rows=rows):
                    glossary = self.load_rows(rows)
                    expected = ([Replacement(heard, owner)] if owner else [])
                    self.assertEqual(glossary.correct(f"{heard} ile"), (f"{owner or heard} ile", expected))
                    self.assertEqual(glossary.correct(free), ("JARVIS", [Replacement(free, "JARVIS")]))
        # The JARVIS row's own alias in another case is not added twice.
        own = self.load_rows([{"canonical": "JARVIS", "aliases": ["Jarvis"]}])
        self.assertEqual(own.rows[0].aliases, ("Jarvis", "şarvis", "şarvıs", "carvis", "carvıs"))
        # Look-alike rows hold no built-in key: all five built-ins stay.
        for canonical in ("Јarvis", "ＪＡＲＶＩＳ", "jarvisi"):
            with self.subTest(canonical=canonical):
                glossary = self.load_rows([jarvis, {"canonical": canonical, "aliases": []}])
                self.assertEqual(glossary.rows[0].aliases, ("şarvis", "şarvıs", "jarvis", "carvis", "carvıs"))
                self.assertEqual(glossary.correct("jarvis"), ("JARVIS", [Replacement("jarvis", "JARVIS")]))
        # A conflict the file itself makes still fails closed.
        for rows in (
            [jarvis, {"canonical": "Bot", "aliases": ["jarvis"]}, {"canonical": "Jarvis", "aliases": []}],
            [{"canonical": "JARVIS", "aliases": ["jarvis"]}, {"canonical": "Jarvis", "aliases": []}],
        ):
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "ambiguous"):
                self.load_rows(rows)

    def test_alias_inside_longer_word_is_preserved(self):
        glossary = Glossary.load()
        self.assertEqual(glossary.correct("ben altın ve en altın"), ("ben altın ve en altın", []))

    def test_alias_followed_by_any_mark_or_joiner_inside_word_is_preserved(self):
        glossary = Glossary.load()
        # Mn outside U+0300-036F, Mn, Mc, Me, Cf ZWNJ, Cf ZWJ, Cf soft hyphen
        marks = ("᪰", "⃐", "ः", "⃝", "‌", "‍", "­", "＿", "‿", "⁀", "\U0001f3fb")
        for mark in marks:
            for text in (f"en altı{mark}nın", f"x{mark}en altı"):
                with self.subTest(mark=hex(ord(mark)), text=text):
                    self.assertEqual(glossary.correct(text), (text, []))
        self.assertEqual(glossary.correct("en altı᪰"), ("en altı᪰", []))
        # Orphan marks and joiners with no word base before the alias.
        for text in ("́en altı", ".́en altı", "\U0001f44d‍en altı", "❤️en altı", "x ­en altı"):
            with self.subTest(text=text):
                self.assertEqual(glossary.correct(text), (text, []))

    def test_decomposed_transcript_matches_precomposed_alias(self):
        glossary = self.load_rows([{"canonical": "N6", "aliases": ["í"]}])
        self.assertEqual(glossary.correct("İ́"), ("N6", [Replacement("İ́", "N6")]))
        self.assertEqual(glossary.correct("í"), ("N6", [Replacement("í", "N6")]))

    def test_dotted_capital_i_with_a_lower_mark_folds_to_i(self):
        # NFC composes I with the lower mark first (U+1ECA, U+012E, U+1E2C) and strands U+0307.
        for mark in ("̣", "̨", "̰"):
            glossary = self.load_rows([{"canonical": "N6", "aliases": ["i" + mark]}])
            for text in ("İ" + mark, "I" + mark + "̇", "İ" + mark):
                with self.subTest(mark=hex(ord(mark)), text=ascii(text)):
                    self.assertEqual(glossary.correct(text), ("N6", [Replacement(text, "N6")]))
                    self.assertEqual(glossary.correct("N6"), ("N6", []))

    def test_aliases_equal_after_fold_and_nfc_are_refused_at_load(self):
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.load_rows([
                {"canonical": "A", "aliases": ["í"]},
                {"canonical": "B", "aliases": ["İ́"]},
            ])

    def test_canonical_equivalents_that_tokenize_differently_match_and_conflict(self):
        # Sm, Sk, Mn (composition exclusion), Mc, Mc: NFD changes the token count or the composed form.
        for char in ("≠", "΅", "̈́", "ো", "ୈ"):
            alias, decomposed = f"x{char}y", "x" + unicodedata.normalize("NFD", char) + "y"
            with self.subTest(char=hex(ord(char))):
                glossary = self.load_rows([{"canonical": "N6", "aliases": [alias]}])
                self.assertEqual(glossary.correct(decomposed), ("N6", [Replacement(decomposed, "N6")]))
                self.assertEqual(glossary.correct(f"a {alias}!"), ("a N6!", [Replacement(alias, "N6")]))
                with self.assertRaisesRegex(ValueError, "ambiguous"):
                    self.load_rows([
                        {"canonical": "N6", "aliases": [alias]},
                        {"canonical": "N7", "aliases": [decomposed]},
                    ])

    def test_non_word_token_never_folds_into_a_word_key(self):
        glossary = self.load_rows([
            {"canonical": "N6", "aliases": ["ι"]},
            {"canonical": "N7", "aliases": ["N6x"]},
        ])
        for text in ("ͅx", "ͅ", "a ͅ b"):
            with self.subTest(text=text):
                self.assertEqual(glossary.correct(text), (text, []))
        self.assertEqual(glossary.correct("ι x"), ("N6 x", [Replacement("ι", "N6")]))

    def test_alias_containing_a_canonical_run_is_refused_at_load(self):
        for alias in ("API kit", "my aPI", "the API kit", "SDK"):
            with self.subTest(alias=alias), self.assertRaisesRegex(ValueError, "contains a canonical"):
                self.load_rows([
                    {"canonical": "API", "aliases": []},
                    {"canonical": "SDK", "aliases": [alias]},
                ])
        # A word that only starts with the canonical is not a run of it.
        glossary = self.load_rows([{"canonical": "API", "aliases": []}, {"canonical": "SDK", "aliases": ["APIs kit"]}])
        self.assertEqual(glossary.correct("APIs kit"), ("SDK", [Replacement("APIs kit", "SDK")]))

    def test_turkish_case_folding(self):
        glossary = self.load_rows([
            {"canonical": "N6", "aliases": ["ılık", "ileri"]},
        ])
        self.assertEqual(
            glossary.correct("ILIK İLERİ I\u0307LERI\u0307 ilik ıleri"),
            ("N6 N6 N6 ilik ıleri", [
                Replacement("ILIK", "N6"),
                Replacement("İLERİ", "N6"),
                Replacement("I\u0307LERI\u0307", "N6"),
            ]),
        )

    def test_ambiguous_alias_is_refused_at_load(self):
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.load_rows([
                {"canonical": "N6", "aliases": ["ILIK"]},
                {"canonical": "N7", "aliases": ["ılık"]},
            ])

    def test_correction_is_idempotent_across_phrase_boundaries(self):
        glossary = self.load_rows([
            {"canonical": "Devir B", "aliases": ["devri be"]},
            {"canonical": "N6", "aliases": ["B plan"]},
        ])
        corrected, changes = glossary.correct("devri be plan")
        self.assertEqual(corrected, "Devir B plan")
        self.assertEqual(changes, [Replacement("devri be", "Devir B")])
        self.assertEqual(glossary.correct(corrected), (corrected, []))

    def test_hints_include_only_complete_canonical_terms_within_budget(self):
        glossary = self.load_rows([
            {"canonical": "N6", "aliases": ["en altı"]},
            {"canonical": "Devir B", "aliases": []},
        ])
        self.assertEqual(glossary.build_hint(0), "")
        self.assertEqual(glossary.build_hint(10), "N6")
        self.assertEqual(glossary.build_hint(11), "N6, Devir B")

    def test_candidate_does_not_write_to_glossary(self):
        before = DEFAULT_GLOSSARY_PATH.read_bytes()
        glossary = Glossary.load()
        _, changes = glossary.correct("en altı")
        self.assertEqual(changes[0].candidate_row("Review"), GlossaryRow("N6", ("en altı",), "Review"))
        self.assertEqual(DEFAULT_GLOSSARY_PATH.read_bytes(), before)

    def test_malformed_files_raise_without_publishing_rows(self):
        existing = Glossary.load()
        payloads = (
            "{",
            '[{"canonical":"Test","aliases":["deneme"]},{"canonical":"Bad","aliases":"bad"}]',
            '[{"canonical":"Test","canonical":"Other","aliases":[]}]',
        )
        for payload in payloads:
            with self.subTest(payload=payload), patch.object(Path, "read_text", return_value=payload):
                with self.assertRaises(ValueError):
                    Glossary.load()
        self.assertEqual(existing.correct("deneme"), ("deneme", []))
        self.assertEqual(Glossary.load().rows, existing.rows)
