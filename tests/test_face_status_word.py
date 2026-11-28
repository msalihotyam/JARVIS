"""Contract tests for the window header's status word."""

import ast
import unittest
from pathlib import Path

from jarvis.face import status_word
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each


class DeceptiveText(str):
    def __eq__(self, other):
        return True

    def startswith(self, prefix):
        return True


class SampleText(str):
    def __str__(self):
        return "sample"


class NeedsYouText(str):
    def __str__(self):
        return "needs_you"


class BrokenText(str):
    def __str__(self):
        raise ValueError("cannot convert")


class StatusWordTests(unittest.TestCase):
    def test_every_table_row(self):
        rows = (
            (("sample", "", ""), "Örnek veri", "busy"),
            (("unpaired", "", ""), "Eşleştirilmedi", "down"),
            (("", "", "", "", "wire_version"), "Sürüm uyuşmuyor", "down"),
            (("", "unreachable", "", "127.0.0.1"), "Servis çalışmıyor", "down"),
            (("", "unreachable", "", "10.0.0.1"), "Predator'a ulaşılamıyor", "down"),
            (("", "unknown", ""), "Bağlanıyor", "busy"),
            (("", "ok", "needs_you"), "Senden bekliyor", "needs_you"),
            (("", "ok", "thinking"), "Düşünüyor", "busy"),
            (("", "ok", "understanding"), "Düşünüyor", "busy"),
            (("", "ok", "listening"), "Dinliyor", "busy"),
            (("", "ok", "speaking"), "Konuşuyor", "busy"),
            (("", "ok", "idle"), "Hazır", "ok"),
            (("", "", "idle"), "Bilinmiyor", "busy"),
        )
        for args, label, tone in rows:
            with self.subTest(args=args):
                self.assertEqual(status_word.word(*args), {"word": label, "tone": tone})
        self.assertEqual(len(status_word.WORDS), 12)
        self.assertEqual(set(status_word.WORDS), {label for _, label, _ in rows})

    def test_precedence(self):
        # The same-field pairs use str() and the subclass's underlying text.
        pairs = (
            ((SampleText("unpaired"), "unreachable", "needs_you", "127.0.0.1", "wire_version"), "Örnek veri", "busy"),
            (("unpaired", "unreachable", "needs_you", "127.0.0.1", "wire_version"), "Eşleştirilmedi", "down"),
            (("", "unreachable", "", "127.0.0.1", "wire_version"), "Sürüm uyuşmuyor", "down"),
            (("", "unreachable", "needs_you", "127.0.0.1"), "Servis çalışmıyor", "down"),
            (("", "unreachable", "needs_you"), "Predator'a ulaşılamıyor", "down"),
            (("", "unknown", "needs_you"), "Bağlanıyor", "busy"),
            (("", "ok", NeedsYouText("thinking")), "Senden bekliyor", "needs_you"),
        )
        for args, label, tone in pairs:
            with self.subTest(args=args):
                self.assertEqual(status_word.word(*args), {"word": label, "tone": tone})

    def test_type_matrix_on_each_argument(self):
        fields = {"mode": "", "link": "unreachable", "ring": "thinking", "address": "127.0.0.1", "reason": ""}
        values = (*HOSTILE_NUMBERS, *HOSTILE_TEXT, 7, b"sample", DeceptiveText("other"),
                  BrokenText("sample"), "a" * (1024 * 1024))
        for name in fields:
            with self.subTest(argument=name):
                base = fields | {"link": "ok"} if name == "ring" else fields
                expected = status_word.word(**(base | {name: ""}))

                def check(value):
                    result = status_word.word(**(base | {name: value}))
                    self.assertIn(result["word"], status_word.WORDS)
                    self.assertEqual(result, expected)

                each(self, values, check)

    def test_string_subclasses_match_by_text(self):
        self.assertEqual(status_word.word(DeceptiveText("sample"), "", "")["word"], "Örnek veri")
        self.assertEqual(status_word.word("", "ok", "idle", reason=DeceptiveText("other"))["word"], "Hazır")
        self.assertEqual(status_word.word("", "unreachable", "", DeceptiveText("remote"))["word"],
                         "Predator'a ulaşılamıyor")
        self.assertEqual(status_word.word("", "unreachable", "", DeceptiveText("127.0.0.1"))["word"],
                         "Servis çalışmıyor")

    def test_module_has_no_imports(self):
        source = Path(status_word.__file__).read_text(encoding="utf-8")
        self.assertEqual([node for node in ast.walk(ast.parse(source))
                          if isinstance(node, (ast.Import, ast.ImportFrom))], [])
