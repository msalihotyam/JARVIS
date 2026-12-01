import ast
import random
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from time import perf_counter

from jarvis.face.draft_split import Split, split_head
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

PAIR = chr(0xD83D) + chr(0xDE42)  # one emoji spelled as a surrogate pair


class SplitTests(unittest.TestCase):
    def test_exact_splits(self):
        cases = (
            ("a" * 100, 100, "a" * 100, "", 1),  # exactly the limit
            ("a" * 101, 100, "a" * 100, "a", 2),  # limit + 1, hard cut
            ("x" * 9000, 4000, "x" * 4000, "x" * 5000, 3),  # one 9000-char word
            ("ş" * 95 + " İğ " + "ç" * 10, 100, "ş" * 95 + " İğ", "ç" * 10, 2),  # Turkish
            ("a" * 99 + "🙂" * 5, 100, "a" * 99 + "🙂", "🙂" * 4, 2),  # emoji at the cut
            ("a" + PAIR * 60, 100, "a" + PAIR * 49, PAIR * 11, 2),  # surrogate pair at the cut stays whole
            (" " * 101, 100, " " * 100, " ", 2),  # GAP: only spaces
            (" " * 250 + "word", 100, " " * 100, " " * 150 + "word", 3),  # GAP
            ("\r\n" * 60, 100, "\r\n" * 50, "\r\n" * 10, 2),  # GAP
            (" " * 99 + "\r\nx", 100, " " * 99, "x", 2),  # GAP head never splits \r\n
            ("a" * 99 + "\r\n" + "b" * 10, 100, "a" * 99, "b" * 10, 2),  # \r\n at the cut
            ("a" * 40 + "\n\n" + "b" * 57 + "\n\n" + "c" * 10, 100, "a" * 40, "b" * 57 + "\n\n" + "c" * 10, 2),  # blank line just past
            ("Bir. " + "a" * 50 + "\n" + "b" * 30 + ". " + "c" * 20, 100, "Bir. " + "a" * 50, "b" * 30 + ". " + "c" * 20, 2),
            ("a" * 30 + "! " + "b" * 30 + " " + "c" * 50, 100, "a" * 30 + "!", "b" * 30 + " " + "c" * 50, 2),
            ("a" * 30 + "… " + "b" * 80, 100, "a" * 30 + "…", "b" * 80, 2),
            ("a" * 20 + "?\t" + "b" * 90, 100, "a" * 20 + "?", "b" * 90, 2),
            ("   " + "x" * 200, 100, "   " + "x" * 97, "x" * 103, 3),  # a boundary needs text before it
            ("word" + " " * 200, 100, "word", "", 1),
            ("a" * 50 + " " + "b" * 50, 100, "a" * 50, "b" * 50, 2),
            ("a" * 60 + " " + "b" * 60, 100, "a" * 60, "b" * 60, 2),
            ("a" * 30 + "\r\n\r\n" + "b" * 30 + "\r\n" + "c" * 50, 100, "a" * 30, "b" * 30 + "\r\n" + "c" * 50, 2),
            ("", 100, "", "", 1),
            ("abc. " * 100, 100, "abc. " * 19 + "abc.", "abc. " * 80, 5),
            ("a.b " + "c" * 120, 100, "a.b", "c" * 100 + "c" * 20, 3),
        )
        for text, limit, head, rest, parts in cases:
            with self.subTest(text=text[:30], size=len(text), limit=limit):
                result = split_head(text, limit)
                self.assertEqual(result, Split(head, rest, parts))
                self._check(text, limit, result)
        self.assertEqual(split_head("x" * 4001), Split("x" * 4000, "x", 2))
        self.assertEqual(split_head("x" * 4000), Split("x" * 4000, "", 1))

    def test_frozen_result(self):
        with self.assertRaises(FrozenInstanceError):
            split_head("x").head = ""

    def test_seeded_properties(self):
        rng = random.Random(4021)
        tokens = list("aBıİşĞ🙂.!?… \t\n\r \x1c ") + [
            "\ud83d", "\ude42", PAIR, "\r\n", "\n\n", " " * 120, "\r\n" * 55, "word ", "Son. ", "x" * 90,
        ]
        for case in range(300):
            text = "".join(rng.choices(tokens, k=rng.randrange(400)))
            limit = rng.randint(100, 250)
            with self.subTest(case=case):
                self._check(text, limit, split_head(text, limit))

    def _check(self, text, limit, result):
        """Every rule of the contract, iterated over the rest so parts is checked too."""
        steps = 0
        while True:
            self.assertIsInstance(result, Split)
            head, rest = result.head, result.rest
            steps += 1
            if len(text) <= limit:
                self.assertEqual(result, Split(text, "", 1))
                break
            self.assertTrue(1 <= len(head) <= limit)
            self.assertLessEqual(len(head) + len(rest), len(text))
            self.assertTrue(text.startswith(head) and text.endswith(rest))
            middle = text[len(head):len(text) - len(rest)]
            self.assertTrue(middle == "" or middle.isspace())
            if not head.isspace():
                self.assertFalse(head[-1].isspace())
            if rest and not rest[:limit].isspace():
                self.assertFalse(rest[0].isspace())
            if not middle and rest:  # a hard cut keeps \r\n and surrogate pairs whole
                self.assertNotEqual(head[-1] + rest[0], "\r\n")
                self.assertFalse("\ud800" <= head[-1] <= "\udbff" and "\udc00" <= rest[0] <= "\udfff")
            if not rest:
                self.assertEqual(result.parts, 1)
                break
            following = split_head(rest, limit)
            self.assertEqual(following.parts, result.parts - 1)
            text, result = rest, following
        return steps

    def test_checker_rejects_wrong_splits(self):
        text = "a" * 50 + " " + "b" * 50
        self._check(text, 100, split_head(text, 100))
        for wrong in (Split("a" * 50 + " ", "b" * 50, 2), Split("a" * 50, "b" * 49, 2), Split("", text, 2),
                      Split("a" * 50, "b" * 50, 3), Split("a" * 50, " " + "b" * 50, 2)):
            with self.subTest(wrong=wrong), self.assertRaises(AssertionError):
                self._check(text, 100, wrong)

    def test_hostile_text_is_kept_verbatim(self):
        def check(value):
            text = value if isinstance(value, str) else ""
            self._check(text, 4000, split_head(text))
            short = (text * 30)[:1000]  # bounded so the iterating checker stays cheap on huge values
            self._check(short, 100, split_head(short, 100))
        each(self, HOSTILE_TEXT, check)

    def test_type_matrix(self):
        class Text(str):
            def __str__(self):
                raise AssertionError("overridden str")

            strip = __len__ = __getitem__ = isspace = rfind = __str__

        class Index(int):
            def __int__(self):
                raise AssertionError("overridden int")

            __index__ = __lt__ = __gt__ = __le__ = __sub__ = __rsub__ = __add__ = __radd__ = __int__

        class Impostor:
            @property
            def __class__(self):
                raise AssertionError("overridden class")

        for value in (None, b"A", True, 1, 1.0, ["A"], Impostor()):
            with self.subTest(kind=type(value).__name__):
                self.assertEqual(split_head(value), Split("", "", 1))
                self.assertEqual(split_head(value, 100), Split("", "", 1))
        long = "x" * 4001
        self.assertEqual(HOSTILE_NUMBERS[:2], (True, False))
        self.assertEqual(HOSTILE_NUMBERS[6], 10**400)
        limits = [(Index(150), "x" * 150, 27), (100, "x" * 100, 41), (10**400, long, 1), (5000, long, 1), (4000, "x" * 4000, 2)]
        fallback = (*HOSTILE_NUMBERS[:6], *HOSTILE_NUMBERS[7:], 99, 1, 0, -1, -4000, b"A", 150.0, Impostor(), Text("150"))
        limits += [(v, "x" * 4000, 2) for v in fallback]
        for value, head, parts in limits:
            with self.subTest(limit=repr(value)[:40]):
                self.assertEqual(split_head(long, value), Split(head, long[len(head):], parts))
        self.assertEqual(split_head(Text("ABC"), Index(100)), Split("ABC", "", 1))
        self.assertEqual(split_head(Text("a" * 50 + " " + "b" * 50), Index(100)), Split("a" * 50, "b" * 50, 2))

    def test_megabyte_inputs_are_fast_and_lossless(self):
        size = 1024 * 1024
        mixed = ("Bir cümle. İkinci satır!\n\nüç dört beş " * (size // 30))[:size]
        for text, parts in ((mixed, None), (" " * size, 263), ("x" * size, 263)):
            with self.subTest(text=text[:12]):
                started = perf_counter()
                result = split_head(text)
                self.assertLess(perf_counter() - started, 2.0)
                self.assertTrue(1 <= len(result.head) <= 4000)
                self.assertTrue(text.startswith(result.head) and text.endswith(result.rest))
                middle = text[len(result.head):len(text) - len(result.rest)]
                self.assertTrue(middle == "" or middle.isspace())
                if parts is not None:
                    self.assertEqual(result.parts, parts)
                else:
                    self.assertGreaterEqual(result.parts, size // 4000)

    def test_only_import_is_dataclasses(self):
        path = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "draft_split.py"
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imports = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
        self.assertEqual(len(imports), 1)
        self.assertIsInstance(imports[0], ast.ImportFrom)
        self.assertEqual((imports[0].module, imports[0].level), ("dataclasses", 0))
        for banned in ("def heartbeat", "open(", "environ", "getenv", "subprocess", "socket", "__import__"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)


if __name__ == "__main__":
    unittest.main()
