"""N6R26JUDGE2RL: the R26 judge speaks only on blocked and stalled reports (pure)."""
from __future__ import annotations

import unittest

from jarvis import n6_reader as old, n6_reader2 as r


def inp(kind="blocked", status="BLOCKED", report="S1", **extra) -> dict:
    return {"report": report, "kind": kind, "status": status, **extra}


class HostileStr(str):
    """Equal to its text, but raises when hashed."""

    def __hash__(self) -> int:
        raise RuntimeError("hash")


class PlainStr(str):
    pass


class HostileDict(dict):
    def items(self):
        raise RuntimeError("items")


class Reader2JudgeTest(unittest.TestCase):
    def test_neg_good_status_is_never_judged(self) -> None:
        for status in old.GOOD:
            for kind in old.KINDS:
                with self.subTest(status=status, kind=kind):
                    self.assertTrue(old.valid(inp(kind, status)))  # well formed: None is "not judged"
                    self.assertIsNone(r.compare(inp(kind, status)))

    def test_blocked_and_stalled_rows_as_before(self) -> None:
        agree = {"BLOCKED": {"blocked", "needs_orchestrator", "needs_salih"},
                 "STUCK": {"stalled", "needs_orchestrator", "needs_salih"}}
        for status, word in (("BLOCKED", "blocked"), ("STUCK", "stalled")):
            for kind in old.KINDS:
                with self.subTest(status=status, kind=kind):
                    want = ("agree" if kind in agree[status] else "disagree", word, kind)
                    self.assertEqual(r.compare(inp(kind, status)), want)
                    self.assertEqual(old.compare(inp(kind, status)), want)

    def test_neg_module_never_returns_pass(self) -> None:
        words = []
        for status in (*old.GOOD, *old.STATUS_WORDS, "FAIL", "pass", "blocked", "CI_PENDING", "PARTIAL"):
            for kind in old.KINDS:
                out = r.compare(inp(kind, status))
                if out is not None:
                    words.append(out[1])
        self.assertEqual(sorted(words), ["blocked"] * 5 + ["stalled"] * 5)

    def test_neg_malformed_not_judged(self) -> None:
        self.assertIsNotNone(r.compare(inp()))  # each case below breaks one thing of this input
        for bad in (None, [], "S1", 7, {}, inp(extra="x"), {"report": "S1", "kind": "blocked"},
                    inp(kind="maybe"), inp(kind=None), inp(kind=["blocked"]), inp(status=None), inp(status=1),
                    inp(status="blocked"), inp(status="BLOCKED\n"), inp(report=None), inp(report=""),
                    inp(report="S1 secret"), inp(report="a" * 65), inp(report="-S1"), inp(report="Sç1")):
            self.assertIsNone(r.compare(bad), bad)

    def test_neg_subclasses_not_judged_and_never_raise(self) -> None:
        plain = inp()
        self.assertIsNone(r.compare(HostileDict(plain)))
        for field in plain:
            for cls in (HostileStr, PlainStr):
                self.assertIsNone(r.compare({**plain, field: cls(plain[field])}), (field, cls))
        self.assertIsNone(r.compare({"report": "S1", "kind": "blocked", PlainStr("status"): "BLOCKED"}))


if __name__ == "__main__":
    unittest.main()
