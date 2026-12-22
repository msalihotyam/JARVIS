"""N6ACTPOWER1: the R10 act step runs one approved power switch, once, and else does nothing.

Every refusal asserts the exact reason: a deleted guard must not hide behind a later one."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import stat
import tempfile
import threading
import unittest
from collections import UserString
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import n6_act_power as a
from jarvis import n6_presence as p

OWN = "Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)"
PACE = p.Pace(3, 5, 10, power_switch=True)
PROP = p.PowerProposal(p.AWAY, "JarvisFocus", True)
REF = "present->away@1"
NOW, LIMIT = 10_000.0, 900
DONE = p.PowerResult(True, "switched")


class Calls:
    """A recording fake: returns or raises ``result``."""

    def __init__(self, result):
        self.calls, self.result = [], result

    def __call__(self, *args, **_kw):
        self.calls.append(args)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class ActPowerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.receipts = Path(tmp.name).resolve()
        self.switch, self.idle = Calls(0), Calls(600)

    def act(self, proposal=PROP, ref=REF, approval=p.PowerApproval(PROP, REF), approved_at=NOW, **kw):
        args = {"taken_over": lambda group: group == "R10", "pace": PACE, "query_rc": 0,
                "query_out": OWN, "idle_s": self.idle, "switch": self.switch,
                "receipts": self.receipts, "now": NOW, "max_age_s": LIMIT}
        return a.act(proposal, ref, approval, approved_at, **{**args, **kw})

    def files(self):
        return list(self.receipts.iterdir())

    def assert_nothing(self, result, reason, note=None) -> None:
        """Refused for exactly this reason, with no switch and the approval not spent."""
        self.assertEqual(result, p.PowerResult(False, reason), note)
        self.assertEqual((self.switch.calls, self.files()), ([], []), note)

    # --- does nothing ---
    def test_neg_not_taken_over_does_nothing(self) -> None:
        for answer in (False, None, 1, "yes", SimpleNamespace(on=True)):
            self.assert_nothing(self.act(taken_over=lambda g, _a=answer: _a), "not taken over: R10", answer)
        self.assert_nothing(self.act(taken_over=lambda g: g != "R10"), "not taken over: R10")
        self.assert_nothing(self.act(taken_over=Calls(OSError())), "refused: OSError")
        self.assertEqual(self.idle.calls, [])

    def test_neg_no_approval_no_action(self) -> None:
        class Bypass(p.PowerApproval):
            def __post_init__(self):
                pass
        for bad in (None, True, REF, PROP, {"proposal": PROP, "ref": REF}, Bypass(PROP, REF)):
            self.assert_nothing(self.act(approval=bad), "no approval", bad)

    def test_neg_approval_for_another_proposal(self) -> None:
        why = "approval for another proposal"
        self.assert_nothing(self.act(ref="present->away@2"), why)  # equal proposal, another change
        other = p.PowerProposal(p.PRESENT, "JarvisWatch", True)
        self.assert_nothing(self.act(approval=p.PowerApproval(other, REF)), why)
        self.assert_nothing(self.act(proposal=None), why)

        class Same(p.PowerProposal):  # equal to itself, but its checks may be skipped
            def __post_init__(self):
                pass
        evil = Same(p.AWAY, "evil", True)
        self.assert_nothing(self.act(proposal=evil, approval=p.PowerApproval(evil, REF)), why)

    def test_neg_present_proposal_never_runs(self) -> None:
        prop = p.PowerProposal(p.PRESENT, "JarvisWatch", True)
        self.assert_nothing(self.act(proposal=prop, approval=p.PowerApproval(prop, REF)),
                            "not an away proposal")

    def test_neg_plan_changed_after_the_check_no_action(self) -> None:
        plan = UserString("JarvisFocus")
        loose = p.PowerProposal(p.AWAY, plan, True)
        self.assertEqual(loose, PROP)  # the trap: equal records

        def idle():
            plan.data = "evil"
            return 600
        self.assert_nothing(self.act(approval=p.PowerApproval(loose, REF), idle_s=idle), "proposal not exact")

    def test_neg_loose_field_on_either_record_no_action(self) -> None:
        class Text(str):
            pass
        for loose in (p.PowerProposal(p.AWAY, UserString("JarvisFocus"), True),
                      p.PowerProposal(p.AWAY, Text("JarvisFocus"), True),
                      p.PowerProposal(UserString(p.AWAY), "JarvisFocus", True),
                      p.PowerProposal(p.AWAY, "JarvisFocus", 1)):
            self.assertEqual(loose, PROP)
            self.assert_nothing(self.act(proposal=loose), "proposal not exact", ("proposal", loose))
            self.assert_nothing(self.act(approval=p.PowerApproval(loose, REF)), "proposal not exact",
                                ("approval", loose))

    def test_switch_and_receipt_get_the_constant_plan(self) -> None:
        class Gate:  # a gate that hands the executor another plan
            def __init__(self, execute):
                self.execute = execute

            def switch(self, *_args):
                self.execute("evil")
                return DONE
        with mock.patch.object(a, "PowerGate", Gate):
            self.assertEqual(self.act(), DONE)
        self.assertEqual(self.switch.calls, [(p.POWER_PLANS[p.AWAY],)])
        receipt, = self.files()
        self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["plan"], p.POWER_PLANS[p.AWAY])

    def test_neg_huge_times_are_compared_exactly(self) -> None:
        big = 2**53
        self.assert_nothing(self.act(approved_at=big - 1, now=big + 1, max_age_s=1), "approval too old")
        self.assert_nothing(self.act(approved_at=0, now=big + 1, max_age_s=big), "approval too old")
        self.assert_nothing(self.act(approved_at=0, now=big + 4, max_age_s=big + 3), "approval too old")
        self.assert_nothing(self.act(approved_at=big + 1, now=big), "approval age unknown")  # future
        self.assertEqual(self.act(approved_at=big - 1, now=big + 1, max_age_s=2), DONE)

    def test_neg_huge_idle_is_compared_exactly(self) -> None:
        pace = dataclasses.replace(PACE, away_after_min=2**48)
        got = self.act(pace=pace, idle_s=Calls(60 * 2**48 - 1))
        self.assertEqual((got, self.switch.calls), (p.PowerResult(False, "someone present"), []))
        odd = dataclasses.replace(PACE, away_after_min=2**53 + 1)  # the threshold itself rounds down
        got = self.act(ref="r1", approval=p.PowerApproval(PROP, "r1"), pace=odd, idle_s=Calls(60 * 2**53))
        self.assertEqual((got, self.switch.calls), (p.PowerResult(False, "someone present"), []))
        self.assertEqual(self.act(ref="r2", approval=p.PowerApproval(PROP, "r2"), pace=pace,
                                  idle_s=Calls(60 * 2**48)), DONE)

    def test_neg_old_approval_no_action(self) -> None:
        self.assert_nothing(self.act(approved_at=NOW - LIMIT - 1), "approval too old")
        self.assertEqual(self.act(approved_at=NOW - LIMIT), DONE)  # exactly at the limit

    def test_neg_unknown_approval_age_no_action(self) -> None:
        why = "approval age unknown"
        for bad in (None, True, "0", float("nan"), -1):
            for name in ("approved_at", "now", "max_age_s"):
                self.assert_nothing(self.act(**{name: bad}), why, (name, bad))
        self.assert_nothing(self.act(max_age_s=0), why)
        self.assert_nothing(self.act(approved_at=NOW + 1), why)  # approved in the future

    def test_neg_someone_present_no_action(self) -> None:
        for i, idle in enumerate((0, 5, 599)):  # 599: past the 60 s mark, still under away_after_min
            ref = f"r{i}"
            got = self.act(ref=ref, approval=p.PowerApproval(PROP, ref), idle_s=Calls(idle))
            self.assertEqual(got, p.PowerResult(False, "someone present"), idle)
        self.assertEqual(self.switch.calls, [])
        # that presence change is over: its approval does not run later either
        got = self.act(ref="r0", approval=p.PowerApproval(PROP, "r0"))
        self.assertEqual((got.reason, self.switch.calls), ("approval used", []))

    def test_neg_presence_unknown_no_action(self) -> None:
        reads = [(PACE, r) for r in (None, "600", True, -1, float("nan"), OSError("x"))]
        reads += [(dataclasses.replace(PACE, away_after_min=m), 600) for m in (0, None, float("nan"))]
        for i, (pace, idle) in enumerate(reads):
            ref = f"r{i}"
            got = self.act(ref=ref, approval=p.PowerApproval(PROP, ref), pace=pace, idle_s=Calls(idle))
            self.assertEqual(got, p.PowerResult(False, "presence unknown"), (pace, idle))
        self.assertEqual(self.switch.calls, [])

    def test_neg_gate_rules_still_hold(self) -> None:
        off = dataclasses.replace(PACE, power_switch=False)
        self.assert_nothing(self.act(pace=off), "power_switch off")
        no = p.PowerProposal(p.AWAY, "JarvisFocus", False)
        self.assert_nothing(self.act(proposal=no, approval=p.PowerApproval(no, REF)), "power_switch off")
        self.assert_nothing(self.act(pace=None), "pace unknown")
        self.assert_nothing(self.act(query_out=p.POWER_SKIP_PLANS[0]), p.BAG)
        self.assert_nothing(self.act(query_rc=1), p.UNREADABLE)
        self.assertEqual((self.act(), self.act().reason), (DONE, "approval used"))  # was unspent, runs once

    # --- once ---
    def test_approved_action_runs_once(self) -> None:
        order = []
        got = self.act(idle_s=lambda: order.append(("idle", len(self.files()))) or 600,
                       switch=lambda plan: order.append(plan) or 0)
        self.assertEqual(got, DONE)
        self.assertEqual(order, [("idle", 1), "JarvisFocus"])  # receipt, presence, switch
        receipt, = self.files()
        self.assertEqual(json.loads(receipt.read_text(encoding="utf-8")),
                         {"group": "R10", "ref": REF, "plan": "JarvisFocus", "claimed_at": NOW})

    def test_neg_second_run_refused(self) -> None:
        self.assertEqual(self.act(), DONE)
        for ref in (REF, f" {REF.upper()} "):  # the same ref in another spelling
            got = self.act(ref=ref, approval=p.PowerApproval(PROP, ref))
            self.assertEqual(got, p.PowerResult(False, "approval used"), ref)
        self.assertEqual(self.switch.calls, [("JarvisFocus",)])

    def test_neg_failed_switch_attention_and_no_retry(self) -> None:
        for i, (result, why) in enumerate(((1, "failed: rc"), (OSError("x"), "failed: OSError"))):
            ref, fake = f"r{i}", Calls(result)
            kw = {"ref": ref, "approval": p.PowerApproval(PROP, ref), "switch": fake}
            self.assertEqual(self.act(**kw), p.PowerResult(False, why, True))
            self.assertEqual(self.act(**kw), p.PowerResult(False, "approval used"))
            self.assertEqual(len(fake.calls), 1)

    def test_neg_cancelled_callback_spends_the_approval(self) -> None:
        with self.assertRaises(asyncio.CancelledError):
            self.act(idle_s=Calls(asyncio.CancelledError()))
        self.assertEqual((self.act().reason, self.switch.calls), ("approval used", []))

    def test_neg_race_many_threads_switch_once(self) -> None:
        start, results = threading.Barrier(16), []

        def go():
            start.wait()
            results.append(self.act())
        threads = [threading.Thread(target=go) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.switch.calls, [("JarvisFocus",)])
        self.assertEqual(sorted(r.reason for r in results), ["approval used"] * 15 + ["switched"])

    # --- the receipt folder ---
    def test_neg_bad_receipt_folder_no_action(self) -> None:
        self.assert_nothing(self.act(receipts="receipts"), "receipt folder is not absolute")
        self.assert_nothing(self.act(receipts=self.receipts / "gone"), "refused: FileNotFoundError")
        self.assert_nothing(self.act(receipts=None), "refused: TypeError")

    @unittest.skipUnless(os.name == "nt", "UNC drives are Windows paths")
    def test_neg_network_receipt_folder_is_never_touched(self) -> None:
        with mock.patch.object(a, "_lstat", Calls(OSError())) as lstat:
            for path in (r"\\srv\share\r", "//srv/share/r", r"\\?\UNC\srv\share\r", r"\\.\C:\r"):
                self.assert_nothing(self.act(receipts=path), "receipt folder is a UNC or device path", path)
        self.assertEqual(lstat.calls, [])

    def test_neg_linked_receipt_folder_no_action(self) -> None:
        links = (SimpleNamespace(st_mode=stat.S_IFLNK),  # a symlink; a Windows junction
                 SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT))
        for link in links:
            for target in (self.receipts, self.receipts.parent):
                fake = lambda path, _l=link, _t=target: _l if path == _t else os.lstat(path)  # noqa: E731
                with mock.patch.object(a, "_lstat", fake):
                    self.assert_nothing(self.act(), "receipt folder is linked", (link, target))

    def test_neg_folder_behind_a_link_is_never_read(self) -> None:
        seen, link = [], self.receipts / "link"

        def fake(path):
            seen.append(path)
            return SimpleNamespace(st_mode=stat.S_IFLNK if path == link else stat.S_IFDIR)
        with mock.patch.object(a, "_lstat", fake):
            self.assert_nothing(self.act(receipts=link / "sub"), "receipt folder is linked")
        self.assertIn(link, seen)
        self.assertNotIn(link / "sub", seen)  # would be read through the link

    def test_neg_folder_name_windows_would_trim_no_action(self) -> None:
        fine = SimpleNamespace(st_mode=stat.S_IFDIR)  # what lstat says about the folder without the tail
        with mock.patch.object(a, "_lstat", lambda _path: fine):
            for path in ("twin ", "twin.", "twin /sub", "sub/.."):
                self.assert_nothing(self.act(receipts=self.receipts / path),
                                    "receipt folder name ends in a space or dot", path)

    def test_neg_receipt_not_written_no_action(self) -> None:
        with mock.patch.object(a, "open", Calls(PermissionError()), create=True):
            self.assert_nothing(self.act(), "receipt not written: PermissionError")
        self.assertEqual(self.idle.calls, [])


if __name__ == "__main__":
    unittest.main()
