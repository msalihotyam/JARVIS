"""JOBREGPOL1: supplementary variation selectors (U+E0100-U+E01EF) render blank like U+FE00-U+FE0F."""
import unittest

from jarvis import job_registry as jr
from tests.adversarial import each


def made(title):
    return jr.make_job("a", "speech", title, "running", None, True, 1, None)


BAD = jr.Refused("bad title")


class SupplementaryVariationSelectorTests(unittest.TestCase):
    def test_baseline_fe00_is_refused(self):
        self.assertEqual(made("\ufe00"), BAD)
        self.assertEqual(made("\ufe00 "), BAD)

    def test_selector_only_titles_are_refused(self):  # acceptance: E0100 alone, E01EF alone, E0100 + space
        each(self, ("\U000e0100", "\U000e01ef", "\U000e0100 ", " \U000e0100", "\U000e0100\U000e01ef"),
             lambda v: self.assertEqual(made(v), made("\ufe00")))

    def test_whole_range_is_refused_and_bounds_are_exact(self):
        for c in range(0xE0100, 0xE01F0):
            self.assertEqual(made(chr(c)), BAD, hex(c))
        # Neighbours outside the range are category C (Cn): refused by the existing rule, not by the new set.
        for c in (0xE00FF, 0xE01F0):
            self.assertNotIn(chr(c), jr._INVISIBLE)
            self.assertEqual(made(chr(c)), BAD, hex(c))

    def test_visible_text_parity_with_fe00(self):  # acceptance: same treatment as visible + U+FE00 today
        for fe, sup in (("a\ufe00", "a\U000e0100"), ("\ufe00a", "\U000e0100a"), ("a\ufe0fb", "a\U000e01efb")):
            self.assertEqual(made(sup) == BAD, made(fe) == BAD)
            self.assertEqual(made(sup), made(fe))

    def test_build_view_refuses_selector_title(self):
        record = jr.Job("a", "speech", "\U000e0100", "running", None, True, 1, None)
        self.assertEqual(jr.build_view([record]), BAD)

    def test_plain_titles_still_accepted(self):
        self.assertIsInstance(made("Hesap özeti"), jr.Job)


if __name__ == "__main__":
    unittest.main()
