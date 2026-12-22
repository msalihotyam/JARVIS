"""N6ACTCI1: one bounded fix lane from a red CI decision (injected everything, not wired)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Any

from jarvis import n6_act_ci, n6_cifix
from jarvis.n6_act_ci import Act, act
from jarvis.n6_ci_watch import VERDICTS, CiVerdict

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
ID = "tests.test_alpha.AlphaTests.test_one"
CAND = {"event": "int_candidate", "int": "INT94", "sha": SHA}
REC = {"event": "fix_proposed", "int": "INT94", "sha": SHA, "failing": [ID], "chain": 1}


def ci(state: str = "red") -> CiVerdict:
    return CiVerdict(SHA, state, "r", ("shard 1/2",), (ID,))


def decided(state: str = "red", *rows: dict[str, object]) -> n6_cifix.Result:
    """The real decision, so a change of its result shape breaks these tests."""
    return n6_cifix.decide_ci(ci(state), "INT94", "INT94", lambda: [CAND, *rows], ())


def proposed(**over: object) -> n6_cifix.Result:
    good = decided()
    return good._replace(proposal={**(good.proposal or {}), **over})


class BrokenStore:
    """Set-like store whose read or write fails."""

    def __init__(self, broken: str) -> None:
        self.broken = broken

    def __contains__(self, sha: object) -> bool:
        if self.broken == "read":
            raise OSError("store")
        return False

    def add(self, sha: str) -> None:
        raise OSError("store")


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.asked: list[str] = []
        self.queued: list[dict[str, Any]] = []
        self.seen: Any = set()
        self.answer: object = True

    def yes(self, group: str) -> object:
        self.asked.append(group)
        return group == "R17R18"

    def queue(self, proposal: dict[str, Any]) -> object:
        self.queued.append(proposal)
        return self.answer

    def go(self, decision: object, taken_over: Any = None) -> Act:
        return act(decision, taken_over or self.yes, self.queue, self.seen)

    def none_queued(self, got: Act, outcome: str, reason: str, sha: str = "") -> None:
        self.assertEqual(got, Act(outcome, reason, sha))
        self.assertEqual((self.queued, self.seen), ([], set()))


class NegativeTests(_Base):
    def test_neg_not_taken_over_does_nothing(self) -> None:
        for answer in (False, None, 1, "yes", {"group": "R17R18"}):
            with self.subTest(answer=answer):
                self.none_queued(self.go(decided(), lambda _g, a=answer: a),
                                 "nothing", "not_taken_over")
        self.none_queued(self.go(decided(), lambda g: g == "R21"), "nothing", "not_taken_over")

    def test_neg_takeover_check_error_does_nothing(self) -> None:
        def broken(_group: str) -> bool:
            raise OSError("record")

        for check in (broken, "not callable"):
            with self.subTest(check=type(check).__name__):
                self.none_queued(self.go(decided(), check), "refused", "takeover_check_error")

    def test_neg_second_fix_for_same_sha_refused(self) -> None:
        self.assertEqual(self.go(decided()).outcome, "queued")
        self.assertEqual(self.go(decided()), Act("refused", "already_queued", SHA))
        self.assertEqual(len(self.queued), 1)

    def test_neg_unknown_ci_does_nothing(self) -> None:
        for state in ("unknown", "RED", ""):
            with self.subTest(state=state):
                self.none_queued(self.go(ci(state)), "nothing", "ci_unknown")
        self.none_queued(self.go(decided("unknown")), "nothing", "not_proposed")

    def test_neg_queue_failure_is_not_marked_seen(self) -> None:
        def broken(_proposal: object) -> bool:
            raise OSError("queue")

        self.none_queued(act(decided(), self.yes, broken, self.seen),
                         "refused", "queue_failed", SHA)
        for answer in (False, None, 1, "queued"):
            with self.subTest(answer=answer):
                self.answer = answer
                self.assertEqual(self.go(decided()), Act("refused", "queue_failed", SHA))
                self.assertEqual(self.seen, set())
        self.answer = True  # a later tick may retry
        self.assertEqual(self.go(decided()), Act("queued", "queued", SHA))

    def test_neg_green_and_pending_do_nothing(self) -> None:
        cases = {"green": "ci_green", "pending": "ci_pending", "rerun-pending": "ci_pending",
                 "known-red-only": "ci_known_red_only"}
        self.assertEqual(set(cases) | {"red", "unknown"}, set(VERDICTS))
        for state, reason in cases.items():
            with self.subTest(state=state):
                self.none_queued(self.go(ci(state)), "nothing", reason)
                self.none_queued(self.go(decided(state)), "nothing", "not_proposed")

    def test_neg_bare_red_verdict_refused(self) -> None:
        self.none_queued(self.go(ci()), "refused", "red_without_fix_decision")

    def test_neg_fix_cap_reached_does_nothing(self) -> None:
        rows = [{"event": e, "int": "INT94", "lane": f"INT94F{i}"}
                for i in (1, 2) for e in ("fix_lane", "fix_failed")]
        decision = decided("red", REC, *rows)
        self.assertEqual(decision.reason, "fix_cap_reached")
        self.none_queued(self.go(decision), "nothing", "decision_needed")

    def test_neg_bad_decision_refused(self) -> None:
        class ListDecision(list[Any]):  # right fields, but mutable: not the typed result
            _fields = n6_cifix.Result._fields

        good = decided()
        for bad in (None, "red", tuple(good), good._asdict(), ListDecision(good),
                    good._replace(outcome="PROPOSE"),
                    good._replace(reason="other"), CiVerdict(SHA, [], "r")):  # type: ignore[arg-type]
            with self.subTest(bad=repr(bad)[:60]):
                self.none_queued(self.go(bad), "refused", "bad_decision")

    def test_neg_bad_proposal_refused(self) -> None:
        cases: dict[str, n6_cifix.Result] = {
            "none": decided()._replace(proposal=None),
            "extra_key": proposed(key1="yes"),
            "int_type": proposed(int=94), "int_form": proposed(int="../INT94"),
            "sha_type": proposed(sha=None), "sha_form": proposed(sha="A" * 40),
            "failing_type": proposed(failing=(ID,)), "failing_empty": proposed(failing=[]),
            "failing_many": proposed(failing=[ID] * (n6_act_ci.MAX_IDS + 1)),
            "id_type": proposed(failing=[ID, 1]), "id_form": proposed(failing=[ID, "a; b"]),
            "chain_type": proposed(chain=True), "chain_two": proposed(chain=2),
            "note": proposed(note="key1"),
        }
        for name, decision in cases.items():
            with self.subTest(case=name):
                self.none_queued(self.go(decision), "refused", "bad_proposal")

    def test_neg_unreadable_seen_store_is_not_unseen(self) -> None:
        for store in (BrokenStore("read"), None):
            with self.subTest(store=type(store).__name__):
                self.seen = store
                self.assertEqual(self.go(decided()), Act("refused", "seen_unreadable", SHA))
                self.assertEqual(self.queued, [])

    def test_neg_store_that_cannot_mark_refused_before_queueing(self) -> None:
        for store in (frozenset(), [], {}):
            with self.subTest(store=type(store).__name__):
                self.seen = store
                self.assertEqual(self.go(decided()), Act("refused", "seen_not_writable", SHA))
                self.assertEqual(self.queued, [])


class AcceptanceTests(_Base):
    def test_red_queues_one_fix(self) -> None:
        decision = decided()
        self.assertEqual(self.go(decision), Act("queued", "queued", SHA))
        self.assertEqual(self.queued, [{"int": "INT94", "sha": SHA, "failing": [ID], "chain": 1,
                                        "note": "no key1, cannot start a chain"}])
        self.assertEqual((self.seen, self.asked), ({SHA}, ["R17R18"]))
        self.queued[0]["failing"].append("x")  # the queue gets its own copy
        self.assertEqual(decision, decided())

    def test_largest_decision_is_accepted(self) -> None:
        full = [f"{ID}_{i}" for i in range(n6_cifix.MAX_IDS)]
        self.assertEqual(self.go(proposed(failing=full)).outcome, "queued")

    def test_queued_but_not_remembered_is_reported(self) -> None:
        self.seen = BrokenStore("write")
        self.assertEqual(self.go(decided()), Act("queued", "queued_not_remembered", SHA))
        self.assertEqual(len(self.queued), 1)

    def test_limits_match_the_decision_module(self) -> None:
        self.assertEqual((n6_act_ci.MAX_IDS, n6_act_ci.CHAIN, n6_act_ci.NOTE),
                         (n6_cifix.MAX_IDS, n6_cifix.CHAIN, n6_cifix.NOTE))


class NotWiredTests(unittest.TestCase):
    def test_nothing_in_the_app_or_scripts_names_the_module(self) -> None:
        own = Path(n6_act_ci.__file__).resolve()
        hits = [str(p.relative_to(ROOT)) for top in ("jarvis", "scripts")
                for p in (ROOT / top).rglob("*.py")
                if p.resolve() != own and "n6_act_ci" in p.read_text(encoding="utf-8", errors="replace")]
        self.assertEqual(hits, [])

    def test_module_imports_only_these(self) -> None:
        source = Path(n6_act_ci.__file__).read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^\s*(?:from|import)\s+([\w.]+)", source, re.MULTILINE),
                         ["__future__", "re", "collections.abc", "typing", "jarvis.n6_ci_watch"])
        self.assertIsNone(re.search(r"\bopen\(", source))


if __name__ == "__main__":
    unittest.main()
