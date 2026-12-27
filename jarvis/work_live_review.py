"""AC2LIVEREVPORT1: join the driver's ``(stage, diff)`` review port to ``work_review.review_slice``.

The review port gets only the stage and the judged diff; the gate also wants the
check results, the regression verdict, the brief, the spec and the counters. One
``LiveReview`` per slice holds them:

  - ``wrap_checks`` / ``wrap_regress`` go around the driver ports of the same
    name and remember what those returned; they change nothing in it;
  - ``review`` uses what is held ONCE: no held checks, no verdict for exactly
    those checks, or checks of another stage is ``checks_failed`` and the
    reviewer is never started. A second review needs a new check run;
  - a refusal of the gate (``ReviewRefused``) comes back as ``review_failed``
    with the refusal code; nothing raised by the gate leaves ``review``;
  - the counters of each decision are carried into the next review.
  - ``prepare``, when given, is asked once per review and under its lock: it aims the reviewer at
    the stage and gives the revisions and the sessions used from the ledger instead.

It can only narrow: ``accepted`` comes from ``review_slice`` alone. Nothing here
starts a program or is wired; the caller brings the reviewer worker.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence

from jarvis.work_checks import CheckResult
from jarvis.work_regress import RegressionVerdict
from jarvis.work_review import GateDecision, ReviewRefused, review_slice
from jarvis.workers.base import Worker
from jarvis.write_stage import Stage


class LiveReview:
    """The review port of one slice; see the module docstring."""

    def __init__(
        self,
        *,
        writer: str,
        reviewer: str,
        worker: Worker,
        brief: str,
        spec: str,
        revisions: int,
        sessions_used: int,
        session_cap: int,
        max_polls: int = 600,
        poll_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        prepare: Callable[[Stage], tuple[int, int]] | None = None,
    ) -> None:
        self._fixed = {
            "writer": writer, "reviewer": reviewer, "worker": worker, "brief": brief, "spec": spec,
            "session_cap": session_cap, "max_polls": max_polls, "poll_s": poll_s, "sleep": sleep,
        }
        self._revisions = revisions
        self._sessions_used = sessions_used
        self._prepare = prepare
        #: (stage, results) of the last check run, and the verdict on exactly those results.
        self._checks: tuple[Stage, tuple[CheckResult, ...]] | None = None
        self._regression: RegressionVerdict | None = None
        #: One object belongs to one driver thread. When runs overlap all the same, the token shows it:
        #: each run takes a new one and holds its result only while the token is still its own.
        self._token = object()
        self._lock = threading.Lock()
        self._reviewing = threading.Lock()

    def _turn(self) -> object:
        """A new token; the caller holds the lock."""
        self._token = object()
        return self._token

    @property
    def revisions(self) -> int:
        return self._revisions

    @property
    def sessions_used(self) -> int:
        """Reviewer sessions spent so far; the caller carries it into the next slice of the run."""
        return self._sessions_used

    def wrap_checks(
        self, port: Callable[[Stage], Sequence[CheckResult]]
    ) -> Callable[[Stage], Sequence[CheckResult]]:
        """``port`` with its results held; an exception of ``port`` passes through and holds nothing.

        A ``port`` that cannot be called is ``ReviewRefused("port_invalid")``."""
        if not callable(port):
            raise ReviewRefused("port_invalid")

        def run_checks(stage: Stage) -> Sequence[CheckResult]:
            with self._lock:
                mine = self._turn()
                self._checks = self._regression = None
            results = port(stage)
            with self._lock:
                if self._token is not mine:  # another run overlapped: neither one is trusted
                    self._turn()
                    self._checks = self._regression = None
                elif type(results) in (list, tuple):
                    self._checks = (stage, tuple(results))
            return results

        return run_checks

    def wrap_regress(
        self, port: Callable[[Sequence[CheckResult]], RegressionVerdict]
    ) -> Callable[[Sequence[CheckResult]], RegressionVerdict]:
        """``port`` with its verdict held, but only a verdict on the held check results.

        A ``port`` that cannot be called is ``ReviewRefused("port_invalid")``."""
        if not callable(port):
            raise ReviewRefused("port_invalid")

        def regress(results: Sequence[CheckResult]) -> RegressionVerdict:
            with self._lock:
                mine = self._turn()
                self._regression = None
            verdict = port(results)
            with self._lock:
                if self._token is not mine:  # another run overlapped: neither one is trusted
                    self._turn()
                    self._checks = self._regression = None
                elif (self._checks is not None and type(results) in (list, tuple)
                        and len(results) == len(self._checks[1])
                        and all(one is held for one, held in zip(results, self._checks[1]))):
                    # the same objects: equal results of another run lend no verdict
                    self._regression = verdict
            return verdict

        return regress

    def review(self, stage: Stage, diff: str) -> GateDecision:
        """The ``review`` port of ``work_ports.build_ports``; it returns a decision, never raises."""
        with self._reviewing:  # a second review waits, so it sees the session this one spent
            return self._review(stage, diff)

    def _review(self, stage: Stage, diff: str) -> GateDecision:
        with self._lock:
            self._turn()
            checks, regression = self._checks, self._regression
            self._checks = self._regression = None
        if checks is None or regression is None:
            return self._stop("checks_failed", "no_checks")
        if checks[0] != stage:
            return self._stop("checks_failed", "checks_of_another_stage")
        if self._prepare is not None:  # under the same lock as the review, so no other stage gets between
            try:
                self._revisions, self._sessions_used = self._prepare(stage)
            except ReviewRefused as refused:
                return self._stop("review_failed", refused.code)
            except Exception:
                return self._stop("review_failed", "reviewer_error")
        try:
            decision = review_slice(
                checks=checks[1], regression=regression, diff=diff,
                revisions=self._revisions, sessions_used=self._sessions_used, **self._fixed,
            )
        except ReviewRefused as refused:  # always before a start: no session spent
            return self._stop("review_failed", refused.code)
        except Exception:
            # Not known whether the reviewer had started, so the session counts as spent.
            if type(self._sessions_used) is int:
                self._sessions_used += 1
            return self._stop("review_failed", "review_error")
        self._revisions, self._sessions_used = decision.revisions, decision.sessions_used
        return decision

    def _stop(self, outcome: str, reason: str) -> GateDecision:
        return GateDecision(outcome, self._revisions, self._sessions_used, reason=reason)
