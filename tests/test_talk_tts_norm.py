import ast
import unittest
from pathlib import Path

from jarvis import talk_tts_norm
from jarvis.talk_tts_norm import Refused, normalize
from tests import adversarial


class NormalizeTests(unittest.TestCase):
    def assert_normalized(self, cases):
        adversarial.each(self, cases, lambda pair: self.assertEqual(normalize(pair[0]), pair[1]))

    def test_integers(self):
        self.assert_normalized((
            ("0", "sıfır"),
            ("100 ve 1000", "yüz ve bin"),
            ("2001 kişi", "iki bin bir kişi"),
            ("Sayı şu şekildedir: 999999999999.",
             "Sayı şu şekildedir: dokuz yüz doksan dokuz milyar dokuz yüz doksan dokuz milyon "
             "dokuz yüz doksan dokuz bin dokuz yüz doksan dokuz."),
        ))

    def test_long_integers(self):
        self.assert_normalized((
            ("1000000000000", "bir" + " sıfır" * 12),
            (str(10**15), "bir" + " sıfır" * 15),
            ("1.000.000.000.000", "bir" + " sıfır" * 12),
        ))

    def test_separators_and_invalid_thousands(self):
        self.assert_normalized((
            ("1.250", "bin iki yüz elli"),
            ("3,5", "üç virgül beş"),
            ("1.250,05", "bin iki yüz elli virgül sıfır beş"),
            ("1.25", "1.25"),
            ("Sürüm 1.250.25 ve 1234.567.", "Sürüm 1.250.25 ve 1234.567."),
        ))

    def test_percent_before_number(self):
        self.assert_normalized((
            ("%25", "yüzde yirmi beş"),
            ("Oran %3,5.", "Oran yüzde üç virgül beş."),
        ))

    def test_times_and_invalid_times(self):
        self.assert_normalized((
            ("14:30", "on dört otuz"),
            ("00:00 ve 23:59", "sıfır sıfır ve yirmi üç elli dokuz"),
            ("25:61 ve 24:00 ve 23:60", "25:61 ve 24:00 ve 23:60"),
            ("Saat 4:30 ve 14:3.", "Saat 4:30 ve 14:3."),
        ))

    def test_dates_and_invalid_dates(self):
        self.assert_normalized((
            ("06.12.2026", "altı Aralık iki bin yirmi altı"),
            ("6 Aralık 2026", "altı Aralık iki bin yirmi altı"),
            ("29.02.2024", "yirmi dokuz Şubat iki bin yirmi dört"),
            ("31.02.2026", "31.02.2026"),
            ("29 Şubat 2026", "29 Şubat 2026"),
            ("01.13.2026 ve 01.01.0000", "01.13.2026 ve 01.01.0000"),
        ))

    def test_currency(self):
        self.assert_normalized((
            ("25 TL ve 10 ₺", "yirmi beş lira ve on lira"),
            ("25TL ve ₺10", "yirmi beş lira ve lira on"),
            ("ALTLIK", "ALTLIK"),
        ))

    def test_abbreviations(self):
        self.assert_normalized((
            ("vb., vs., örn., Dr., Prof., No.",
             "ve benzeri, vesaire, örneğin, doktor, profesör, numara"),
            ("5 sn. ve sn. ve Av.", "beş saniye ve sn. ve Av."),
            ("KelimeAv. ve xDr.", "KelimeAv. ve xDr."),
        ))

    def test_apostrophe_suffix(self):
        self.assert_normalized((("3'te", "üçte"), ("1000’de", "binde")))

    def test_pure_deterministic_and_bounded(self):
        source = "Dr. bugün 14:30'da %25 indirimle 3,5 TL dedi."
        expected = "doktor bugün on dört otuzda yüzde yirmi beş indirimle üç virgül beş lira dedi."
        self.assert_normalized(((source, expected), ("999", "999"), ("%4", "yüzde dört")))
        self.assertEqual(normalize(source), expected)
        self.assertEqual(normalize("88"), "seksen sekiz")  # exactly 6x

    def test_exact_type(self):
        class TextSubclass(str):
            def __len__(self):
                raise AssertionError("subclass method called")

        values = (*adversarial.HOSTILE_NUMBERS[:5], None, b"3", TextSubclass("3"))
        adversarial.each(self, values, lambda value: self.assertEqual(normalize(value), Refused("bad_text")))

    def test_input_length(self):
        self.assert_normalized((("", ""), ("a" * 4000, "a" * 4000)))
        values = ("a" * 4001, "\x00" * 4001, max(adversarial.HOSTILE_TEXT, key=len))
        adversarial.each(self, values, lambda value: self.assertEqual(normalize(value), Refused("bad_text")))

    def test_controls(self):
        controls = "".join(chr(code) for code in range(32) if code != 10)
        self.assert_normalized(((f"a{controls}\nb", "a\nb"), ("\x009999", "\x009999")))

    def test_static_imports(self):
        tree = ast.parse(Path(talk_tts_norm.__file__).read_text(encoding="utf-8"))
        allowed = {"__future__", "dataclasses", "datetime", "re", "unicodedata"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertLessEqual({alias.name for alias in node.names}, allowed)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn(node.module, allowed)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, {"open", "__import__", "eval", "exec"})
