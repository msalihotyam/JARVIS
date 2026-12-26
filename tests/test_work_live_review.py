"""AC2LIVEREVPORT1: the review port holds checks, regression and counters for review_slice."""

import unittest
from pathlib import Path
from unittest import mock

from jarvis.work_checks import CheckResult
from jarvis.work_live_review import LiveReview
from jarvis.work_regress import RegressionVerdict
from jarvis.write_stage import Stage
from tests import test_work_ports
from tests.test_work_review import DIFF, GREEN, PASSED, FakeReviewer, _review

STAGE = Stage(Path("t"), Path("s/one"), "jarvis/one", "b" * 40)
OTHER = Stage(Path("t"), Path("s/two"), "jarvis/two", "b" * 40)
RED = CheckResult(("python", "-m", "unittest"), "unittest", 1, 1.0, "FAILED", "", False, False)
MAJOR = ("MAJOR", "jarvis/thing.py", 10, "off by one")


def live(worker, **overrides):
    kwargs = dict(writer="claude", reviewer="codex", worker=worker, brief="THE-BRIEF", spec="THE-SPEC",
                  revisions=0, sessions_used=0, session_cap=10, max_polls=3, sleep=lambda s: None)
    kwargs.update(overrides)
    return LiveReview(**kwargs)


def judge(port, stage=STAGE, results=(GREEN,), verdict=PASSED):
    """One check run and its regression verdict through the wrapped ports, as the driver does it."""
    got = port.wrap_checks(lambda s: results)(stage)
    return got, port.wrap_regress(lambda r: verdict)(tuple(got))


class RefusalTests(unittest.TestCase):
    def assertBlocked(self, decision, outcome, reason, sessions=0):
        self.assertEqual((decision.outcome, decision.reason, decision.sessions_used), (outcome, reason, sessions))

    def test_no_checks_yet_blocks(self):
        worker = FakeReviewer(_review("PASS"))
        self.assertBlocked(live(worker).review(STAGE, DIFF), "checks_failed", "no_checks")
        self.assertEqual(worker.tasks, [])

    def test_no_regression_yet_blocks(self):
        worker = FakeReviewer(_review("PASS"))
        port = live(worker)
        port.wrap_checks(lambda s: (GREEN,))(STAGE)
        self.assertBlocked(port.review(STAGE, DIFF), "checks_failed", "no_checks")
        self.assertEqual(worker.tasks, [])

    def test_checks_of_another_stage_block(self):
        worker = FakeReviewer(_review("PASS"))
        for stage in (OTHER, None, "s/one"):
            port = live(worker)
            judge(port)
            self.assertBlocked(port.review(stage, DIFF), "checks_failed", "checks_of_another_stage")
        self.assertEqual(worker.tasks, [])

    def test_red_checks_or_regression_block(self):
        worker = FakeReviewer(_review("PASS"))
        failed = RegressionVerdict(False, frozenset({"t.T.x"}), ("new_failures",))
        for held in (dict(results=(GREEN, RED)), dict(results=()), dict(verdict=failed), dict(verdict=True)):
            port = live(worker)
            judge(port, **held)
            self.assertBlocked(port.review(STAGE, DIFF), "checks_failed", "core_checks_not_passed")
        self.assertEqual(worker.tasks, [])

    def test_held_checks_are_used_once(self):
        worker = FakeReviewer(_review("PASS"))
        port = live(worker)
        judge(port)
        self.assertEqual(port.review(STAGE, DIFF).outcome, "accepted")
        self.assertBlocked(port.review(STAGE, DIFF), "checks_failed", "no_checks", sessions=1)
        self.assertEqual(len(worker.tasks), 1)

    def test_failed_check_run_drops_the_older_results(self):
        port = live(FakeReviewer(_review("PASS")))
        judge(port)
        with self.assertRaises(OSError):
            port.wrap_checks(mock.Mock(side_effect=OSError))(STAGE)
        self.assertBlocked(port.review(STAGE, DIFF), "checks_failed", "no_checks")

    def test_new_check_run_drops_the_older_verdict(self):
        port = live(FakeReviewer(_review("PASS")))
        judge(port)
        port.wrap_checks(lambda s: (GREEN,))(STAGE)
        self.assertBlocked(port.review(STAGE, DIFF), "checks_failed", "no_checks")

    def test_failed_regression_run_drops_the_older_verdict(self):
        port = live(FakeReviewer(_review("PASS")))
        judge(port)
        with self.assertRaises(OSError):
            port.wrap_regress(mock.Mock(side_effect=OSError))((GREEN,))
        self.assertBlocked(port.review(STAGE, DIFF), "checks_failed", "no_checks")

    def test_verdict_on_other_results_is_not_held(self):
        for results in ((GREEN, GREEN), (), None, 5):
            port = live(FakeReviewer(_review("PASS")))
            port.wrap_checks(lambda s: (GREEN,))(STAGE)
            self.assertIs(port.wrap_regress(lambda r: PASSED)(results), PASSED)
            self.assertBlocked(port.review(STAGE, DIFF), "checks_failed", "no_checks")

    def test_verdict_without_checks_is_not_held(self):
        port = live(FakeReviewer(_review("PASS")))
        self.assertIs(port.wrap_regress(lambda r: PASSED)((GREEN,)), PASSED)
        self.assertBlocked(port.review(STAGE, DIFF), "checks_failed", "no_checks")

    def test_results_that_are_no_list_are_not_held(self):
        for results in (None, 5, "OK", {GREEN: 1}):
            port = live(FakeReviewer(_review("PASS")))
            self.assertIs(port.wrap_checks(lambda s: results)(STAGE), results)
            port.wrap_regress(lambda r: PASSED)((GREEN,))
            self.assertBlocked(port.review(STAGE, DIFF), "checks_failed", "no_checks")

    def test_same_provider_refused(self):
        worker = FakeReviewer(_review("PASS"), provider="claude")
        port = live(worker, reviewer="claude")
        judge(port)
        self.assertBlocked(port.review(STAGE, DIFF), "review_failed", "same_provider")
        self.assertEqual(worker.tasks, [])

    def test_bad_input_is_a_typed_refusal(self):
        for overrides, diff, code in [
                (dict(writer="gpt"), DIFF, "writer_unknown"), (dict(worker=None), DIFF, "worker_provider_mismatch"),
                (dict(brief=None), DIFF, "input_invalid"), (dict(spec=b"x"), DIFF, "input_invalid"),
                (dict(revisions=True), DIFF, "counter_invalid"), (dict(sessions_used=-1), DIFF, "counter_invalid"),
                (dict(session_cap="9"), DIFF, "counter_invalid"), ({}, "  ", "diff_empty"), ({}, None, "diff_empty")]:
            worker = FakeReviewer(_review("PASS"))
            port = live(**{"worker": worker, **overrides})
            judge(port)
            decision = port.review(STAGE, diff)
            self.assertEqual((decision.outcome, decision.reason), ("review_failed", code), overrides)
            self.assertEqual(worker.tasks, [])

    def test_unexpected_error_blocks_and_counts_the_session(self):
        port = live(FakeReviewer(_review("PASS")), writer=[])  # unhashable: a TypeError inside the gate
        judge(port)
        self.assertBlocked(port.review(STAGE, DIFF), "review_failed", "review_error", sessions=1)
        self.assertEqual(port.sessions_used, 1)

    def test_unexpected_error_with_a_bad_counter_does_not_raise(self):
        port = live(FakeReviewer(_review("PASS")), writer=[], sessions_used=None)
        judge(port)
        self.assertBlocked(port.review(STAGE, DIFF), "review_failed", "review_error", sessions=None)

    def test_session_cap_blocks(self):
        worker = FakeReviewer(_review("PASS"))
        port = live(worker, session_cap=1)
        judge(port)
        self.assertEqual(port.review(STAGE, DIFF).outcome, "accepted")
        judge(port)
        self.assertBlocked(port.review(STAGE, DIFF), "blocked:budget", "session_budget", sessions=1)
        self.assertEqual(len(worker.tasks), 1)

    def test_reviewer_error_blocks(self):
        worker = FakeReviewer(_review("PASS"))
        worker.start = mock.Mock(side_effect=OSError("secret path"))
        port = live(worker)
        judge(port)
        self.assertBlocked(port.review(STAGE, DIFF), "review_failed", "reviewer_error", sessions=1)
        self.assertEqual(port.sessions_used, 1)


class PassTests(unittest.TestCase):
    def test_revise_goes_back_as_finding(self):
        port = live(FakeReviewer(_review("CHANGES_REQUIRED", MAJOR)))
        for attempt in (1, 2):
            judge(port)
            decision = port.review(STAGE, DIFF)
            self.assertEqual((decision.outcome, decision.revisions, decision.sessions_used),
                             ("revise", attempt, attempt))
            self.assertEqual([(f.severity, f.file, f.line, f.text) for f in decision.blocking], [MAJOR])
        self.assertEqual((port.revisions, port.sessions_used), (2, 2))

    def test_revision_cap_is_reached_over_several_reviews(self):
        port = live(FakeReviewer(_review("CHANGES_REQUIRED", MAJOR)), revisions=4)
        outcomes = []
        for _ in range(2):
            judge(port)
            outcomes.append(port.review(STAGE, DIFF).outcome)
        self.assertEqual(outcomes, ["revise", "slice_failed_after_cap"])

    def test_accept_passes(self):
        worker = FakeReviewer(_review("PASS", ("NIT", "jarvis/thing.py", 10, "name")))
        port = live(worker)
        results = [GREEN]
        got, verdict = judge(port, results=results)
        self.assertIs(got, results)
        self.assertIs(verdict, PASSED)
        decision = port.review(STAGE, DIFF)
        self.assertEqual((decision.outcome, decision.revisions, decision.sessions_used), ("accepted", 0, 1))
        self.assertEqual([f.severity for f in decision.logged], ["NIT"])
        for part in ("THE-BRIEF", "THE-SPEC", "items[:limit - 1]"):
            self.assertIn(part, worker.tasks[0])


class RealPortsTests(test_work_ports.Base):
    """The join through the real build_ports: its checks, its regression, its judged diff."""

    def test_real_ports_feed_the_review(self):
        worker = FakeReviewer(_review("CHANGES_REQUIRED", MAJOR))
        port = live(worker)
        real = test_work_ports.build_ports
        with mock.patch.object(test_work_ports, "build_ports", lambda **kw: real(**{**kw, "review": port.review})):
            self.ports = self.build()
        self.ports.run_checks = port.wrap_checks(self.ports.run_checks)
        self.ports.regress = port.wrap_regress(self.ports.regress)
        stage = self.based_stage()
        self.commit_in(stage.path, "allowed.txt", "MARKER\n")
        self.assertEqual(list(self.ports.scope_check(stage)), [])  # pins the judged commit, as the driver does first

        self.assertTrue(self.ports.regress(self.ports.run_checks(stage)).passed)
        findings = self.ports.review(stage)
        self.assertEqual([f["severity"] for f in findings], ["MAJOR"])
        self.assertIn("off by one", findings[0]["detail"])
        self.assertIn("+MARKER", worker.tasks[0])

        worker.result = FakeReviewer(_review("PASS")).result
        self.ports.regress(self.ports.run_checks(stage))
        self.assertEqual(list(self.ports.review(stage)), [])
        self.assertEqual((port.revisions, port.sessions_used), (1, 2))


if __name__ == "__main__":
    unittest.main()
