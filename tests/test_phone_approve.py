"""PHONEAPPROVE1A: the phone approval policy table (K191, K159-1)."""
import inspect
import unittest

from jarvis import phone_approve as pa
from jarvis import talk_card_source
from jarvis.phone_approve import PhoneView, Refused, decide
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

KINDS = sorted(pa.PC_ONLY) + sorted(pa.PHONE_OK) + ["action_approval", "job_gate", "promotion", "", "unknown", "PLAN", " plan", "plan\u200b"]
FLAGS = (True, False, 1, None)
TITLE = "Haftal\u0131k plan"
SENTINEL = "SECRET-7f3a-do-not-echo"
PC = "Onay PC'de: "
MASKED = "[gizli içerik var; PC'de bak]"


class FakePlan(str):
    """A str subclass that compares and hashes like "plan"."""

    def __eq__(self, other):
        return True

    def __hash__(self):
        return hash("plan")


def expected(kind, masked, toggle, title=TITLE):
    """Oracle written from the spec: mask first, then kind, then PC_ONLY, then toggle."""
    if masked is True:
        return PhoneView(False, MASKED, "masked")
    if masked is not False:
        return PhoneView(False, MASKED, "mask_unknown")
    if kind in pa.PC_ONLY:
        return PhoneView(False, PC + title, "pc_only")
    if kind not in pa.PHONE_OK:
        return PhoneView(False, PC + title, "unknown_kind")
    if toggle is not True:
        return PhoneView(False, PC + title, "toggle_off")
    return PhoneView(True, title, "phone_ok")


class TableTests(unittest.TestCase):
    def test_full_table_every_kind_masked_toggle(self):
        for kind in KINDS:
            for masked in FLAGS:
                for toggle in FLAGS:
                    with self.subTest(kind=kind, masked=masked, toggle=toggle):
                        self.assertEqual(decide(kind, masked, toggle, TITLE), expected(kind, masked, toggle))

    def test_literal_rows(self):
        self.assertEqual(decide("plan", False, True, TITLE), PhoneView(True, TITLE, "phone_ok"))
        self.assertEqual(decide("plan", False, False, TITLE), PhoneView(False, PC + TITLE, "toggle_off"))
        for kind in ("action_approval", "job_gate", "promotion"):  # CROSSREV1 F6: the card source takes them at the PC only
            self.assertEqual(decide(kind, False, True, TITLE), PhoneView(False, PC + TITLE, "unknown_kind"), kind)
        self.assertEqual(decide("cap_over", False, True, TITLE), PhoneView(False, PC + TITLE, "pc_only"))
        self.assertEqual(decide("nope", False, True, TITLE), PhoneView(False, PC + TITLE, "unknown_kind"))
        self.assertEqual(decide("plan", True, True, TITLE), PhoneView(False, MASKED, "masked"))
        self.assertEqual(decide("plan", 0, True, TITLE), PhoneView(False, MASKED, "mask_unknown"))

    def test_buttons_only_for_phone_ok_unmasked_toggle_on(self):
        for kind in KINDS:
            for masked in FLAGS:
                for toggle in FLAGS:
                    view = decide(kind, masked, toggle, TITLE)
                    allowed = kind in pa.PHONE_OK and masked is False and toggle is True
                    with self.subTest(kind=kind, masked=masked, toggle=toggle):
                        self.assertEqual(view.buttons, allowed)


class PcOnlyTests(unittest.TestCase):
    def test_no_pc_only_kind_ever_yields_buttons(self):
        for kind in sorted(pa.PC_ONLY):
            for toggle in FLAGS:
                with self.subTest(kind=kind, toggle=toggle):
                    self.assertEqual(decide(kind, False, toggle, TITLE), PhoneView(False, PC + TITLE, "pc_only"))
                for masked in FLAGS:
                    with self.subTest(kind=kind, toggle=toggle, masked=masked):
                        self.assertFalse(decide(kind, masked, toggle, TITLE).buttons)

    def test_kind_tables_are_disjoint_and_fixed(self):
        self.assertEqual(pa.PC_ONLY, {"cap_over", "admin_task", "wide_envelope_start"})
        self.assertEqual(pa.PHONE_OK, {"plan"})
        self.assertFalse(pa.PC_ONLY & pa.PHONE_OK)

    def test_every_phone_kind_is_taken_from_telegram_by_the_card_source(self):
        for kind in sorted(pa.PHONE_OK):
            with self.subTest(kind=kind):
                tap = {"card_id": "c1", "choice": "approve", "source": "telegram", "sequence": 1}
                self.assertEqual(talk_card_source.check_tap({"card_id": "c1", "card_class": kind}, tap),
                                 talk_card_source.Decision(talk_card_source.ALLOW))


class BoolIsNotIntTests(unittest.TestCase):
    def test_non_bool_mask_is_mask_unknown(self):
        bad = [v for v in HOSTILE_NUMBERS if type(v) is not bool] + [1, 0, "True", "false", [], {}]
        each(self, bad, lambda v: self.assertEqual(decide("plan", v, True, TITLE),
                                                   PhoneView(False, MASKED, "mask_unknown")))

    def test_non_bool_toggle_is_toggle_off(self):
        bad = [v for v in HOSTILE_NUMBERS if type(v) is not bool] + [1, "True", "yes", [True], {}]
        each(self, bad, lambda v: self.assertEqual(decide("plan", False, v, TITLE),
                                                   PhoneView(False, PC + TITLE, "toggle_off")))


class KindTypeTests(unittest.TestCase):
    def test_wrong_type_or_subclass_kind_is_unknown(self):
        bad = [None, 1, True, b"plan", ["plan"], {"plan": 1}, ("plan",), FakePlan("plan"), FakePlan("cap_over")]
        each(self, bad, lambda v: self.assertEqual(decide(v, False, True, TITLE),
                                                   PhoneView(False, PC + TITLE, "unknown_kind")))

    def test_hostile_text_kinds_are_unknown(self):
        each(self, HOSTILE_TEXT, lambda v: self.assertEqual(decide(v, False, True, TITLE).reason, "unknown_kind"))


class TitleTests(unittest.TestCase):
    def test_masked_card_never_echoes_its_title(self):
        for kind in KINDS:
            for masked in (True, 1, None, 0, "False"):
                for toggle in FLAGS:
                    view = decide(kind, masked, toggle, "x " + SENTINEL + " y")
                    with self.subTest(kind=kind, masked=masked, toggle=toggle):
                        self.assertNotIn(SENTINEL, view.text)
                        self.assertNotIn("x ", view.text)
                        self.assertEqual(view.text, MASKED)
                        self.assertFalse(view.buttons)

    def test_non_str_title_is_refused(self):
        each(self, [None, b"t", 1, True, ["t"], FakePlan("t")],
             lambda v: self.assertEqual(decide("plan", False, True, v), Refused("title_type")))

    def test_adversarial_titles_are_stripped_and_capped(self):
        cases = {
            "a\nb": "ab",
            "a\r\nX-Injected: 1": "aX-Injected: 1",
            "a\u202eb": "ab",
            "a\u200bb\u2028c\u2029": "abc",
            "do\u3164ra\ufe0f": "dora",
        }
        for raw, clean in cases.items():
            with self.subTest(raw=repr(raw)):
                self.assertEqual(decide("plan", False, True, raw), PhoneView(True, clean, "phone_ok"))
                self.assertEqual(decide("cap_over", False, True, raw).text, PC + clean)
        long = decide("admin_task", False, True, "A" * 10_000)
        self.assertEqual(long.text, PC + "A" * pa.TITLE_MAX)
        self.assertEqual(decide("plan", False, True, "\u200b" * 100 + "B" * 100).text, "B" * pa.TITLE_MAX)

    def test_hostile_text_titles_never_carry_invisible_or_control_chars(self):
        def check(raw):
            view = decide("plan", False, True, raw)
            self.assertTrue(view.buttons)
            self.assertLessEqual(len(view.text), pa.TITLE_MAX)
            for c in view.text:
                self.assertFalse(pa.unicodedata.category(c)[0] == "C" or ord(c) in pa._IGNORABLE, repr(c))
        each(self, HOSTILE_TEXT, check)

    def test_turkish_combining_marks_survive(self):
        self.assertEqual(decide("plan", False, True, "I\u0307 \u0130\u0323 \u0131").text, "I\u0307 \u0130\u0323 \u0131")


class PublicSurfaceTests(unittest.TestCase):
    """PHONEAPPROVE1AFIX (CLREV F1): no public function raises on untrusted input (typed refusal instead)."""

    HOSTILE = HOSTILE_NUMBERS + HOSTILE_TEXT + (b"t", ["ab"], {"a": 1}, (), object(), FakePlan("plan"))

    def public_functions(self):
        return [f for name, f in inspect.getmembers(pa, inspect.isfunction)
                if not name.startswith("_") and f.__module__ == pa.__name__]

    def test_only_decide_is_public(self):
        self.assertEqual([f.__name__ for f in self.public_functions()], ["decide"])

    def test_no_public_function_raises_on_any_argument(self):
        valid = {"card_kind": "plan", "masked": False, "phone_toggle_on": True, "title": TITLE}
        for f in self.public_functions():
            params = list(inspect.signature(f).parameters)
            for pos in params:
                def check(v, f=f, pos=pos):
                    args = {p: (v if p == pos else valid.get(p, v)) for p in params}
                    self.assertIsInstance(f(**args), (PhoneView, Refused))
                    self.assertIsInstance(f(*[v] * len(params)), (PhoneView, Refused))
                with self.subTest(function=f.__name__, arg=pos):
                    each(self, self.HOSTILE, check)


if __name__ == "__main__":
    unittest.main()
