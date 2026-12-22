"""N6ACTSEQ1: the R31 act step. Pure values and injected callables: no clock, no file, no process."""

from __future__ import annotations

import unittest
from typing import Any

from jarvis.n6_act_seq import Choice, Result, act
from jarvis.n6_intseq import Sequence, sequence

MAIN = "a" * 40
MOVED = "b" * 40


def cand(sid: str, path: str, n: int, *, key: str = "auto", age: int = 10) -> dict[str, Any]:
    return {"id": sid, "picks": [f"{n:040x}"], "files": [path], "key": key, "protected": False,
            "patch_ids": [f"{n + 1000:040x}"], "age_s": age, "base": MAIN}


def good() -> Choice:
    """Two orderable candidates: INT-1 (older) is the head, INT-2 is second."""
    return Choice(sequence([cand("INT-2", "b.py", 2, age=10), cand("INT-1", "a.py", 1, age=30)], MAIN), MAIN)


def hand(ordered: Any, verdicts: Any) -> Choice:
    return Choice(Sequence(ordered, verdicts), MAIN)


class N6ActSeqTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[str] = []
        self.asked: list[str] = []
        self.seen: dict[str, object] = {}

    def yes(self, group: str) -> bool:
        self.asked.append(group)
        return group == "R31"

    def start(self, int_id: str) -> object:
        self.calls.append(int_id)
        return True

    def run_act(self, **change: Any) -> Result:
        """A call that dispatches INT-1, with the given arguments replaced."""
        args: dict[str, Any] = {"choice": good(), "main_sha": MAIN, "taken_over": self.yes,
                                "dispatch": self.start, "seen": self.seen}
        return act(**{**args, **change})

    def refused(self, reason: str, **change: Any) -> None:
        self.assertEqual(self.run_act(**change), Result("refused", reason))
        self.assertEqual((self.calls, self.seen), ([], {}))

    def test_neg_not_taken_over_does_nothing(self) -> None:
        for answer in (False, None, 1, "yes", [True]):  # only the value True is a yes
            with self.subTest(answer=answer):
                self.refused("R31 is not taken over", taken_over=lambda _g, a=answer: a)
        self.refused("R31 is not taken over", taken_over=lambda g: g == "R21")  # another group's record

    def test_neg_takeover_check_that_fails_is_a_no(self) -> None:
        def broken(_group: str) -> bool:
            raise OSError("secret path")
        self.refused("takeover check failed: OSError", taken_over=broken)
        self.refused("takeover check failed: TypeError", taken_over=None)

    def test_neg_unknown_candidate_not_dispatched(self) -> None:
        why = "unknown candidate: its only verdict is not ordered"
        for verdicts in ((), (("INT-2", "ordered", "position 1"),), (("INT-1", "unknown", "x"),),
                         (("INT-1", "held", "x"),), (("INT-1", "needs_rebase", "x"),)):
            with self.subTest(verdicts=verdicts):
                self.refused(why, choice=hand(("INT-1",), verdicts))
        self.refused(why, choice=hand((["INT-1"],), ((["INT-1"], "ordered", "position 1"),)))

    def test_neg_id_shared_with_a_malformed_candidate_not_dispatched(self) -> None:
        # the judge orders the readable INT-1 and calls the malformed one unknown, in either order
        both = [cand("INT-1", "a.py", 1, key="manual"), {"id": "INT-1"}]
        for raws in (both, both[::-1]):
            seq = sequence(raws, MAIN)
            self.assertEqual(seq.ordered, ("INT-1",))
            self.refused("unknown candidate: its only verdict is not ordered", choice=Choice(seq, MAIN))

    def test_neg_nothing_ordered(self) -> None:
        self.refused("nothing is ordered", choice=Choice(sequence([], MAIN), MAIN))

    def test_neg_stale_base_refused(self) -> None:
        self.refused("stale base: main moved since the choice was judged", main_sha=MOVED)

    def test_neg_unreadable_main_sha_refused(self) -> None:
        for bad in (None, "", "a" * 39, "A" * 40, MAIN + "\n", 7):  # equal on both sides, still no base
            with self.subTest(bad=bad):
                self.refused("main sha is not 40-hex", main_sha=bad, choice=Choice(good().sequence, bad))  # type: ignore[arg-type]

    def test_neg_malformed_choice_refused(self) -> None:
        for bad in (None, "INT-1", good().sequence, Choice(None, MAIN)):  # type: ignore[arg-type]
            with self.subTest(bad=bad):
                self.refused("choice is not a judged sequence", choice=bad)
        self.refused("choice is unreadable: ValueError", choice=hand(("INT-1",), (("INT-1",),)))

    def test_neg_seen_that_is_not_a_dict_refused(self) -> None:
        for bad in (None, set(), []):
            with self.subTest(bad=bad):
                self.refused("seen is not a dict", seen=bad)

    def test_neg_second_dispatch_refused(self) -> None:
        self.assertEqual(self.run_act(), Result("dispatched", "", "INT-1"))
        again = Result("refused", "already dispatched", "INT-1")
        self.assertEqual(self.run_act(), again)
        # the same INT judged again on a moved main is still the same integration
        self.assertEqual(self.run_act(choice=Choice(good().sequence, MOVED), main_sha=MOVED), again)
        self.assertEqual((self.calls, self.seen), (["INT-1"], {"INT-1": MAIN}))

    def test_neg_reentrant_dispatch_refused(self) -> None:
        inner: list[Result] = []

        def start(int_id: str) -> bool:
            self.calls.append(int_id)
            if len(self.calls) == 1:  # bounded, so a missing reservation fails instead of recursing
                inner.append(self.run_act(dispatch=start))
            return True
        self.assertEqual(self.run_act(dispatch=start), Result("dispatched", "", "INT-1"))
        self.assertEqual(inner, [Result("refused", "already dispatched", "INT-1")])
        self.assertEqual(self.calls, ["INT-1"])

    def test_neg_dispatch_failure_is_not_marked_seen(self) -> None:
        def broken(_int_id: str) -> bool:
            raise RuntimeError("secret path")
        self.assertEqual(self.run_act(dispatch=broken), Result("failed", "dispatch raised RuntimeError", "INT-1"))
        self.assertEqual(self.seen, {})
        for answer in (False, None, 0, 1, "ok"):  # only the value True is a start
            with self.subTest(answer=answer):
                self.assertEqual(self.run_act(dispatch=lambda _i, a=answer: a),
                                 Result("failed", "dispatch did not confirm a start", "INT-1"))
                self.assertEqual(self.seen, {})
        self.assertEqual(self.run_act().outcome, "dispatched")  # a failure leaves it eligible

    def test_order_dispatched_once(self) -> None:
        self.assertEqual(good().sequence.ordered, ("INT-1", "INT-2"))
        self.assertEqual(self.run_act(), Result("dispatched", "", "INT-1"))
        self.assertEqual(self.calls, ["INT-1"])  # the head only: INT-2 is judged again on the new main
        self.assertEqual(self.asked, ["R31"])
        self.assertEqual(self.seen, {"INT-1": MAIN})


if __name__ == "__main__":
    unittest.main()
