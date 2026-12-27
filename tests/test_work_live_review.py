"""AC2LIVEREVPORT1: the review port holds checks, regression and counters for review_slice."""

import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from jarvis.work_checks import CheckResult
from jarvis.work_live_review import LiveReview
from jarvis.work_regress import RegressionVerdict
from jarvis.work_review import ReviewRefused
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


    def test_port_that_cannot_be_called_is_refused(self):
        port = live(FakeReviewer(_review("PASS")))
        for wrap in (port.wrap_checks, port.wrap_regress):
            for bad in (None, 5, "run", (GREEN,)):
                with self.assertRaises(ReviewRefused) as caught:
                    wrap(bad)
                self.assertEqual(caught.exception.code, "port_invalid")

    def test_verdict_on_the_older_results_after_a_failed_check_run_is_not_held(self):
        port = live(FakeReviewer(_review("PASS")))
        got, _ = judge(port)
        with self.assertRaises(OSError):
            port.wrap_checks(mock.Mock(side_effect=OSError))(STAGE)
        port.wrap_regress(lambda r: PASSED)(got)
        self.assertBlocked(port.review(STAGE, DIFF), "checks_failed", "no_checks")

    def test_after_a_review_one_new_half_is_not_enough(self):
        for half in ("checks", "regress"):
            port = live(FakeReviewer(_review("PASS")))
            judge(port)
            self.assertEqual(port.review(STAGE, DIFF).outcome, "accepted")
            if half == "checks":
                port.wrap_checks(lambda s: (GREEN,))(STAGE)
            else:
                port.wrap_regress(lambda r: PASSED)((GREEN,))
            self.assertBlocked(port.review(STAGE, DIFF), "checks_failed", "no_checks", sessions=1)


class OverlapTests(unittest.TestCase):
    """Runs that overlap: the inner one is started from within the port of the outer one, so no clock decides."""

    assertBlocked = RefusalTests.assertBlocked

    def setUp(self):
        self.worker = FakeReviewer(_review("PASS"))
        self.port = live(self.worker)

    def test_older_check_run_that_ends_last_leaves_nothing(self):
        def slow(stage):
            judge(self.port, stage=OTHER)
            return (GREEN,)

        got = self.port.wrap_checks(slow)(STAGE)
        self.port.wrap_regress(lambda r: PASSED)(got)
        for stage in (OTHER, STAGE):
            self.assertBlocked(self.port.review(stage, DIFF), "checks_failed", "no_checks")
        self.assertEqual(self.worker.tasks, [])

    def test_older_check_run_that_ends_first_leaves_nothing(self):
        inside, over, got = threading.Event(), threading.Event(), []

        def older(stage):
            inside.set()
            self.assertTrue(over.wait(60))
            return (GREEN,)

        thread = threading.Thread(target=lambda: got.append(self.port.wrap_checks(older)(STAGE)))

        def newer(stage):
            over.set()
            thread.join(60)
            return (GREEN,)

        thread.start()
        self.assertTrue(inside.wait(60))
        results = self.port.wrap_checks(newer)(OTHER)
        self.assertEqual(got, [(GREEN,)])
        self.port.wrap_regress(lambda r: PASSED)(results)
        self.assertBlocked(self.port.review(OTHER, DIFF), "checks_failed", "no_checks")

    def test_check_run_during_a_regression_leaves_no_verdict(self):
        def slow(results):
            self.port.wrap_checks(lambda s: (GREEN,))(OTHER)
            return PASSED

        self.port.wrap_checks(lambda s: (GREEN,))(STAGE)
        self.port.wrap_regress(slow)((GREEN,))
        self.assertBlocked(self.port.review(OTHER, DIFF), "checks_failed", "no_checks")

    def test_neg_overlapping_checks_never_lend_a_verdict(self):
        """Equal results are no proof: the verdict on one run says nothing about the other."""
        def green():
            return (replace(GREEN),)

        def by_thread(port, value):
            got = []
            thread = threading.Thread(target=lambda: got.append(port(value)))
            thread.start()
            thread.join(60)
            return got[0]

        for call in (lambda port, value: port(value), by_thread):
            self.port = live(self.worker)
            first = call(self.port.wrap_checks(lambda s: green()), STAGE)
            second = self.port.wrap_checks(lambda s: green())(OTHER)
            self.assertEqual(first, second)
            call(self.port.wrap_regress(lambda r: PASSED), first)
            for stage in (OTHER, STAGE):
                self.assertBlocked(self.port.review(stage, DIFF), "checks_failed", "no_checks")
        self.assertEqual(self.worker.tasks, [])
        self.port.wrap_regress(lambda r: PASSED)(self.port.wrap_checks(lambda s: list(green()))(STAGE))
        self.assertEqual(self.port.review(STAGE, DIFF).outcome, "accepted")

    def test_neg_a_verdict_on_a_part_of_the_results_is_not_held(self):
        one, two = replace(GREEN), replace(GREEN)
        for judged in ((one,), (one, two, two), ()):
            self.port = live(self.worker)
            self.port.wrap_checks(lambda s: (one, two))(STAGE)
            self.port.wrap_regress(lambda r: PASSED)(judged)
            self.assertBlocked(self.port.review(STAGE, DIFF), "checks_failed", "no_checks")
        self.assertEqual(self.worker.tasks, [])

    def test_two_parallel_reviews_start_one_session_at_cap_one(self):
        self.port = live(self.worker, session_cap=1)
        judge(self.port)
        second, start, waiting = [], self.worker.start, threading.Event()

        class Gate:  # shows that the second review stands at the lock, without a sleep
            def __init__(self):
                self.lock = threading.Lock()

            def __enter__(self):
                if not self.lock.acquire(blocking=False):
                    waiting.set()
                    self.lock.acquire()

            def __exit__(self, *_):
                self.lock.release()

        self.port._reviewing = Gate()

        def slow(task):
            if not threads[0].is_alive() and not second:
                judge(self.port)
                threads[0].start()
                self.assertTrue(waiting.wait(60))
            return start(task)

        threads = [threading.Thread(target=lambda: second.append(self.port.review(STAGE, DIFF)))]
        self.worker.start = slow
        first = self.port.review(STAGE, DIFF)
        threads[0].join(60)
        self.assertEqual(first.outcome, "accepted")
        self.assertBlocked(second[0], "blocked:budget", "session_budget", sessions=1)
        self.assertEqual(len(self.worker.tasks), 1)


class PrepareTests(unittest.TestCase):
    """What is done for each review right before it, under its lock."""

    def ask(self, prepare, stage=STAGE):
        worker = FakeReviewer(_review("PASS"))
        port = live(worker, prepare=prepare)
        judge(port)
        return port, port.review(stage, DIFF), len(worker.tasks)

    def test_runs_once_with_the_stage_and_under_the_lock(self):
        seen = []

        def prepare(stage):
            seen.append((stage, port._reviewing.locked()))
            return 0, 2

        port = live(FakeReviewer(_review("PASS")), prepare=prepare)
        self.assertEqual(port.review(STAGE, DIFF).outcome, "checks_failed")
        judge(port)
        self.assertEqual(port.review(OTHER, DIFF).outcome, "checks_failed")
        self.assertEqual(seen, [])
        judge(port)
        decision = port.review(STAGE, DIFF)
        self.assertEqual((decision.outcome, decision.sessions_used), ("accepted", 3))
        self.assertEqual(seen, [(STAGE, True)])

    def test_its_counters_are_the_ones_of_the_review(self):
        for counters, outcome in (((0, 10 ** 6), "blocked:budget"), ((6, 0), "slice_failed_after_cap"),
                                  (None, "review_failed"), ((0,), "review_failed"), (("x", 0), "review_failed"),
                                  ((0, None), "review_failed")):
            with self.subTest(counters=counters):
                _, decision, sessions = self.ask(lambda stage, given=counters: given)
                self.assertEqual((decision.outcome, sessions), (outcome, 0))

    def test_refusal_and_error_block_before_a_session(self):
        for error, reason in ((ReviewRefused("not_aimed"), "not_aimed"), (OSError("x"), "reviewer_error")):
            with self.subTest(reason=reason):
                _, decision, sessions = self.ask(mock.Mock(side_effect=error))
                self.assertEqual((decision.outcome, decision.reason, sessions), ("review_failed", reason, 0))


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
