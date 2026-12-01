"""N6-10: receipts bind to runner-signed invocation records (G09, G11, R06).

Negative first. No clock, no subprocess, no database: CheckResult is built
directly and every record is signed with a test key.
"""

import hashlib
import json
import unittest

from jarvis.work_checks import CheckRefused, CheckResult, invocation_record
from jarvis.work_evidence import (
    FAIL, INVALID, NOT_RUN, PARTIAL, PASS, EvidenceReceipt, InvocationRecord,
    receipt_verdict,
)
from jarvis.work_evidence import APPROVE, REJECT, SignedReview, bind_receipt

KEY = b"runner-key-for-tests"
SHA = "a" * 40
OTHER = "b" * 40
DIFF = hashlib.sha256(b"judged diff").hexdigest()  # work_ports.evidence diff_sha form
TESTS = ("python", "-m", "unittest", "tests.test_x")
LINT = ("ruff", "check", "jarvis")
REQUIRED = {"tests": TESTS, "lint": LINT}
# work_ports.evidence shape: one " ".join(resolved argv) per check result.
RECEIPT_ARGV = (" ".join(("C:/Python/python.exe", *TESTS[1:])), " ".join(LINT))
EMPTY_DIFF = hashlib.sha256(b"").hexdigest()
FILES = ("jarvis/x.py",)
DEFAULT = object()


def signed(check_id="tests", argv=TESTS, sha=SHA, exit_code=0, key=KEY):
    return InvocationRecord(check_id, argv, sha, exit_code).sign(key)


def both(**changes):
    return [signed("tests", TESTS, **changes), signed("lint", LINT, **changes)]


def judge(records, *, required=REQUIRED, sha=SHA, changed=FILES, committed=FILES, key=KEY,
          dirty=()):
    return receipt_verdict(required, records, sha, key=key, changed_files=changed,
                           commit_files=committed, dirty_paths=dirty)


def resign(record_json, **payload_changes):
    envelope = json.loads(record_json)
    envelope["record"].update(payload_changes)
    return json.dumps(envelope)


class N6ReceiptTests(unittest.TestCase):
    def assert_not_pass(self, records, **kw):
        result = judge(records, **kw)
        self.assertNotEqual(result.verdict, PASS)
        return result

    def test_neg_report_text_pass_without_record_is_not_pass(self):
        for text in ("PASS", "STATUS: PASS", '{"verdict":"PASS"}', ""):
            with self.subTest(text=text):
                self.assert_not_pass([text, *both()])
                self.assert_not_pass(text)
        result = judge([])
        self.assertEqual(result.verdict, NOT_RUN)
        self.assertEqual(result.checks, {"tests": NOT_RUN, "lint": NOT_RUN})

    def test_neg_partial_commit_is_not_pass(self):
        self.assertEqual(judge(both(sha=OTHER)).verdict, PARTIAL)
        mixed = judge([signed("tests"), signed("lint", LINT, sha=OTHER)])
        self.assertEqual(mixed.verdict, PARTIAL)
        self.assertEqual(mixed.checks, {"tests": PASS, "lint": PARTIAL})
        outside = judge(both(), changed=FILES + ("jarvis/extra.py",))
        self.assertEqual(outside.verdict, PARTIAL)
        self.assertIn("jarvis/extra.py", " ".join(outside.reasons))
        for bad in ("jarvis/x.py", None, 3):
            with self.subTest(changed=bad):
                self.assertEqual(judge(both(), changed=bad).verdict, INVALID)

    def test_neg_missing_required_check_is_not_run(self):
        result = judge([signed("tests")])
        self.assertEqual(result.verdict, NOT_RUN)
        self.assertEqual(result.checks, {"tests": PASS, "lint": NOT_RUN})
        self.assertIn("lint: no record", result.reasons)
        # A record for a check nobody asked for does not stand in for one.
        self.assertEqual(judge([signed("tests"), signed("extra", LINT)]).verdict, NOT_RUN)

    def test_neg_no_checks_at_all_is_refused(self):
        for required in ({}, [], None, {"tests": ()}, {"": TESTS}, {"tests": "python"}):
            with self.subTest(required=required), self.assertRaises(ValueError):
                judge(both(), required=required)
        for sha in ("A" * 40, "a" * 39, "g" * 40, "", None):
            with self.subTest(final_sha=sha), self.assertRaises(ValueError):
                judge(both(), sha=sha)
        for key in (b"", "runner-key-for-tests", None):
            with self.subTest(key=key), self.assertRaises(ValueError):
                judge(both(), key=key)

    def test_neg_record_for_another_sha_is_not_pass(self):
        for sha in (OTHER, "a" * 64):
            with self.subTest(sha=sha):
                self.assertEqual(judge(both(sha=sha)).verdict, PARTIAL)
        for sha in ("A" * 40, "a" * 12, "z" * 40):
            with self.subTest(sha=sha), self.assertRaises(ValueError):
                signed(sha=sha)

    def test_neg_malformed_record_is_not_pass(self):
        good = signed()
        envelope = json.loads(good)
        plain = hashlib.sha256(InvocationRecord("lint", LINT, SHA, 0)
                               .canonical_json().encode()).hexdigest()
        receipt = EvidenceReceipt("a" * 64, SHA, TESTS, 0, "c" * 64, {}, "PASS")
        variants = {
            "not json": "{",
            "dict": envelope,
            "none": None,
            "bytes": good.encode(),
            "int": 0,
            "evidence receipt": receipt,
            "evidence receipt json": receipt.to_json(),
            "extra field": json.dumps({**envelope, "x": 1}),
            "missing hmac": json.dumps({"record": envelope["record"]}),
            "extra record field": resign(good, verdict="PASS"),
            "duplicate key": good.replace('{"hmac"', '{"hmac":"0","hmac"', 1),
            "hmac not str": json.dumps({**envelope, "hmac": 1}),
            "hmac non ascii": json.dumps({**envelope, "hmac": "é" * 64}),
            "plain digest": json.dumps({"record": json.loads(
                InvocationRecord("lint", LINT, SHA, 0).canonical_json()), "hmac": plain}),
            "other key": signed("lint", LINT, key=b"worker-key"),
            "field changed": resign(signed(exit_code=1), exit_code=0),
            "sha changed": resign(signed(sha=OTHER), commit_sha=SHA),
            "exit true": resign(good, exit_code=True),
            "exit str": resign(good, exit_code="0"),
            "exit float": resign(good, exit_code=0.0),
            "argv str": resign(good, argv="python"),
            "argv empty": resign(good, argv=[]),
            "id empty": resign(good, check_id=""),
        }
        for name, record in variants.items():
            with self.subTest(name):
                result = judge([record, *both()])
                self.assertEqual(result.verdict, INVALID)
                self.assertTrue(result.reasons)

    def test_neg_malformed_record_marks_only_its_own_check(self):
        # N6-HARD2 H3: a bad record makes only the check it names INVALID; a missing
        # check stays NOT_RUN; a valid one keeps PASS; the verdict is never PASS.
        bad_lint = resign(signed("lint", LINT, exit_code=1), exit_code=0)
        for records in ([bad_lint, signed("tests")], [signed("tests"), bad_lint]):
            with self.subTest(order=records.index(bad_lint)):
                result = judge(records)
                self.assertEqual(result.verdict, INVALID)
                self.assertEqual(result.checks, {"tests": PASS, "lint": INVALID})
        for junk in ("{", None, 0, json.dumps({"record": {"check_id": ["lint"]}}),
                     json.dumps({"record": {"check_id": "extra"}, "hmac": "0"})):
            with self.subTest(junk=junk):
                result = judge([junk, signed("tests")])
                self.assertEqual(result.verdict, INVALID)
                self.assertEqual(result.checks, {"tests": PASS, "lint": NOT_RUN})
        # A forged record cannot be cleared by an honest record for the same check after it.
        result = judge([bad_lint, signed("lint", LINT), signed("tests")])
        self.assertEqual((result.verdict, result.checks["lint"]), (INVALID, INVALID))

    def test_neg_forged_record_fails_authentication_alone(self):
        # Each forgery is judged with no second record for its check id, so
        # only the HMAC check can stop it (CDX-N6-10 F1).
        plain = hashlib.sha256(InvocationRecord("lint", LINT, SHA, 0)
                               .canonical_json().encode()).hexdigest()
        forged = {
            "other key": signed("lint", LINT, key=b"worker-key"),
            "plain digest": json.dumps({"record": json.loads(
                InvocationRecord("lint", LINT, SHA, 0).canonical_json()), "hmac": plain}),
            "field changed": resign(signed(exit_code=1), exit_code=0),
            "sha changed": resign(signed(sha=OTHER), commit_sha=SHA),
        }
        honest = {"tests": signed("tests"), "lint": signed("lint", LINT)}
        for name, record in forged.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    InvocationRecord.from_signed(record, KEY)
                check_id = json.loads(record)["record"]["check_id"]
                others = [r for cid, r in honest.items() if cid != check_id]
                result = judge([record, *others])
                self.assertNotEqual(result.verdict, PASS)
                self.assertEqual(result.checks[check_id], INVALID)

    def test_neg_wrong_command_duplicate_and_failed_runs(self):
        wrong = judge([signed("tests", LINT), signed("lint", LINT)])
        self.assertEqual(wrong.checks["tests"], INVALID)
        self.assertEqual(judge([*both(), signed("tests")]).verdict, INVALID)
        for code in (1, -1, None):
            with self.subTest(exit_code=code):
                self.assertEqual(judge([signed(exit_code=code), signed("lint", LINT)]).verdict, FAIL)

    def test_neg_runner_record_refuses_mismatch(self):
        def result(argv, exit_code=0, timed_out=False):
            return CheckResult(argv=argv, runner="python", exit_code=exit_code, duration_s=0.0,
                               stdout="", stderr="", truncated=False, timed_out=timed_out)
        resolved = ("C:/Python/python.exe", *TESTS[1:])
        with self.assertRaises(CheckRefused):
            invocation_record("tests", TESTS, result(("C:/py.exe", "-m", "other")), SHA, key=KEY)
        for bad_sha, bad_key in ((OTHER.upper(), KEY), (SHA, b"")):
            with self.subTest(sha=bad_sha), self.assertRaises(CheckRefused):
                invocation_record("tests", TESTS, result(resolved), bad_sha, key=bad_key)
        with self.assertRaises(CheckRefused):
            invocation_record("tests", TESTS, {"argv": resolved}, SHA, key=KEY)
        timed_out = invocation_record("tests", TESTS, result(resolved, 0, True), SHA, key=KEY)
        self.assertEqual(judge([timed_out, signed("lint", LINT)]).verdict, FAIL)

    def test_neg_dirty_owned_file_after_commit_is_partial_commit(self):
        # M2 (N6NOTRUN1): a commit exists and every check passed, but an owned file is still dirty.
        for dirty in (["jarvis/x.py"], ("tests/new_untracked.py",), {"jarvis/x.py", "jarvis/y.py"}):
            with self.subTest(dirty=dirty):
                result = judge(both(), dirty=dirty)
                self.assertEqual(result.verdict, PARTIAL)
                self.assertEqual(result.checks, {"tests": PASS, "lint": PASS})
                self.assertTrue(any(r.startswith("partial_commit: ") and sorted(dirty)[0] in r
                                    for r in result.reasons))
        # Worse states are never lowered to PARTIAL by a dirty file.
        self.assertEqual(judge([signed(exit_code=1), signed("lint", LINT)],
                               dirty=["jarvis/x.py"]).verdict, PARTIAL)
        self.assertEqual(judge(["{", *both()], dirty=["jarvis/x.py"]).verdict, INVALID)
        for bad in ("jarvis/x.py", None, 3, [None], [""], ["a", 1], [["a"]]):
            with self.subTest(bad=bad):
                result = judge(both(), dirty=bad)
                self.assertEqual(result.verdict, INVALID)
                self.assertIn("dirty path list is malformed", result.reasons)
        with self.assertRaises(TypeError):  # no default: a caller cannot forget the input
            receipt_verdict(REQUIRED, both(), SHA, key=KEY, changed_files=FILES,
                            commit_files=FILES)

    def test_neg_exit_zero_claim_without_invocation_is_not_run(self):
        # Acceptance 1 / negative 1: a result that claims exit 0 with no signed invocation.
        claims = ({"check_id": "lint", "exit_code": 0},
                  CheckResult(argv=LINT, runner="ruff", exit_code=0, duration_s=0.0,
                              stdout="", stderr="", truncated=False, timed_out=False),
                  json.dumps({"check_id": "lint", "exit_code": 0}))
        for claim in claims:
            with self.subTest(claim=type(claim).__name__):
                result = judge([signed("tests"), claim])
                self.assertNotEqual(result.verdict, PASS)
                self.assertEqual(result.checks["lint"], NOT_RUN)
                self.assertIn("lint: no record", result.reasons)
        # argv missing: the runner refuses to sign, so no record can exist and the check stays NOT_RUN.
        with self.assertRaises(CheckRefused):
            invocation_record("tests", TESTS, CheckResult(
                argv=(), runner="python", exit_code=0, duration_s=0.0, stdout="", stderr="",
                truncated=False, timed_out=False), SHA, key=KEY)
        self.assertEqual(judge([signed("lint", LINT)]).checks["tests"], NOT_RUN)

    def test_neg_report_pass_with_one_not_run_is_not_pass(self):
        # Negative 2 / acceptance 2: one NOT_RUN blocks and the reason names the check.
        result = judge(["STATUS: PASS", signed("lint", LINT)])
        self.assertNotEqual(result.verdict, PASS)
        self.assertEqual(result.checks["tests"], NOT_RUN)
        self.assertIn("tests: no record", result.reasons)

    def test_ok_all_required_checks_recorded_on_final_sha(self):
        resolved = CheckResult(argv=("C:/Python/python.exe", *TESTS[1:]), runner="python",
                               exit_code=0, duration_s=0.0, stdout="", stderr="",
                               truncated=False, timed_out=False)
        record = invocation_record("tests", TESTS, resolved, SHA, key=KEY)
        result = judge((record, signed("lint", LINT)))
        self.assertEqual(result.verdict, PASS)
        self.assertEqual(result.checks, {"tests": PASS, "lint": PASS})
        self.assertEqual(result.reasons, ())
        self.assertEqual(InvocationRecord.from_signed(record, KEY).argv, TESTS)

    # --- G09 (R06 B2+): receipt bound to signed check records and a signed review.

    def bind(self, receipt=DEFAULT, review=DEFAULT, *, records=DEFAULT, sha=SHA, head=SHA,
             worker="worker-session", key=KEY, dirty=(), diff=DIFF, check=RECEIPT_ARGV,
             changed=FILES, committed=FILES):
        return bind_receipt(
            g09_receipt() if receipt is DEFAULT else receipt,
            g09_review() if review is DEFAULT else review,
            REQUIRED, both() if records is DEFAULT else records, sha, head, key=key,
            judged_diff_sha=diff, check_argv=check, worker_session=worker, changed_files=changed,
            commit_files=committed, dirty_paths=dirty)

    def assert_refused(self, code, **kw):
        result = self.bind(**kw)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, code)
        return result

    def test_neg_g09_fake_pass_receipt_is_refused(self):
        # A worker can rebuild a self-consistent PASS receipt; without signed records it is refused.
        self.assertTrue(EvidenceReceipt.from_json(g09_receipt()).verify())
        self.assert_refused("not_pass", records=[])
        self.assert_refused("not_pass", records=["STATUS: PASS"])
        for claim in ("COMPLETE", "BLOCKED", "pass", "FAIL", "PASS", "Passed", "PASSED",
                      "passed ", "failed", "p\u0430ssed"):  # only the producer's "passed"
            with self.subTest(claim=claim):
                self.assert_refused("receipt_mismatch", receipt=g09_receipt(verdict=claim))
        self.assert_refused("receipt_mismatch", receipt=g09_receipt(exit_code=1))
        self.assert_refused("receipt_other_check", receipt=g09_receipt(check_argv=["echo", "ok"]))

    def test_neg_g09_receipt_check_argv_is_the_callers_expected_check(self):
        # The receipt holds joined resolved argv (work_ports.evidence); only the caller's exact tuple binds.
        for check in (list(RECEIPT_ARGV), (), RECEIPT_ARGV[0], (RECEIPT_ARGV[0], b"ruff"),
                      (RECEIPT_ARGV[0], None), (RECEIPT_ARGV[0], 1), (RECEIPT_ARGV[0], ""),
                      (type("Sub", (str,), {})(RECEIPT_ARGV[0]),), None):
            with self.subTest(check=repr(check)[:60]):
                self.assert_refused("malformed", check=check)
        for check in (TESTS, tuple(REQUIRED), RECEIPT_ARGV[::-1], RECEIPT_ARGV[:1],
                      RECEIPT_ARGV + ("x",), (RECEIPT_ARGV[0] + " ", RECEIPT_ARGV[1]),
                      (RECEIPT_ARGV[0].upper(), RECEIPT_ARGV[1])):
            with self.subTest(check=repr(check)[:60]):
                self.assert_refused("receipt_other_check", check=check)
        # A receipt naming another check is refused even when the caller expects that check.
        other = ("echo ok",)
        self.assert_refused("receipt_other_check", receipt=g09_receipt(check_argv=other))
        self.assertTrue(self.bind(receipt=g09_receipt(check_argv=other), check=other).ok)

    def test_neg_g09_empty_judged_diff_is_malformed(self):
        self.assert_refused("malformed", diff=EMPTY_DIFF)
        self.assert_refused("malformed", diff=EMPTY_DIFF,
                            receipt=g09_receipt(diff_sha=EMPTY_DIFF))

    def test_neg_g09_self_review_is_refused(self):
        self.assert_refused("self_review", review=g09_review(session="worker-session"))

    def test_neg_g09_review_of_old_commit_is_refused(self):
        self.assert_refused("review_old_commit", review=g09_review(reviewed_sha=OTHER))

    def test_neg_g09_missing_or_unsigned_second_key_is_refused(self):
        result = bind_receipt(g09_receipt(), None, REQUIRED, both(), SHA, SHA, key=KEY,
                              judged_diff_sha=DIFF, check_argv=RECEIPT_ARGV,
                              worker_session="worker-session", changed_files=FILES,
                              commit_files=FILES, dirty_paths=())
        self.assertEqual((result.ok, result.code), (False, "review_missing"))
        self.assert_refused("review_invalid", review=g09_review(key=b"worker-key"))
        self.assert_refused("review_invalid", review="APPROVE")
        self.assert_refused("review_not_approved", review=g09_review(decision=REJECT))
        for decision in ("PASS", "COMPLETE", "BLOCKED"):
            with self.subTest(decision=decision):
                with self.assertRaises(ValueError):
                    SignedReview("codex", "s2", SHA, decision)
                forged = json.dumps({"review": {"provider": "codex", "session": "s2",
                                                "reviewed_sha": SHA, "decision": decision},
                                     "hmac": "0" * 64})
                self.assert_refused("review_invalid", review=forged)

    def test_neg_g09_commit_changed_before_push_is_refused(self):
        self.assert_refused("commit_changed", head=OTHER)
        self.assert_refused("receipt_other_commit", receipt=g09_receipt(diff_sha=OTHER))

    def test_neg_g09_receipt_diff_sha_is_the_judged_diff_hash(self):
        # The receipt carries sha256(judged diff) (work_ports.evidence), never the commit sha.
        self.assertNotEqual(DIFF, SHA)
        self.assert_refused("receipt_other_commit", receipt=g09_receipt(diff_sha=SHA))
        other_diff = hashlib.sha256(b"another diff").hexdigest()
        self.assert_refused("receipt_other_commit", receipt=g09_receipt(diff_sha=other_diff))
        self.assert_refused("receipt_other_commit", receipt=g09_receipt(diff_sha=DIFF.upper()))
        self.assert_refused("receipt_other_commit", diff=other_diff)
        for diff in (SHA, DIFF.upper(), DIFF[:-1], DIFF + "0", "", " " + DIFF[1:]):
            with self.subTest(diff=diff[:8]):
                self.assert_refused("malformed", diff=diff)
        self.assert_refused("not_pass", records=both(sha=OTHER))

    def test_neg_g09_worker_written_receipt_path_is_ignored(self):
        import inspect
        self.assertFalse([p for p in inspect.signature(bind_receipt).parameters if "path" in p
                          and p != "dirty_paths"])
        self.assert_refused("receipt_invalid", receipt="build/reports/receipt.json")

    def test_neg_g09_one_changed_byte_is_refused(self):
        receipt = g09_receipt()
        flipped = receipt.replace('"plan_hash":"p', '"plan_hash":"q', 1)
        self.assertNotEqual(flipped, receipt)
        self.assert_refused("receipt_invalid", receipt=flipped)
        review = g09_review()
        self.assert_refused("review_invalid", review=review.replace("codex", "codey", 1))

    def test_neg_g09_bad_types_never_raise(self):
        class Sub(str):
            pass
        bad = (None, True, 0, 10 ** 400, float("nan"), float("inf"), b"x", [], {}, Sub(SHA))
        for value in bad:
            with self.subTest(value=type(value).__name__):
                for field in ("receipt", "review", "sha", "head", "worker", "key", "records",
                              "diff", "check"):
                    result = self.bind(**{field: value})
                    self.assertFalse(result.ok)
        for required in (None, {}, {"tests": ""}, "tests"):
            result = bind_receipt(g09_receipt(), g09_review(), required, both(), SHA, SHA,
                                  key=KEY, judged_diff_sha=DIFF, check_argv=RECEIPT_ARGV,
                                  worker_session="w", changed_files=FILES,
                                  commit_files=FILES, dirty_paths=())
            self.assertFalse(result.ok)
        self.assert_refused("not_pass", dirty=("jarvis/x.py",))
        # CDX-N6ROWG09FIX2 F1/F2: path collections are exact containers of non-empty str.
        self.assert_refused("malformed", changed=b"ab", committed=b"ba")
        self.assert_refused("malformed", changed=b"x.py", committed=b"a.py,x")
        grid = memoryview(b"abcd").cast("B", (2, 2))
        paths = (b"x", bytearray(b"x"), memoryview(b"x"), grid, "jarvis/x.py", None, 0,
                 {"jarvis/x.py": 1}, iter(FILES), type("L", (list,), {})(FILES),
                 ["jarvis/x.py", b"x"], ("jarvis/x.py", None), [""], [Sub("jarvis/x.py")],
                 {b"x"}, frozenset({1}), [["jarvis/x.py"]], (grid,))
        for value in paths:
            for field in ("changed", "committed", "dirty"):
                with self.subTest(field=field, value=repr(value)[:40]):
                    self.assert_refused("malformed", **{field: value})
        self.assert_refused("malformed", changed=grid, committed=grid, dirty=grid)
        for kind in (list, tuple, set, frozenset):
            with self.subTest(kind=kind.__name__):
                self.assertTrue(self.bind(changed=kind(FILES), committed=kind(FILES)).ok)
                self.assert_refused("not_pass", changed=kind(FILES + ("y.py",)),
                                    committed=kind(FILES))

    def test_ok_g09_receipt_bound_to_signed_checks_and_review(self):
        result = self.bind()
        self.assertEqual((result.ok, result.code), (True, "bound"))
        self.assertEqual(result.verdict.verdict, PASS)
        self.assertEqual(SignedReview.from_signed(g09_review(), KEY).decision, APPROVE)


def g09_receipt(**changes):
    fields = {"plan_hash": "p" * 64, "diff_sha": DIFF, "check_argv": RECEIPT_ARGV,
              "exit_code": 0, "output_sha": "o" * 64, "base_result": {}, "verdict": "passed"}
    fields.update(changes)
    return EvidenceReceipt(**fields).to_json()


def g09_review(provider="codex", session="review-session", reviewed_sha=SHA,
               decision=APPROVE, key=KEY):
    return SignedReview(provider, session, reviewed_sha, decision).sign(key)


if __name__ == "__main__":
    unittest.main()
