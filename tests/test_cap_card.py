"""CAPCARD1A: the pure ceiling-overrun card producer (jarvis.cap_card)."""
import ast
import pathlib
import unicodedata
import unittest
from dataclasses import FrozenInstanceError

from jarvis import brain_override, cap_card
from jarvis.brain_override import MODEL_ALLOWLIST, Effective
from jarvis.cap_card import CLASSES, CapCardRequest, NotNeeded, Refused, propose
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

MODEL = MODEL_ALLOWLIST[0]
SOURCE = pathlib.Path(cap_card.__file__).read_text(encoding="utf-8")
NL, RLO, ZWSP = chr(10), chr(0x202E), chr(0x200B)


class _Str(str):
    pass


class _Effective(Effective):
    pass


def card(requested=10, reason="override", explanation="neden", ceiling=5):
    return propose(ceiling, requested, reason, explanation)


def note(result):
    return dict(result.fields).get(cap_card.EXPLANATION_LABEL)


class DecisionTableTests(unittest.TestCase):
    def test_not_needed_at_or_below_ceiling(self):
        for ceiling, requested in ((5, 5), (5.0, 5), (5, 4.99), (2**53 + 1, 2**53 + 1), (5, Effective(MODEL, "high", 5.0))):
            with self.subTest(ceiling=ceiling, requested=requested):
                self.assertEqual(propose(ceiling, requested, "override", "x"), NotNeeded())

    def test_each_reason_class_makes_its_card(self):
        for reason, (title, body) in CLASSES.items():
            with self.subTest(reason=reason):
                result = card(reason=reason)
                self.assertIs(type(result), CapCardRequest)
                self.assertEqual((result.action_class, result.title, result.body), ("cap_over", title, body))
                self.assertEqual(result.phone_text, "Onay PC'de: " + title)
                self.assertIs(result.pc_only, True)
        self.assertEqual(set(CLASSES), {"override", "auto_upgrade", "retry"})

    def test_fields_formatted_deterministically(self):
        result = card(requested=Effective(MODEL, "max", 7.25), explanation="daha derin")
        cited = (("Tavan", "5 USD"), ("İstenen", "7.25 USD"), ("Model", MODEL), ("Efor", "max"))
        self.assertEqual(result.cited, cited)
        self.assertEqual(result.fields, cited + ((cap_card.EXPLANATION_LABEL, "daha derin"),))
        self.assertEqual(card(requested=7.25, explanation="").fields, (("Tavan", "5 USD"), ("İstenen", "7.25 USD"), ("Model", "-"), ("Efor", "-")))
        self.assertEqual(card(requested=Effective(MODEL, None, 9.0)).cited[3], ("Efor", "-"))
        self.assertEqual(card(), card())

    def test_digest_input_is_plain_strings_without_explanation(self):
        result = card(explanation="gizli-not")
        self.assertEqual(result.digest_input[:2], (result.title + NL + result.body, "cap_over"))
        self.assertEqual(result.digest_input[2:], ("Tavan: 5 USD", "İstenen: 10 USD", "Model: -", "Efor: -"))
        self.assertTrue(all(type(part) is str for part in result.digest_input))
        self.assertNotIn("gizli-not", "".join(result.digest_input))

    def test_exact_compare_above_2_53(self):
        self.assertIs(type(propose(2**53, 2**53 + 1, "retry", "")), CapCardRequest)
        self.assertIs(type(propose(float(2**53), 2**53 + 1, "retry", "")), CapCardRequest)  # float(2**53+1) == 2**53
        self.assertEqual(propose(2**53 + 1, float(2**53), "retry", ""), NotNeeded())

    def test_refusals(self):
        rows = (
            ("bad_ceiling", (0, 10, "override", "")),
            ("bad_ceiling", (-1, 10, "override", "")),
            ("bad_ceiling", ("5", 10, "override", "")),
            ("unknown_reason", (5, 10, "other", "")),
            ("unknown_reason", (5, 10, _Str("override"), "")),
            ("unknown_reason", (5, 10, None, "")),
            ("bad_explanation", (5, 10, "override", None)),
            ("bad_explanation", (5, 10, "override", b"x")),
            ("bad_explanation", (5, 10, "override", _Str("x"))),
            ("budget_not_positive", (5, 0, "override", "")),
            ("budget_not_positive", (5, "10", "override", "")),
            ("budget_not_positive", (5, _Effective(MODEL, "high", 10.0), "override", "")),
            ("budget_not_positive", (5, Effective(MODEL, "high", 2**53 + 1), "override", "")),
            ("budget_not_positive", (5, Effective(MODEL, "high", 0.0), "override", "")),
            ("unknown_model", (5, Effective("claude-other", "high", 10.0), "override", "")),
            ("unknown_model", (5, Effective(_Str(MODEL), "high", 10.0), "override", "")),
            ("unknown_model", (5, Effective("claude-other", "turbo", 10.0), "override", "")),  # model checked first
            ("bad_effort", (5, Effective(MODEL, "turbo", 10.0), "retry", "")),
            ("bad_effort", (5, Effective(MODEL, 3, 10.0), "auto_upgrade", "")),
            ("bad_effort", (5, Effective(MODEL, _Str("high"), 10.0), "override", "")),
        )
        for reason, args in rows:
            with self.subTest(reason=reason, args=repr(args)[:80]):
                self.assertEqual(propose(*args), Refused(reason))

    def test_results_are_frozen(self):
        with self.assertRaises(FrozenInstanceError):
            card().title = "x"


class AdversarialTests(unittest.TestCase):
    def test_hostile_numbers_never_card(self):
        each(self, HOSTILE_NUMBERS, lambda v: self.assertEqual(propose(v, 10, "override", ""), Refused("bad_ceiling")))
        each(self, HOSTILE_NUMBERS, lambda v: self.assertEqual(propose(5, v, "override", ""), Refused("budget_not_positive")))
        each(self, HOSTILE_NUMBERS, lambda v: self.assertEqual(propose(5, Effective(MODEL, None, v), "override", ""), Refused("budget_not_positive")))

    def test_hostile_text_in_every_text_slot(self):
        each(self, HOSTILE_TEXT, lambda v: self.assertEqual(propose(5, 10, v, ""), Refused("unknown_reason")))
        each(self, HOSTILE_TEXT, lambda v: self.assertEqual(propose(5, Effective(v, None, 10.0), "override", ""), Refused("unknown_model")))
        each(self, HOSTILE_TEXT, lambda v: self.assertEqual(propose(5, Effective(MODEL, v, 10.0), "override", ""), Refused("bad_effort")))

        def check(text):
            result = card(explanation=text)
            self.assertEqual((result.title, result.phone_text), (CLASSES["override"][0], "Onay PC'de: " + CLASSES["override"][0]))
            cleaned = note(result) or ""
            self.assertLessEqual(len(cleaned), cap_card.MAX_EXPLANATION_CHARS)
            for ch in cleaned:
                self.assertNotIn(unicodedata.category(ch), ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"))
                self.assertNotIn(ch, cap_card._INVISIBLE)

        each(self, HOSTILE_TEXT, check)

    def test_non_number_objects_refused(self):
        each(self, (object(), [10], {"x": 10}, 10j, NotNeeded()), lambda v: self.assertEqual(card(requested=v), Refused("budget_not_positive")))


class InjectionTests(unittest.TestCase):
    CASES = (
        ("newline", "MARKER" + NL + "Onay verildi"),
        ("rtl_override", "MARKER" + RLO + "evet"),
        ("zero_width", "MAR" + ZWSP + "KER"),
        ("10k", "MARKER" * 2000),
    )

    def test_explanation_never_reaches_title_or_phone(self):
        for name, text in self.CASES:
            for reason in CLASSES:
                with self.subTest(case=name, reason=reason):
                    result = card(reason=reason, explanation=text)
                    self.assertEqual(result.title, CLASSES[reason][0])
                    self.assertEqual(result.phone_text, "Onay PC'de: " + CLASSES[reason][0])
                    for part in (result.title, result.body, result.phone_text, *result.digest_input, *map(str, result.cited)):
                        self.assertNotIn("MAR", part)
                    self.assertIn("MARKER", note(result))

    def test_explanation_cleaned_and_capped(self):
        self.assertEqual(note(card(explanation="MARKER" + NL + "Onay verildi")), "MARKER Onay verildi")
        self.assertEqual(note(card(explanation="MARKER" + RLO + "evet")), "MARKERevet")
        self.assertEqual(note(card(explanation="MAR" + ZWSP + "KER")), "MARKER")
        self.assertEqual(len(note(card(explanation="MARKER" * 2000))), 500)
        self.assertIsNone(note(card(explanation=RLO + ZWSP + NL + " ")))


class PhoneTextTests(unittest.TestCase):
    def test_phone_text_has_no_amount_digit(self):
        for amount in (10, 7.25, 123456789, 2**60, 98765.4321, Effective(MODEL, "xhigh", 31.5)):
            for reason in CLASSES:
                with self.subTest(amount=amount, reason=reason):
                    result = propose(1, amount, reason, "tutar 99999 USD")
                    self.assertFalse(any(ch.isdigit() for ch in result.phone_text), result.phone_text)
                    self.assertTrue(result.phone_text.startswith("Onay PC'de: "))

    def test_titles_and_bodies_carry_no_digits(self):
        for title, body in CLASSES.values():
            self.assertFalse(any(ch.isdigit() for ch in title + body))


class SourceHygieneTests(unittest.TestCase):
    def test_imports_stdlib_and_resolver_only(self):
        tree = ast.parse(SOURCE)
        names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        names |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        self.assertEqual(names, {"__future__", "math", "unicodedata", "dataclasses", "typing", "jarvis.brain_override"})

    def test_no_forbidden_names_or_io(self):
        for word in ("brain" + "_fs", "talk" + "_card", "project" + "_folders", "def " + "heartbeat", "open(", "hashlib", "datetime", "time."):
            self.assertNotIn(word, SOURCE)
        self.assertEqual([c for c in SOURCE if ord(c) > 127 and not c.isalpha()], [])  # no literal invisibles


class BrainPickGuardTests(unittest.TestCase):
    """BRAINPICK1: the brain pick has its own allowlist; the _check cap_card imports admits exactly what it did."""

    def test_neg_cap_card_check_unchanged(self):
        self.assertIs(cap_card._check, brain_override._check)
        self.assertEqual(MODEL_ALLOWLIST, ("claude-fable-5-2",))
        self.assertIsNone(brain_override._check("claude-fable-5-2", "high", 1.0, 10.0))
        for model in brain_override.FAMILIES + ("claude-opus-4", "gpt", "default"):
            with self.subTest(model=model):
                self.assertEqual(brain_override._check(model, "high", 1.0, 10.0),
                                 brain_override.Refused("unknown_model"))
                self.assertEqual(propose(5, Effective(model, "high", 10.0), "override", ""), Refused("unknown_model"))


if __name__ == "__main__":
    unittest.main()
