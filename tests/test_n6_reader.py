"""N6P4R26: the R26 report reader shadow judge (pure)."""
from __future__ import annotations

import unittest

from jarvis import n6_reader as r


def inp(kind="pass", status="PASS", report="S1", **extra) -> dict:
    return {"report": report, "kind": kind, "status": status, **extra}


class ReaderJudgeTest(unittest.TestCase):
    def test_neg_malformed_not_judged(self) -> None:
        for bad in (None, [], "S1", {}, inp(extra="x"), {"report": "S1", "kind": "pass"},
                    inp(kind="maybe"), inp(kind=None), inp(status=None), inp(status=1),
                    inp(report=None), inp(report=""), inp(report="S1 secret"), inp(report="a" * 65),
                    inp(status="PASS\n"), inp(report="-S1"), inp(report="Sç1")):
            self.assertIsNone(r.compare(bad), bad)

    def test_neg_unknown_status_not_judged(self) -> None:
        for status in ("FAIL", "pass", "CI_PENDING", "PARTIAL"):
            self.assertIsNone(r.compare(inp(status=status)), status)

    def test_status_words(self) -> None:
        for s in r.GOOD:
            self.assertEqual(r.n6_kind(s), "pass")
        self.assertEqual((r.n6_kind("BLOCKED"), r.n6_kind("STUCK")), ("blocked", "stalled"))

    def test_verdicts(self) -> None:
        cases = {
            ("pass", "PASS"): ("agree", "pass", "pass"),
            ("blocked", "BLOCKED"): ("agree", "blocked", "blocked"),
            ("stalled", "STUCK"): ("agree", "stalled", "stalled"),
            ("needs_salih", "BLOCKED"): ("agree", "blocked", "needs_salih"),
            ("needs_orchestrator", "STUCK"): ("agree", "stalled", "needs_orchestrator"),
            ("needs_salih", "DONE"): ("disagree", "pass", "needs_salih"),
            ("blocked", "GREEN"): ("disagree", "pass", "blocked"),
            ("pass", "BLOCKED"): ("disagree", "blocked", "pass"),
            ("stalled", "BLOCKED"): ("disagree", "blocked", "stalled"),
        }
        for (kind, status), want in cases.items():
            self.assertEqual(r.compare(inp(kind, status)), want, (kind, status))

    def test_kinds_match_the_conveyor(self) -> None:
        import importlib.util
        from pathlib import Path
        path = Path(__file__).resolve().parents[1] / "scripts" / "conveyor.py"
        spec = importlib.util.spec_from_file_location("conveyor_for_n6_reader", path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(r.KINDS, frozenset(mod.READER_KINDS))
        self.assertEqual(r.GOOD, frozenset(mod.GOOD))


if __name__ == "__main__":
    unittest.main()
