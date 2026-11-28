"""Pairing-code display with an injected clock and synthetic codes."""

import ast
import unittest
from pathlib import Path

from jarvis.face import pair_show
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each


CODE = "12345678"
START = 1_000_000
HIDDEN = {"visible": False, "codeText": "", "leftLabel": "", "note": ""}
INVALID_TIMES = tuple(value for value in HOSTILE_NUMBERS if type(value) is not int)


class CodeString(str):
    pass


class PairShowTests(unittest.TestCase):
    def test_rejects_invalid_codes(self):
        invalid = ("1234567", "123456789", "１２３４５６７８", "1234567A", "1234 678",
                   CodeString(CODE), b"12345678", 12345678)
        each(self, invalid + HOSTILE_TEXT,
             lambda code: self.assertIsNone(pair_show.show(code, 300, START)))

    def test_rejects_invalid_lifetimes_and_start_times(self):
        each(self, (0, 301, 1.5) + HOSTILE_NUMBERS,
             lambda ttl: self.assertIsNone(pair_show.show(CODE, ttl, START)))
        each(self, (0, -1) + INVALID_TIMES,
             lambda now: self.assertIsNone(pair_show.show(CODE, 300, now)))

    def test_formats_the_visible_code_and_rounds_up_remaining_seconds(self):
        shown = pair_show.show(CODE, 300, START)
        self.assertIsInstance(shown, pair_show.Shown)
        self.assertEqual({
            "visible": True,
            "codeText": "1234 5678",
            "leftLabel": "5:00",
            "note": "Bu kodu öbür bilgisayardaki pencereye yaz. Kod bir kez kullanılır.",
        }, pair_show.view(shown, START))
        self.assertEqual("0:02", pair_show.view(shown, START + 298.5)["leftLabel"])
        self.assertEqual("0:01", pair_show.view(shown, START + 299)["leftLabel"])
        self.assertEqual("0:01", pair_show.view(shown, START + 299.75)["leftLabel"])
        self.assertFalse(pair_show.expired(shown, START + 299.75))
        self.assertEqual(HIDDEN, pair_show.view(shown, START + 300))
        self.assertTrue(pair_show.expired(shown, START + 300))

    def test_five_seconds_of_rollback_is_allowed_and_capped(self):
        shown = pair_show.show("00001234", 1, START)
        rolled_back = pair_show.view(shown, START - 5)
        self.assertTrue(rolled_back["visible"])
        self.assertEqual("0000 1234", rolled_back["codeText"])
        self.assertEqual("0:01", rolled_back["leftLabel"])
        self.assertFalse(pair_show.expired(shown, START - 5))
        self.assertEqual(HIDDEN, pair_show.view(shown, START - 6))
        self.assertTrue(pair_show.expired(shown, START - 6))

    def test_hides_for_invalid_view_times_and_values(self):
        shown = pair_show.show(CODE, 300, START)

        def assert_hidden(now):
            self.assertEqual(HIDDEN, pair_show.view(shown, now))
            self.assertTrue(pair_show.expired(shown, now))

        each(self, (0, -1) + INVALID_TIMES, assert_hidden)
        for invalid in (None, CODE, object()):
            with self.subTest(value=invalid):
                self.assertEqual(HIDDEN, pair_show.view(invalid, START))
                self.assertTrue(pair_show.expired(invalid, START))

    def test_shown_is_frozen_and_its_code_is_private(self):
        shown = pair_show.show(CODE, 300, START)
        self.assertEqual("Shown(<hidden>)", repr(shown))
        self.assertEqual("Shown(<hidden>)", str(shown))
        for name in dir(shown):
            if not name.startswith("_"):
                self.assertNotEqual(CODE, getattr(shown, name))
        for name in ("code", "_code"):
            with self.subTest(name=name), self.assertRaises(AttributeError):
                setattr(shown, name, "87654321")
        self.assertEqual("1234 5678", pair_show.view(shown, START)["codeText"])

    def test_only_math_is_imported(self):
        source = Path(pair_show.__file__).read_text(encoding="utf-8")
        imports = [node for node in ast.walk(ast.parse(source))
                   if isinstance(node, (ast.Import, ast.ImportFrom))]
        self.assertEqual(1, len(imports))
        self.assertIsInstance(imports[0], ast.Import)
        self.assertEqual(["math"], [alias.name for alias in imports[0].names])
