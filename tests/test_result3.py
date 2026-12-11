"""RESULT3STATE1A: AC5 three-state mapping (pure; no I/O, no clock)."""

import itertools
import unittest

from jarvis.contracts import OutcomeStatus as O, VerificationStatus as V
from jarvis.job_status import Evidence
from jarvis.result3 import TEXT, Result, State, classify
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

GOOD = Evidence(test_count=3, receipt_id="deadbeef", commit="abc1234")
BAD_EVIDENCE = (
    None,
    Evidence(test_count=True, receipt_id="deadbeef", commit="abc1234"),  # bool count
    Evidence(test_count=-1, receipt_id="deadbeef", commit="abc1234"),
    Evidence(test_count=3, receipt_id="x", commit="abc1234"),  # bad receipt
    Evidence(test_count=3, receipt_id="deadbeef", commit="zz"),  # bad commit
    {"test_count": 3, "receipt_id": "deadbeef", "commit": "abc1234"},  # dict shaped like Evidence
    ("deadbeef",),
    "evidence",
    True,
)

# Literal table for unknown_outcome=False: (outcome, verification) -> (with GOOD evidence, with no evidence).
EXPECTED = {
    (O.SUCCESS, V.PASSED): (State.VERIFIED, State.UNVERIFIED),
    (O.SUCCESS, V.NOT_RUN): (State.UNVERIFIED, State.UNVERIFIED),
    (O.SUCCESS, V.INCONCLUSIVE): (State.UNVERIFIED, State.UNVERIFIED),
    (O.SUCCESS, V.FAILED): (State.N4_FAILURE, State.N4_FAILURE),
    (O.ERROR, V.PASSED): (State.N4_FAILURE, State.N4_FAILURE),
    (O.ERROR, V.NOT_RUN): (State.N4_FAILURE, State.N4_FAILURE),
    (O.ERROR, V.INCONCLUSIVE): (State.N4_FAILURE, State.N4_FAILURE),
    (O.ERROR, V.FAILED): (State.N4_FAILURE, State.N4_FAILURE),
    (O.CANCELLED, V.PASSED): (State.CANCELLED, State.CANCELLED),
    (O.CANCELLED, V.NOT_RUN): (State.CANCELLED, State.CANCELLED),
    (O.CANCELLED, V.INCONCLUSIVE): (State.CANCELLED, State.CANCELLED),
    (O.CANCELLED, V.FAILED): (State.CANCELLED, State.CANCELLED),
}


class TableTests(unittest.TestCase):
    def test_cross_product_without_flag(self):
        self.assertEqual(len(EXPECTED), len(O) * len(V))
        for (outcome, verification), (with_ev, without_ev) in EXPECTED.items():
            for evidence, want in ((GOOD, with_ev), (None, without_ev)):
                with self.subTest(o=outcome.value, v=verification.value, ev=evidence is not None):
                    self.assertEqual(classify(outcome, verification, evidence).code, want)

    def test_cross_product_with_unknown_outcome_flag_is_unknown(self):
        for outcome, verification, evidence in itertools.product(O, V, (GOOD, None)):
            with self.subTest(o=outcome.value, v=verification.value, ev=evidence is not None):
                self.assertEqual(classify(outcome, verification, evidence, unknown_outcome=True),
                                 Result(State.UNKNOWN, "Bilinmiyor"))

    def test_passed_without_evidence_is_unverified(self):
        self.assertEqual(classify(O.SUCCESS, V.PASSED, None), Result(State.UNVERIFIED, "Üretildi, doğrulanmadı"))

    def test_passed_with_evidence_is_verified(self):
        self.assertEqual(classify(O.SUCCESS, V.PASSED, GOOD), Result(State.VERIFIED, "Doğrulandı"))

    def test_failed_and_cancelled_markers_carry_no_text(self):
        self.assertEqual(classify(O.SUCCESS, V.FAILED, GOOD), Result(State.N4_FAILURE, None))
        self.assertEqual(classify(O.ERROR, V.PASSED, GOOD), Result(State.N4_FAILURE, None))
        self.assertEqual(classify(O.CANCELLED, V.PASSED, GOOD), Result(State.CANCELLED, None))

    def test_text_is_fixed_triple(self):
        self.assertEqual(TEXT, {State.VERIFIED: "Doğrulandı", State.UNVERIFIED: "Üretildi, doğrulanmadı",
                                State.UNKNOWN: "Bilinmiyor"})
        self.assertEqual([s.value for s in State], ["verified", "unverified", "unknown", "n4_failure", "cancelled"])


class MalformedTests(unittest.TestCase):
    ODD = HOSTILE_TEXT + HOSTILE_NUMBERS + (None, object(), [], {}, b"success", "success", "passed", "SUCCESS")

    def test_malformed_outcome_is_unknown(self):
        each(self, self.ODD, lambda v: self.assertEqual(classify(v, V.PASSED, GOOD).code, State.UNKNOWN))

    def test_malformed_outcome_with_failed_verification_is_unknown(self):
        each(self, self.ODD, lambda v: self.assertEqual(classify(v, V.FAILED, GOOD).code, State.UNKNOWN))

    def test_malformed_verification_on_success_is_unverified(self):
        each(self, self.ODD, lambda v: self.assertEqual(classify(O.SUCCESS, v, GOOD).code, State.UNVERIFIED))

    def test_malformed_flag_is_unknown(self):
        odd = tuple(v for v in self.ODD + (0, 1, "False") if v is not False)
        each(self, odd, lambda v: self.assertEqual(
            classify(O.SUCCESS, V.PASSED, GOOD, unknown_outcome=v).code, State.UNKNOWN))

    def test_invalid_evidence_never_verified(self):
        each(self, BAD_EVIDENCE, lambda ev: self.assertEqual(classify(O.SUCCESS, V.PASSED, ev).code, State.UNVERIFIED))

    def test_no_combination_verifies_without_valid_evidence(self):
        for outcome, verification, ev, flag in itertools.product(
                tuple(O) + (None, "success"), tuple(V) + (None, "passed"), BAD_EVIDENCE, (False, True, None)):
            with self.subTest(o=repr(outcome), v=repr(verification), ev=repr(ev)[:80], flag=flag):
                self.assertNotEqual(classify(outcome, verification, ev, unknown_outcome=flag).code, State.VERIFIED)


if __name__ == "__main__":
    unittest.main()
