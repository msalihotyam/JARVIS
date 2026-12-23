"""N6CEDECORE1: N6 or the conveyor, never both, and the conveyor whenever anything is in doubt.

Every negative starts from a desk where R17R18 is validly ceded and changes one thing. Temp folders,
an injected clock and injected acts only.
"""

from __future__ import annotations

import ast
import json
import os
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import n6_cifix, n6_intseq
from jarvis import n6_presence as presence
from jarvis.n6_ci_watch import CiVerdict
from scripts import n6_cede
from scripts.n6_cede import ADAPTERS, GROUPS, NOT_WIRED, Acted, Desk, ceded, one_of
from scripts.n6_phase3_gate import Phase3
from tests import test_n6_takeover as tk

NOW = datetime(2026, 12, 27, 9, tzinfo=UTC)
CI = "R17R18"
ROOT = Path(n6_cede.__file__).resolve().parents[1]


class Base(tk.Base):
    """tk.Base writes a valid gate output and record for every group."""

    def setUp(self):
        super().setUp()
        self.receipts = self.root.resolve() / "receipts"
        self.receipts.mkdir()
        self.signed = Phase3(True, "signed")
        self.events: list[dict[str, object]] = []
        self.ran: list[str] = []

    def desk(self, **changes):
        def event(kind, **fields):
            self.events.append({"kind": kind, **fields})
        return Desk(**{"records": self.folder, "gates": self.gates, "phase3": lambda: self.signed,
                       "receipts": self.receipts, "now": lambda: NOW, "event": event, **changes})

    def n6(self):
        self.ran.append("n6")
        return "n6 did it"

    def conveyor(self):
        self.ran.append("conveyor")
        return "conveyor did it"

    def turn(self, key="k1", group=CI, desk=None, n6=None, conveyor=None):
        return one_of(group, n6 or self.n6, conveyor or self.conveyor, key, desk or self.desk())

    def files(self):
        return [json.loads(p.read_text(encoding="utf-8") or "null") for p in self.receipts.iterdir()]

    def assert_conveyor(self, reason, **kw):
        got = self.turn(**kw)
        self.assertEqual((got.who, got.reason, self.ran), ("conveyor", reason, ["conveyor"]))
        return got


class CededTests(Base):
    def assert_kept(self, reason, group=CI, desk=None):
        got = ceded(group, desk or self.desk())
        self.assertEqual((got.on, got.reason, bool(got)), (False, reason, False))

    def test_neg_no_record_conveyor_keeps_group(self):
        self.record_path(CI).unlink()
        self.assert_kept("takeover_" + self.ask(CI).reason)
        self.assertEqual(self.turn().who, "conveyor")
        self.assertEqual(self.ran, ["conveyor"])

    def test_neg_phase3_unsigned_keeps_group(self):
        self.signed = Phase3(False, "no_signature")
        self.assert_kept("phase3_no_signature")
        self.assert_conveyor("phase3_no_signature")

    def test_neg_broken_record_keeps_group(self):
        for raw in (b"", b"{", b"null", b"\xff\xfe", b"[]"):
            with self.subTest(raw=raw):
                self.record_path(CI).write_bytes(raw)
                self.assert_kept("takeover_" + self.ask(CI).reason)

    def test_neg_only_true_itself_is_a_signature(self):
        for on in (1, "yes", object(), None, 0):
            with self.subTest(on=on):
                self.assert_kept("phase3_x", desk=self.desk(phase3=lambda on=on: SimpleNamespace(on=on, reason="x")))
                with mock.patch.object(n6_cede, "is_taken_over", return_value=SimpleNamespace(on=on, reason="x")):
                    self.assert_kept("takeover_x")

    def test_neg_an_error_keeps_the_group(self):
        def broken():
            raise RuntimeError("x")
        self.assert_kept("error_RuntimeError", desk=self.desk(phase3=broken))
        self.assert_kept("error_AttributeError", desk=self.desk(phase3=lambda: None))
        with mock.patch.object(n6_cede, "is_taken_over", side_effect=OSError):
            self.assert_kept("error_OSError")

    def test_neg_unknown_group_is_refused_before_a_path_is_built(self):
        class Name(str):
            pass
        with mock.patch.object(n6_cede, "is_taken_over", side_effect=AssertionError("asked")):
            for group in ("", "R99", "../R21", "r21", Name(CI), None, 1, [CI], CI.encode()):
                with self.subTest(group=group):
                    self.assert_kept("unknown_group", group)

    def test_neg_groups_not_wired_stay_with_the_conveyor(self):
        self.assertTrue(self.ask("R26").on)  # even with a valid record
        for group, why in NOT_WIRED.items():
            self.assertIn("not wired here", why)
            self.assert_kept(why, group)

    def test_neg_revoked_returns_next_tick(self):
        self.assertEqual(self.turn("tick 1").who, "n6")
        self.record(CI, revoked=True)
        self.assertEqual(self.turn("tick 2").who, "conveyor")
        self.record(CI)
        self.signed = Phase3(False, "revoked")
        self.assertEqual(self.turn("tick 3").who, "conveyor")
        self.assertEqual(self.ran, ["n6", "conveyor", "conveyor"])

    def test_valid_record_cedes_one_group(self):
        for group in GROUPS[1:]:
            self.record_path(group).unlink()
        self.assertEqual([g for g in GROUPS if ceded(g, self.desk())], [CI])
        got = self.turn()
        self.assertEqual((got.who, got.reason, got.answer, got.reported), ("n6", "signed", "n6 did it", True))
        self.assertEqual(self.ran, ["n6"])
        self.assertEqual(self.files(), [{"group": CI, "key": "k1", "who": "n6", "reason": "signed",
                                         "ts": NOW.isoformat()}])


class OneOfTests(Base):
    def test_neg_never_both_act(self):
        for first_on in (True, False):
            for second_on in (True, False):
                with self.subTest(first_on=first_on, second_on=second_on):
                    self.ran.clear()
                    key = f"{first_on} {second_on}"
                    self.signed = Phase3(first_on, "x")
                    self.turn(key)
                    self.signed = Phase3(second_on, "x")
                    got = self.turn(key)
                    self.assertEqual((got.who, got.reason), ("nobody", "already_claimed"))
                    self.assertEqual(self.ran, ["n6" if first_on else "conveyor"])
        self.signed = Phase3(True, "signed")
        self.turn("k", group="R21")  # another group or key is another event
        self.turn("k", group="R31")
        self.assertEqual(self.ran[-2:], ["n6", "n6"])

    def test_neg_second_caller_between_the_check_and_the_act(self):
        inner = []

        def now():  # runs after the first caller's choice and before its claim
            if not inner:
                inner.append(None)
                inner[0] = self.turn(desk=self.desk(phase3=lambda: Phase3(False, "x")))
            return NOW
        outer = self.turn(desk=self.desk(now=now))
        self.assertEqual((inner[0].who, outer.who, self.ran), ("conveyor", "nobody", ["conveyor"]))

    def test_neg_record_revoked_during_the_act_never_makes_both_act(self):
        def act():
            self.record(CI, revoked=True)
            self.assertEqual(self.turn().who, "nobody")  # a second tick while the act runs
            return self.n6()
        self.assertEqual(self.turn(n6=act).who, "n6")
        self.assertEqual(self.turn().who, "nobody")
        self.assertEqual(self.ran, ["n6"])

    def test_neg_n6_error_after_claim_is_not_repeated_by_the_conveyor(self):
        def act():
            self.n6()
            raise OSError("the store failed after the act")
        got = self.turn(n6=act)
        self.assertEqual((got.who, got.reason), ("n6", "signed; act raised OSError"))
        self.assertEqual(self.events[-1]["reason"], got.reason)
        self.assertEqual(self.turn().who, "nobody")
        self.assertEqual((self.ran, len(self.files())), (["n6"], 1))

    def test_neg_error_before_claim_goes_to_the_conveyor(self):
        def broken():
            raise RuntimeError("x")
        self.assert_conveyor("error_RuntimeError", desk=self.desk(phase3=broken))
        self.assertEqual(self.turn().who, "nobody")  # the conveyor claimed it

    def test_neg_clock_error_goes_to_the_conveyor_and_still_claims(self):
        def broken():
            raise RuntimeError("x")
        self.assert_conveyor("clock_error_RuntimeError", desk=self.desk(now=broken))
        self.assertEqual(self.files()[0]["ts"], None)
        self.assertEqual(self.turn().who, "nobody")  # with a good clock N6 does not act a second time
        self.ran.clear()
        self.assert_conveyor("clock_error_TypeError", key="k2", desk=self.desk(now=lambda: "today"))

    def test_neg_no_n6_act_goes_to_the_conveyor(self):
        got = one_of(CI, None, self.conveyor, "k1", self.desk())
        self.assertEqual((got.who, got.reason), ("conveyor", "n6_act_not_callable"))
        self.assertEqual(self.turn().who, "nobody")

    def test_neg_conveyor_error_is_raised_again_and_keeps_the_receipt(self):
        def act():
            self.conveyor()
            raise ValueError("x")
        self.signed = Phase3(False, "x")
        with self.assertRaises(ValueError):
            self.turn(conveyor=act)
        self.assertEqual((self.events[-1]["who"], self.events[-1]["reason"]),
                         ("conveyor", "phase3_x; act raised ValueError"))
        self.assertEqual(self.turn().who, "nobody")

    def test_neg_an_interrupt_of_the_n6_act_is_not_swallowed(self):
        def act():
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.turn(n6=act)
        self.assertEqual((self.turn().who, self.ran), ("nobody", []))


class ReceiptTests(Base):
    def test_neg_bad_key_gets_no_receipt_and_never_n6(self):
        class Text(str):
            pass
        for key in ("", "a\nb", "a\0b", "\ud800", "\u202e", "x" * (n6_cede.KEY_CAP + 1), Text("k"), None, 7, b"k", ["k"]):
            with self.subTest(key=ascii(key)[:40]):
                self.ran.clear()
                self.assert_conveyor("no_receipt_bad_key", key=key)
                self.assertLessEqual(len(self.events[-1]["key"]), n6_cede.KEY_CAP)
                self.assertTrue(self.events[-1]["key"].isprintable())  # one line, and it can be encoded
        self.assertEqual(self.files(), [])
        self.assertEqual(self.turn("x" * n6_cede.KEY_CAP).who, "n6")

    def test_neg_unknown_group_gets_no_receipt(self):
        self.assert_conveyor("no_receipt_unknown_group", group="../R21")
        self.assertEqual(self.files(), [])

    def test_neg_bad_receipt_folder_never_n6(self):
        relative = Path(os.path.relpath(self.receipts)) if self.receipts.drive == Path.cwd().drive else Path("receipts")
        for folder, reason in ((relative, "no_receipt: receipt folder is not absolute"),
                               (self.root.resolve() / "none", "no_receipt_FileNotFoundError"),
                               (str(self.receipts), "no_receipt_AttributeError")):
            with self.subTest(folder=folder):
                self.ran.clear()
                self.assert_conveyor(reason, desk=self.desk(receipts=folder))
        self.assertEqual(self.files(), [])

    def test_neg_half_written_receipt_stays_and_the_conveyor_acts(self):
        real = open

        def full(*args, **kw):
            handle = mock.MagicMock(wraps=real(*args, **kw))
            handle.__exit__.side_effect = lambda *_: handle.close()
            handle.write.side_effect = OSError("disk full")
            return handle
        with mock.patch.object(n6_cede, "open", full, create=True):
            self.assert_conveyor("half_receipt_OSError")
        self.assertEqual((self.turn().who, self.ran), ("nobody", ["conveyor"]))

    def test_only_a_certain_no_releases_the_key(self):
        for happened, second in ((False, "n6"), (None, "nobody"), (True, "nobody"), (0, "nobody")):
            with self.subTest(happened=happened):
                key = f"k{happened!r}"
                got = self.turn(key, n6=lambda h=happened: Acted(h, "why"))
                self.assertEqual((got.who, got.reason), ("n6", "signed; why"))
                self.assertEqual(self.turn(key).who, second)
        for i, answer in enumerate((False, None, (False, "why", None))):  # not Acted: nothing is known
            self.turn(f"plain {i}", n6=lambda a=answer: a)
            self.assertEqual(self.turn(f"plain {i}").who, "nobody")

    def test_neg_a_receipt_that_cannot_be_released_is_reported(self):
        with mock.patch.object(Path, "unlink", side_effect=PermissionError):
            got = self.turn(n6=lambda: Acted(False, "why"))
        self.assertEqual(got.reason, "signed; why; receipt not released PermissionError")
        self.assertEqual(self.turn().who, "nobody")

    def test_a_conveyor_no_without_a_receipt_does_not_crash(self):
        got = self.turn(key="", conveyor=lambda: Acted(False, "why"))
        self.assertEqual((got.who, got.reason), ("conveyor", "no_receipt_bad_key; why"))

    def test_one_event_per_decision(self):
        self.turn()
        self.turn()
        self.signed = Phase3(False, "x")
        self.turn("k2")
        self.assertEqual(self.events, [
            {"kind": "n6_cede", "group": CI, "key": "k1", "who": "n6", "reason": "signed"},
            {"kind": "n6_cede", "group": CI, "key": "k1", "who": "nobody", "reason": "already_claimed"},
            {"kind": "n6_cede", "group": CI, "key": "k2", "who": "conveyor", "reason": "phase3_x"}])

    def test_neg_broken_event_function_changes_nothing(self):
        def broken(*_, **__):
            raise RuntimeError("x")
        got = self.turn(desk=self.desk(event=broken))
        self.assertEqual((got.who, got.answer, got.reported, self.ran), ("n6", "n6 did it", False, ["n6"]))


MAIN = "b" * 40
SHA = "a" * 40


class Claims(set):
    def claim(self, sha):
        return not (sha in self or self.add(sha))

    release = set.remove


class AdapterTests(Base):
    """Each case: the real act module behind its adapter. happened is what one_of releases on."""

    def ci(self, answer=True, desk=None, seen=None):
        test_id = "tests.test_alpha.AlphaTests.test_one"
        decision = n6_cifix.decide_ci(CiVerdict(SHA, "red", "r", ("shard 1/2",), (test_id,)), "INT94", "INT94",
                                      lambda: [{"event": "int_candidate", "int": "INT94", "sha": SHA}], ())
        return ADAPTERS[CI](desk or self.desk(), decision=decision, seen=Claims() if seen is None else seen,
                            queue_fix=lambda job: self.effect(answer, job["sha"]))

    def seq(self, answer=True, desk=None, seen=None):
        def cand(name, n, age):
            return {"id": name, "picks": [f"{n:040x}"], "files": [f"{name}.py"], "key": "auto", "protected": False,
                    "patch_ids": [f"{n + 1000:040x}"], "age_s": age, "base": MAIN}
        order = n6_intseq.sequence([cand("INT-1", 1, 30), cand("INT-2", 2, 20)], MAIN)
        return ADAPTERS["R31"](desk or self.desk(), sequence=order, judged_on=MAIN, main_sha=MAIN,
                               dispatch=lambda i: self.effect(answer, i), seen={} if seen is None else seen)

    def clean(self, answer=True, desk=None):
        base = self.root.resolve() / "worktrees"
        (base / "L1").mkdir(parents=True, exist_ok=True)

        def remove(worktree, branch):
            if answer is True:
                os.rmdir(worktree)
            return self.effect(answer, branch)
        return ADAPTERS["R21"](
            desk or self.desk(), remove=remove, worktrees=str(base),
            probe=lambda _w, branch: {"clean": True, "running": False, "branch": branch, "head": SHA},
            plan=[{"lane": "L1", "verdict": "remove", "worktree": str(base / "L1"), "branch": "worktree-L1",
                   "head": SHA, "commits": None, "on_main": [SHA]}])

    def power(self, answer=0, desk=None, idle=600):
        plan = presence.PowerProposal(presence.AWAY, "JarvisFocus", True)
        ref = "present->away@1"
        own = self.root.resolve() / "power"
        own.mkdir(exist_ok=True)
        return ADAPTERS["R10"](
            desk or self.desk(), proposal=plan, ref=ref, approval=presence.PowerApproval(plan, ref),
            approved_at=10_000.0, now=10_000.0, max_age_s=900, pace=presence.Pace(3, 5, 10, power_switch=True),
            query_rc=0, query_out="Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)",
            idle_s=lambda: idle, switch=lambda p: self.effect(answer, p), receipts=own)

    def effect(self, answer, what):
        self.ran.append(what)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def test_done(self):
        for act, what in ((self.ci, SHA), (self.seq, "INT-1"), (self.clean, "worktree-L1"), (self.power, mock.ANY)):
            with self.subTest(act=act.__name__):
                self.ran.clear()
                got = act()
                self.assertIs(got.happened, True, got)
                self.assertEqual(self.ran, [what])

    def test_neg_a_record_revoked_before_the_effect_stops_every_adapter(self):
        off = self.desk(phase3=lambda: Phase3(False, "x"))
        for act in (self.ci, self.seq, self.clean, self.power):
            with self.subTest(act=act.__name__):
                got = act(desk=off)
                self.assertIs(got.happened, False, got)
        self.assertEqual(self.ran, [])

    def test_neg_an_effect_that_raised_is_not_known(self):
        for act in (self.ci, self.seq, self.clean, self.power):
            with self.subTest(act=act.__name__):
                got = act(OSError("after the act"))
                self.assertIsNone(got.happened, got)

    def test_neg_a_plain_no_of_the_effect(self):
        self.assertIs(self.ci(False).happened, False)
        self.assertIs(self.seq(False).happened, False)
        self.assertIsNone(self.clean(False).happened)  # a part of the folder may be gone
        self.assertIsNone(self.power(1).happened)
        for act in (self.ci, self.seq):  # an odd answer is not a no
            self.assertIsNone(act(None).happened)
            self.assertIsNone(act(0).happened)

    def test_neg_an_earlier_claim_is_not_a_no(self):
        broken = Claims()
        broken.claim = mock.Mock(side_effect=OSError)
        self.assertIsNone(self.ci(seen=Claims({SHA})).happened)
        self.assertIsNone(self.ci(seen=broken).happened)
        self.assertIsNone(self.seq(seen={"INT-1": MAIN}).happened)
        self.power()
        self.ran.clear()
        got = self.power()
        self.assertEqual((got.happened, got.detail, self.ran), (None, "approval used", []))

    def test_through_one_of(self):
        got = self.turn(SHA, n6=self.ci)
        self.assertEqual((got.who, got.reason, self.ran), ("n6", "signed; queued: queued", [SHA]))
        self.assertEqual(self.turn(SHA, n6=self.ci).who, "nobody")


class BoundaryTests(unittest.TestCase):
    def test_every_group_is_named_once(self):
        self.assertEqual(sorted([*ADAPTERS, *NOT_WIRED]), sorted(GROUPS))

    def test_neg_no_push_process_or_network_import(self):
        tree = ast.parse(Path(n6_cede.__file__).read_text(encoding="utf-8"))
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {f"{n.module}.{a.name}" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        self.assertEqual({n for n in names if n.startswith("jarvis")}, {
            "jarvis.n6_act_ci", "jarvis.n6_act_clean", "jarvis.n6_act_power", "jarvis.n6_act_seq",
            "jarvis.n6_act_power._bad_folder", "jarvis.n6_takeover.GROUPS", "jarvis.n6_takeover.is_taken_over"})
        self.assertFalse({n.split(".")[0] for n in names} & {"subprocess", "socket", "urllib", "http", "os", "asyncio"})

    def test_nothing_uses_it_yet(self):
        users = [p.name for d in ("scripts", "jarvis") for p in (ROOT / d).glob("*.py")
                 if p.name != "n6_cede.py" and b"n6_cede" in p.read_bytes()]
        self.assertEqual(users, [])


if __name__ == "__main__":
    unittest.main()
