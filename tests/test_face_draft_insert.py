import ast
import random
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from time import perf_counter

from jarvis.face.draft_insert import Draft, append, insert
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each


class DraftTests(unittest.TestCase):
    def test_exact_edits(self):
        cases = (
            ("", 0, 0, " Merhaba ", "Merhaba", 7),
            ("abcd", 2, 2, "X", "ab X cd", 4),
            ("Bitti.", 6, 6, "Başla", "Bitti. Başla", 12),
            ("Hi, again", 2, 2, "everyone", "Hi everyone, again", 11),
            ('""', 1, 1, "A", '"A"', 2),
            ("''", 1, 1, "A", "'A'", 2),
            ("“”", 1, 1, "A", "“A”", 2),
            ("‘’", 1, 1, "A", "‘A’", 2),
            ("()", 1, 1, "A", "(A)", 2),
            ("[]", 1, 1, "A", "[A]", 2),
            ("{}", 1, 1, "A", "{A}", 2),
            ("A old Z", 2, 5, "New", "A New Z", 5),
            ("A old Z", 5, 2, "New", "A New Z", 5),
            ("ABC", 80, 99, "D", "ABC D", 5),
            ("ABC", -9, -2, "D", "D ABC", 1),
            ("ABC", 99, -99, "D", "D", 1),
            ("A old Z", 2, 5, "  \u00a0\t", "A old Z", 2),
            ("A old Z", 5, 2, "", "A old Z", 2),
            ("A Z", 2, 2, "\nB\nC\r\n", "A B\nC Z", 5),
            ("ıİ", 1, 1, "şğçöü", "ı şğçöü İ", 7),
            ("🙂Z", 1, 1, "Ç", "🙂 Ç Z", 3),
            ("A;Z", 1, 1, "B", "A B;Z", 3),
            ("A:Z", 1, 1, "B", "A B:Z", 3),
            ("A!Z", 1, 1, "B", "A B!Z", 3),
            ("A?Z", 1, 1, "B", "A B?Z", 3),
            ("A…Z", 1, 1, "B", "A B…Z", 3),
            ("A.Z", 1, 1, "B", "A B.Z", 3),
            ("A\t\nZ", 2, 2, "B", "A\tB\nZ", 3),
            ("A\u00a0\u2003Z", 2, 2, "B", "A\u00a0B\u2003Z", 3),
            ("A   Z", 2, 2, "B", "A B  Z", 3),
            ("A", 0, 0, "(B!)", "(B!) A", 4),
            ("A", 1, 1, ".B", "A .B", 4),
            (")(", 1, 1, "X", ") X (", 3),
            ("](", 1, 1, "X", "] X (", 3),
            ("}{", 1, 1, "X", "} X {", 3),
            ("”“", 1, 1, "X", "” X “", 3),
            ("’‘", 1, 1, "X", "’ X ‘", 3),
            ("…[", 1, 1, "X", "… X [", 3),
        )
        # Closing delimiters before the join and opening ones after it still get a space (literal sets, not imported).
        cases += tuple((c, 1, 1, "X", c + " X", 3) for c in ".,;:!?)]}”’…")
        cases += tuple((c, 0, 0, "X", "X " + c, 1) for c in "([{“‘")
        for text, cursor, end, addition, expected, new_cursor in cases:
            with self.subTest(text=text, cursor=cursor, end=end, addition=addition):
                self.assertEqual(insert(text, cursor, end, addition), Draft(expected, new_cursor, 0))

    def test_append_overflow_and_frozen_result(self):
        self.assertEqual(append("ABC", "D", 4), insert("ABC", 3, 3, "D", 4))
        self.assertEqual(append("ABC", "D", 4), Draft("ABC D", 5, 1))
        self.assertEqual(insert("ABC", 0, 2, " ", 1), Draft("ABC", 0, 2))
        self.assertEqual(insert("AZ", 1, 1, "B", 4), Draft("A B Z", 3, 1))
        self.assertEqual(append("A" * 4000, "B").over, 2)
        with self.assertRaises(FrozenInstanceError):
            append("", "X").text = ""

    def test_seeded_join_properties(self):
        rng = random.Random(3721)
        alphabet = "aBıİ🙂.,;:!?()[]{}\"'“‘”’… \t\n"
        for case in range(500):
            text = "".join(rng.choices(alphabet, k=rng.randrange(40)))
            addition = "\t" + "".join(rng.choices(alphabet, k=rng.randrange(20))) + " "
            cursor, end = (rng.randint(-5, len(text) + 5) for _ in range(2))
            with self.subTest(case=case):
                self._check_join(text, cursor, end, addition, insert(text, cursor, end, addition))

    def _check_join(self, text, cursor, end, addition, result):
        left, right = sorted(min(len(text), max(0, n)) for n in (cursor, end))
        stripped = addition.strip()
        if not stripped:
            self.assertEqual(result, Draft(text, left, 0))
            return
        prefix, suffix = text[:left], text[right:]
        start = result.cursor - len(stripped)
        suffix_start = len(result.text) - len(suffix)
        # Order first: a backwards slice would let the prefix pose as the addition.
        self.assertTrue(0 <= left <= start <= result.cursor <= suffix_start <= len(result.text))
        self.assertEqual(result.text[start:result.cursor], stripped)
        self.assertEqual(result.text[:left], prefix)
        self.assertEqual(result.text[suffix_start:], suffix)
        self.assertIn(result.text[left:start], ("", " "))
        self.assertIn(result.text[result.cursor:suffix_start], ("", " "))
        self.assertEqual(result.text, prefix + result.text[left:start] + stripped + result.text[result.cursor:suffix_start] + suffix)
        self.assertNotIn("  ", prefix[-1:] + result.text[left:start] + stripped[:1])
        self.assertNotIn("  ", stripped[-1:] + result.text[result.cursor:suffix_start] + suffix[:1])

    def test_join_checker_rejects_wrong_drafts(self):
        self._check_join("aB", 1, 1, "\ta ", insert("aB", 1, 1, "\ta "))
        for wrong in (Draft("a B", 1, 0), Draft("a a B", 1, 0), Draft("a a B", 4, 0), Draft("a  a B", 4, 0)):
            with self.subTest(wrong=wrong), self.assertRaises(AssertionError):
                self._check_join("aB", 1, 1, "\ta ", wrong)

    def test_hostile_text_is_kept_verbatim(self):
        each(self, HOSTILE_TEXT, lambda value: self.assertEqual(
            insert("[]", 1, 1, value), Draft("[" + value + "]", len(value) + 1, max(0, len(value) + 2 - 4000))
        ))

    def test_type_matrix(self):
        class Text(str):
            def __str__(self):
                raise AssertionError("overridden str")

            strip = __len__ = __getitem__ = __str__

        class Index(int):
            def __int__(self):
                raise AssertionError("overridden int")

            __index__ = __lt__ = __gt__ = __le__ = __sub__ = __rsub__ = __int__

        class Impostor:
            @property
            def __class__(self):
                raise AssertionError("overridden class")

        for value in (None, b"A", True, 1.0, Impostor()):
            with self.subTest(kind=type(value).__name__):
                self.assertEqual(insert(value, 0, 0, "B"), Draft("B", 1, 0))
                self.assertEqual(append("ABC", value), Draft("ABC", 3, 0))
                self.assertEqual(insert("ABC", value, value, "B"), Draft("ABC B", 5, 0))
                self.assertEqual(insert("ABC", 1, value, "B"), Draft("A B", 3, 0))
                self.assertEqual(insert("ABC", value, 1, "B"), Draft("A B", 3, 0))
        # 4102-char result: a 4000 fallback gives over=102, so any other fallback shows. Pairs, not a dict: True == 1.0.
        long = "A" * 4100
        self.assertEqual(HOSTILE_NUMBERS[:2], (True, False))
        self.assertEqual(HOSTILE_NUMBERS[6], 10**400)
        limits = [(True, 4101), (10**400, 0), (Index(4001), 101), (5000, 0), (4000, 102), (1, 4101)]
        limits += [(v, 102) for v in (*HOSTILE_NUMBERS[1:6], *HOSTILE_NUMBERS[7:], -1, 0, b"A", 1.0, Impostor(), Text("ABC"))]
        for value, over in limits:
            with self.subTest(limit=repr(value)[:40]):
                self.assertEqual(append(long, "D", value), Draft(long + " D", 4102, over))
        self.assertEqual(insert(Text("ABC"), Index(1), Index(2), Text("  d "), Index(1)), Draft("A d C", 3, 4))
        self.assertEqual(append(Text("ABC"), Text("d")), Draft("ABC d", 5, 0))

    def test_megabyte_inputs_are_not_cut(self):
        size = 1024 * 1024
        text, addition = "A" * size, "B" * size
        halfway = size // 2
        started = perf_counter()
        result = insert(text, halfway, halfway, addition)
        self.assertLess(perf_counter() - started, 2.0)
        self.assertEqual(result.text, text[:halfway] + " " + addition + " " + text[halfway:])
        self.assertEqual(result.cursor, halfway + 1 + size)
        self.assertEqual(result.over, 2 * size + 2 - 4000)

    def test_only_import_is_dataclasses(self):
        path = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "draft_insert.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
        self.assertEqual(len(imports), 1)
        self.assertIsInstance(imports[0], ast.ImportFrom)
        self.assertEqual((imports[0].module, imports[0].level), ("dataclasses", 0))
