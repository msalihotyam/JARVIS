"""N6CEDECORE1: N6 or the conveyor, never both, and the conveyor whenever anything is in doubt.

Every negative starts from a desk where R17R18 is validly ceded and changes one thing. Temp folders,
an injected clock and injected acts only.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import os
import stat
import tempfile
import threading
import unittest
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import n6_act_reader, n6_cifix, n6_intseq
from jarvis import n6_presence as presence
from jarvis.n6_ci_watch import CiVerdict
from jarvis.n6_takeover import RETIRED, Takeover
from scripts import n6_cede
from scripts.n6_cede import ADAPTERS, GROUPS, NOT_WIRED, Acted, Desk, ceded, one_of
from scripts.n6_phase3_gate import Phase3
from tests import test_n6_takeover as tk

NOW = datetime(2026, 12, 27, 9, tzinfo=UTC)
CI = "R17R18"
ROOT = Path(n6_cede.__file__).resolve().parents[1]
OFF = Phase3(False, "x")


def users(root):
    """Every Python file below scripts/ and jarvis/ that names n6_cede, except the module itself."""
    return sorted(p.relative_to(root).as_posix() for d in ("scripts", "jarvis") for p in (root / d).rglob("*.py")
                  if p != root / "scripts" / "n6_cede.py" and b"n6_cede" in p.read_bytes())


class Base(tk.Base):
    """tk.Base writes a valid gate output and record for every group."""

    def setUp(self):
        super().setUp()
        self.receipts = self.root.resolve() / "receipts"
        self.receipts.mkdir()
        self.signed = Phase3(True, "signed")
        self.events: list[dict[str, object]] = []
        self.ran: list[str] = []
        memory = mock.patch.object(n6_cede, "_CONVEYOR_ACTED", OrderedDict(), create=True)
        memory.start()  # it belongs to the process: each test gets its own
        self.addCleanup(memory.stop)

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

    def assert_nobody(self, reason, **kw):
        """Nobody acts in this call, and the event says so."""
        before = list(self.ran)
        got = self.turn(**kw)
        self.assertEqual((got.who, got.reason, self.ran), ("nobody", reason, before))
        self.assertEqual((self.events[-1]["who"], self.events[-1]["reason"]), ("nobody", reason))
        return got

    def no_open(self, error=PermissionError):
        return mock.patch.object(n6_cede, "open", side_effect=error, create=True)

    def full_disk(self, error=None):
        """The receipt is created, then writing it fails."""
        real = open

        def full(*args, **kw):
            handle = mock.MagicMock(wraps=real(*args, **kw))
            handle.__exit__.side_effect = lambda *_: handle.close()
            handle.write.side_effect = error or OSError("disk full")
            return handle
        return mock.patch.object(n6_cede, "open", full, create=True)


class CededTests(Base):
    def assert_kept(self, reason, group=CI, desk=None):
        got = ceded(group, desk or self.desk())
        self.assertEqual((got.on, got.reason, bool(got)), (False, reason, False))

    def test_neg_no_record_conveyor_keeps_group(self):
        self.record_path(CI).unlink()
        self.assert_kept("takeover_" + self.ask(CI).reason)
        self.assertEqual(self.turn().who, "conveyor")
        self.assertEqual(self.ran, ["conveyor"])

    def test_neg_a_signed_r10_stays_with_the_conveyor(self):
        """N6R10OUT1: a retired group is never ceded; with a quiet desk that is no news, as with no record."""
        self.gate("R10", tk.gate_output(len(GROUPS) - 1))
        self.assertTrue(ceded(GROUPS[-1], self.desk()))
        self.assert_kept("retired_group", group="R10")
        self.assert_conveyor("retired_group", group="R10")
        self.assertEqual([(e["who"], e["reason"]) for e in self.events], [("conveyor", "retired_group")])
        self.assertEqual([(f["group"], f["who"]) for f in self.files()], [("R10", "conveyor")])
        self.ran.clear()
        self.assert_conveyor("receipt_of_an_earlier_call", group="R10")  # as for a group without a record
        self.events.clear()
        self.ran.clear()
        self.assert_conveyor("retired_group", group="R10", key="k2", desk=self.desk(quiet=True))
        self.assertEqual(self.events, [])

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
                self.assert_kept("phase3_x", desk=self.desk(phase3=lambda on=on: Phase3(on, "x")))
                with mock.patch.object(n6_cede, "is_taken_over", return_value=SimpleNamespace(on=on, reason="x")):
                    self.assert_kept("takeover_x")

    def test_neg_only_the_phase3_type_is_a_signature(self):
        class Sub(Phase3):
            pass
        for answer in (Takeover(True, "signed"), Sub(True, "signed"), SimpleNamespace(on=True, reason="signed"),
                       n6_cede.Ceded(True, "signed"), Phase3, True, None, "signed", {"on": True}):
            with self.subTest(answer=answer):
                self.ran.clear()
                desk = self.desk(phase3=lambda a=answer: a)
                self.assert_kept("phase3_not_signed", desk=desk)
                self.assert_conveyor("phase3_not_signed", key=repr(answer)[:60], desk=desk)

    def test_neg_an_error_keeps_the_group(self):
        def broken():
            raise RuntimeError("x")
        self.assert_kept("error_RuntimeError", desk=self.desk(phase3=broken))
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
        self.assertEqual(NOT_WIRED, {})  # N6CEDEPUSH2: the push was the last one
        with mock.patch.dict(NOT_WIRED, {"R19R20": "not wired here: a test"}):
            for group, why in NOT_WIRED.items():
                self.assertIn("not wired here", why)
                self.assert_kept(why, group)

    def test_unc_records_refused(self):
        """Even a look at such a path would use the network, so the takeover reader never gets it."""
        with mock.patch.object(n6_cede, "is_taken_over", side_effect=AssertionError("asked")):
            for name in ("records", "gates"):
                for folder in (r"\\server\share\n6", "//server/share/n6", r"\\?\C:\n6", r"\\.\C:\n6"):
                    with self.subTest(name=name, folder=folder):
                        self.assert_kept(f"{name}_unc_or_device", desk=self.desk(**{name: Path(folder)}))
            self.assert_kept("records_unc_or_device", desk=self.desk(records=r"\\server\share\n6"))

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

    def test_neg_second_caller_between_a_look_and_the_create(self):
        """The whole second call runs right before the file is made: only one atomic step refuses the first."""
        real, inner = open, []

        def late(*args, **kw):
            if not inner:
                inner.append(None)
                inner[0] = self.turn(desk=self.desk(phase3=lambda: OFF))
            return real(*args, **kw)
        with mock.patch.object(n6_cede, "open", late, create=True):
            outer = self.turn()
        self.assertEqual((inner[0].who, outer.who, outer.reason), ("conveyor", "nobody", "already_claimed"))
        self.assertEqual((self.ran, [f["who"] for f in self.files()]), (["conveyor"], ["conveyor"]))

    def test_neg_n6_first_then_no_receipt_is_nobody(self):
        self.assertEqual(self.turn().who, "n6")
        for error in (PermissionError, OSError, RuntimeError):
            with self.no_open(error):
                self.assert_nobody(f"no_receipt_{error.__name__}")
        moved = self.receipts.rename(self.root.resolve() / "moved")
        self.assert_nobody("no_receipt_FileNotFoundError")
        moved.rename(self.receipts)
        self.assert_nobody("already_claimed")
        self.assertEqual(self.ran, ["n6"])

    def test_neg_conveyor_first_without_a_receipt_then_never_n6(self):
        for name, broken in (("open", self.no_open), ("half", self.full_disk)):
            with self.subTest(name=name):
                self.ran.clear()
                with broken():
                    self.assertEqual(self.turn(name, desk=self.desk(phase3=lambda: OFF)).who, "conveyor")
                for path in self.receipts.iterdir():
                    path.unlink()  # the folder is repaired or replaced
                self.assert_nobody("conveyor_acted_before", key=name)
                self.assert_nobody("conveyor_acted_before", key=name)
                self.assertEqual((self.ran, self.files()), (["conveyor"], []))
                self.assertEqual(self.turn(name, group="R21").who, "n6")  # another group is another event
                self.assertEqual(self.turn(name, desk=self.desk(phase3=lambda: OFF)).who, "conveyor")

    def test_neg_conveyor_error_without_a_receipt_is_remembered(self):
        with self.no_open(), self.assertRaises(ValueError):
            self.turn(desk=self.desk(phase3=lambda: OFF), conveyor=mock.Mock(side_effect=ValueError))
        self.assert_nobody("conveyor_acted_before")

    def test_neg_conveyor_acts_between_the_choice_and_the_claim_of_n6(self):
        def now():
            with self.no_open():
                self.turn(desk=self.desk(phase3=lambda: OFF))
            return NOW
        self.assertEqual(self.turn(desk=self.desk(now=now)).reason, "conveyor_acted_before")
        self.assertEqual(self.ran, ["conveyor"])

    def test_neg_n6_cannot_slip_in_while_the_key_is_remembered(self):
        """A second thread asks for N6 at the moment the key is not in the memory (yet, or for a new place)."""
        main, arrived, other = threading.get_ident(), threading.Event(), []

        class Lock:
            lock = threading.RLock()

            def __enter__(self):
                if threading.get_ident() != main:
                    arrived.set()  # it waits here until the first call has remembered the key
                self.lock.acquire()

            def __exit__(self, *_):
                self.lock.release()

        class Memory(OrderedDict):
            def pop(self, *args):
                super().pop(*args)
                arrived.clear()
                other.append(threading.Thread(target=late))
                other[-1].start()
                case.assertTrue(arrived.wait(60))

        def late():
            try:
                self.turn()
            finally:
                arrived.set()
        case, off = self, self.desk(phase3=lambda: OFF, receipts=self.root.resolve() / "gone")
        with mock.patch.object(n6_cede, "_DECIDING", Lock(), create=True), \
                mock.patch.object(n6_cede, "_CONVEYOR_ACTED", Memory()):
            for count in (1, 2):
                self.turn(desk=off)
                other[-1].join(60)
                self.assertEqual((len(other), self.ran), (count, ["conveyor"] * count))
        self.assertEqual(self.files(), [])

    def test_neg_a_str_subclass_is_remembered_as_its_plain_text(self):
        class Text(str):
            __hash__ = None  # never asked

        off = self.desk(phase3=lambda: OFF)
        self.turn(Text("k1"), desk=off)
        self.turn("k2", group=Text(CI))
        self.assert_nobody("conveyor_acted_before", key="k1")
        self.assert_nobody("conveyor_acted_before", key="k2")
        self.assertEqual(self.ran, ["conveyor", "conveyor"])

    def new_receipts(self):
        """The receipts folder is replaced by an empty one."""
        self.receipts.rename(self.root.resolve() / f"old {len(list(self.root.iterdir()))}")
        self.receipts.mkdir()

    def test_decision_with_receipt_remembered(self):
        def broken():
            raise RuntimeError("x")
        for name, desk in (("not ceded", self.desk(phase3=lambda: OFF)), ("clock", self.desk(now=broken))):
            with self.subTest(name=name):
                self.ran.clear()
                self.assertEqual(self.turn(name, desk=desk).who, "conveyor")
                self.assertEqual(len(self.files()), 1)
                self.new_receipts()
                self.assert_nobody("conveyor_acted_before", key=name)
                self.assertEqual((self.ran, self.files()), (["conveyor"], []))

    def test_neg_what_the_conveyor_did_not_act_on_is_not_remembered(self):
        with self.no_open():  # ceded, no clock, no receipt: nobody acted
            self.assert_nobody("no_receipt_PermissionError", desk=self.desk(now=lambda: "today"))
        self.assertEqual(self.turn().who, "n6")
        self.assert_nobody("already_claimed", desk=self.desk(phase3=lambda: OFF))
        self.assertEqual((self.ran, list(n6_cede._CONVEYOR_ACTED)), (["n6"], []))

    def test_neg_a_refused_conveyor_attempt_does_not_block_n6(self):
        """While N6 holds the claim the conveyor is refused; N6 then says no, so N6 may try again."""
        def act():
            self.assert_nobody("already_claimed", desk=self.desk(phase3=lambda: OFF))
            return Acted(False, "why")
        self.assertEqual(self.turn(n6=act).reason, "signed; why")
        self.assertEqual((self.turn().who, self.ran), ("n6", ["n6"]))

    def test_conveyor_false_clears_key(self):
        class Text(str):
            pass

        off = self.desk(phase3=lambda: OFF)
        for name, broken in (("open", self.no_open), ("half", self.full_disk), ("receipt", contextlib.nullcontext)):
            with self.subTest(name=name):
                self.ran.clear()
                with broken():
                    self.assertEqual(self.turn(Text(name) if name == "open" else name, desk=off,
                                               conveyor=lambda: Acted(False, "why")).who, "conveyor")
                self.assertEqual((self.turn(name).who, self.ran), ("n6", ["n6"]))

    def test_neg_only_a_certain_no_of_the_conveyor_clears_the_key(self):
        off = self.desk(phase3=lambda: OFF)
        for i, answer in enumerate((Acted(None, "x"), Acted(True, "x"), Acted(0, "x"), False, None)):
            with self.subTest(answer=answer):
                with self.no_open():
                    self.turn(f"k{i}", desk=off, conveyor=lambda a=answer: a)
                self.assert_nobody("conveyor_acted_before", key=f"k{i}")

    def test_neg_a_later_no_keeps_an_older_act_in_the_memory(self):
        off = self.desk(phase3=lambda: OFF)
        with self.no_open():
            self.turn(desk=off)  # it acted
            for _ in range(2):
                self.turn(desk=off, conveyor=lambda: Acted(False, "why"))
        self.assert_nobody("conveyor_acted_before")

    def test_neg_a_no_keeps_an_act_that_came_during_it(self):
        off = self.desk(phase3=lambda: OFF)

        def act():
            self.turn(desk=off)  # a second tick acts while this one finds nothing to do
            return Acted(False, "why")
        with self.no_open():
            self.turn(desk=off, conveyor=act)
        self.assert_nobody("conveyor_acted_before")
        self.assertEqual(self.ran, ["conveyor"])

    def test_a_no_whose_key_left_the_memory_does_not_crash(self):
        def act():
            n6_cede._CONVEYOR_ACTED.clear()  # as if MEMORY_CAP other keys came in between
            return Acted(False, "why")
        self.assertEqual(self.turn(desk=self.desk(phase3=lambda: OFF), conveyor=act).reason, "phase3_x; why")

    def test_the_memory_is_bounded_and_the_oldest_goes_first(self):
        off = self.desk(phase3=lambda: OFF)
        with mock.patch.object(n6_cede, "MEMORY_CAP", 3, create=True):
            with self.no_open():
                for key in ("a", "b", "c", "a", "d"):  # a acted again, so b is the oldest
                    self.turn(key, desk=off)
            self.assertEqual([k for _, k in n6_cede._CONVEYOR_ACTED], ["c", "a", "d"])
            self.assertEqual([self.turn(k).who for k in "abcd"], ["nobody", "n6", "nobody", "nobody"])

    def test_a_ceded_group_is_asked_again_at_the_next_tick(self):
        for name, broken, reason in (("open", self.no_open, "no_receipt_PermissionError"),
                                     ("half", self.full_disk, "no_receipt_half_OSError")):
            with self.subTest(name=name):
                self.ran.clear()
                with broken():
                    self.assert_nobody(reason, key=name)
                self.assertEqual(self.turn(name).who, "n6")
                self.assertEqual(self.ran, ["n6"])

    def test_neg_a_ceded_group_without_clock_or_n6_act_and_receipt_is_nobody(self):
        with self.no_open():
            self.assert_nobody("no_receipt_PermissionError", desk=self.desk(now=lambda: "today"))
            got = one_of(CI, None, self.conveyor, "k1", self.desk())
        self.assertEqual((got.who, self.ran), ("nobody", []))

    def test_neg_no_conveyor_act_takes_no_receipt(self):
        off = self.desk(phase3=lambda: OFF)
        for act in (None, "conveyor", 0):
            with self.subTest(act=act):
                with self.assertRaises(TypeError):
                    one_of(CI, self.n6, act, "k1", off)
                self.assertEqual((self.events[-1]["who"], self.events[-1]["reason"]),
                                 ("nobody", "phase3_x; conveyor_act_not_callable"))
                self.assertEqual((self.files(), self.ran), ([], []))
        self.assertEqual(self.turn(desk=off).who, "conveyor")
        self.assertEqual(one_of(CI, self.n6, None, "k2", self.desk()).who, "n6")  # not needed for N6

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
    def test_neg_bad_key_gets_no_receipt_and_no_act_of_a_ceded_group(self):
        class Text(str):
            pass
        for key in ("", "a\nb", "a\0b", "\ud800", "\u202e", "x" * (n6_cede.KEY_CAP + 1), Text("k"), None, 7, b"k", ["k"]):
            with self.subTest(key=ascii(key)[:40]):
                self.ran.clear()
                self.assert_nobody("no_receipt_bad_key", key=key)
                self.assert_conveyor("no_receipt_bad_key", key=key, desk=self.desk(phase3=lambda: OFF))
                self.assertLessEqual(len(self.events[-1]["key"]), n6_cede.KEY_CAP)
                self.assertTrue(self.events[-1]["key"].isprintable())  # one line, and it can be encoded
        # a key that no receipt can ever hold takes no place in the memory
        self.assertEqual((self.files(), list(n6_cede._CONVEYOR_ACTED)), ([], [(CI, "k")]))
        self.assertEqual(self.turn("x" * n6_cede.KEY_CAP).who, "n6")

    def test_neg_unknown_group_gets_no_receipt(self):
        class Name(str):
            pass
        for group in ("../R21", Name(CI)):
            with self.subTest(group=type(group).__name__):
                self.ran.clear()
                self.assert_conveyor("no_receipt_unknown_group", group=group)
                self.assertEqual(self.files(), [])

    def test_neg_bad_receipt_folder_never_n6_and_no_act_of_a_ceded_group(self):
        relative = Path(os.path.relpath(self.receipts)) if self.receipts.drive == Path.cwd().drive else Path("receipts")
        for folder, reason in ((relative, "no_receipt: receipt folder is not absolute"),
                               (self.root.resolve() / "none", "no_receipt_FileNotFoundError"),
                               (str(self.receipts), "no_receipt_AttributeError")):
            with self.subTest(folder=folder):
                self.ran.clear()
                self.assert_nobody(reason, desk=self.desk(receipts=folder))
                self.assert_conveyor(reason, desk=self.desk(receipts=folder, phase3=lambda: OFF))
        self.assertEqual(self.files(), [])

    def test_neg_half_written_receipt_of_the_conveyor_stays(self):
        with self.full_disk():
            self.assert_conveyor("no_receipt_half_OSError", desk=self.desk(phase3=lambda: OFF))
        self.assertEqual((self.turn().reason, self.ran), ("already_claimed", ["conveyor"]))

    def test_an_earlier_receipt_does_not_stop_a_group_nobody_signed_for(self):  # CDX-FIX2 F5
        self.record_path(CI).unlink()
        self.turn()
        half = next(self.receipts.iterdir())
        for raw in (half.read_bytes(), b"", half.read_bytes()[:20]):  # whole, and as a crash leaves it
            with self.subTest(raw=raw[:9]):
                half.write_bytes(raw)
                self.ran.clear()
                self.assert_conveyor("receipt_of_an_earlier_call")

    def test_neg_a_receipt_of_n6_stops_the_conveyor_without_a_record_too(self):
        self.turn()
        self.assertEqual(self.ran, ["n6"])
        self.record_path(CI).unlink()
        self.assert_nobody("already_claimed")
        receipt = next(self.receipts.iterdir())
        receipt.write_bytes(b" " * (n6_cede.RECEIPT_MAX + 1))  # too big to say who it names
        self.assert_nobody("already_claimed")
        with mock.patch.object(n6_cede, "_n6_took", return_value=False):
            self.assertEqual(self.turn().who, "conveyor")

    def test_neg_a_record_that_is_there_but_not_valid_keeps_the_old_answer(self):
        self.turn(desk=self.desk(phase3=lambda: OFF))
        self.assertEqual(self.ran, ["conveyor"])
        self.assert_nobody("already_claimed", desk=self.desk(phase3=lambda: OFF))

    def test_neg_a_half_receipt_that_cannot_be_removed_is_reported(self):
        with self.full_disk(), mock.patch.object(Path, "unlink", side_effect=PermissionError):
            self.assert_nobody("no_receipt_half_OSError; receipt not released PermissionError")
        self.assert_nobody("already_claimed")

    def test_neg_a_receipt_of_another_call_is_not_released(self):
        """The folder is swapped during the act, and another call makes the same receipt in the new one."""
        def act():
            self.receipts.rename(self.root.resolve() / "moved")
            self.receipts.mkdir()
            self.assertEqual(self.turn(desk=self.desk(phase3=lambda: OFF)).who, "conveyor")
            return Acted(False, "why")
        got = self.turn(n6=act)
        self.assertEqual((got.who, got.reason), ("n6", "signed; why; receipt not released: another file"))
        self.assertEqual([f["who"] for f in self.files()], ["conveyor"])
        self.assertEqual((self.turn().who, self.ran), ("nobody", ["conveyor"]))

    def test_folder_swapped_before_unlink_kept(self):
        """The folder is swapped right after the last look, when another call's receipt could be deleted."""
        real, looks, refused = n6_cede._identity, [], []

        def swapped(path):
            found = real(path)
            looks.append(path)
            if len(looks) == 2:  # the first look is the claim's own
                try:
                    self.receipts.rename(self.root.resolve() / "moved")
                except PermissionError:
                    refused.append(path)
                else:
                    self.receipts.mkdir()
                    path.write_text('{"who": "conveyor"}', encoding="utf-8")
            return found
        with mock.patch.object(n6_cede, "_identity", swapped):
            got = self.turn(n6=lambda: Acted(False, "why"))
        if not refused:  # a system that lets a held folder go: then the other receipt must be there
            self.assertEqual([f["who"] for f in self.files()], ["conveyor"])
        self.assertEqual((got.reason, looks[1:]), ("signed; why", refused))
        self.assertEqual(list(self.receipts.iterdir()), [])  # ours is gone and nothing else was left
        self.assertEqual(self.turn().who, "n6")

    def test_neg_a_receipt_is_kept_when_its_folder_cannot_be_held(self):
        def act():
            blocked = self.no_open()
            blocked.start()
            self.addCleanup(blocked.stop)
            return Acted(False, "why")
        got = self.turn(n6=act)
        self.assertEqual(got.reason, "signed; why; receipt not released PermissionError")
        self.assertEqual([f["who"] for f in self.files()], ["n6"])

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
        got = self.turn(key="", desk=self.desk(phase3=lambda: OFF), conveyor=lambda: Acted(False, "why"))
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

    def test_huge_number_keeps_event(self):
        """Python refuses to write such a number as text."""
        off = self.desk(phase3=lambda: OFF)
        for group, key, shown in ((CI, 10**5000, (CI, "unprintable")), (10**5000, "k", ("unprintable", "k"))):
            with self.subTest(shown=shown):
                got = self.turn(key, group=group, desk=off)
                self.assertEqual((got.who, got.reported), ("conveyor", True))
                self.assertEqual((self.events[-1]["group"], self.events[-1]["key"]), shown)
        self.assertEqual(len(self.events), 2)

    def test_neg_broken_event_function_changes_nothing(self):
        def broken(*_, **__):
            raise RuntimeError("x")
        got = self.turn(desk=self.desk(event=broken))
        self.assertEqual((got.who, got.answer, got.reported, self.ran), ("n6", "n6 did it", False, ["n6"]))


MAIN = "b" * 40
SHA = "a" * 40


class LiveTests(Base):
    """What the module needs before a call site uses it (CDX-N6CEDECORE1FIX F1, F4, F5, F8)."""

    def test_neg_an_emptied_receipts_folder_frees_no_key(self):  # F1
        off = self.desk(phase3=lambda: OFF)
        self.assert_conveyor("phase3_x", desk=off)
        for path in self.receipts.iterdir():
            path.unlink()
        self.assert_nobody("conveyor_acted_before")
        self.assertEqual(self.files(), [])

    def test_a_certain_no_of_the_conveyor_frees_its_key(self):  # F4
        for number, desk in enumerate((self.desk(phase3=lambda: OFF),
                                       self.desk(phase3=lambda: OFF, receipts=self.root / "absent"))):
            with self.subTest(number=number):
                self.ran.clear()
                self.turn(f"k{number}", desk=desk, conveyor=lambda: Acted(False, "nothing"))
                self.assertEqual((self.turn(f"k{number}").who, self.ran), ("n6", ["n6"]))

    def test_neg_an_unknown_end_of_the_conveyor_keeps_its_key(self):
        self.turn(desk=self.desk(phase3=lambda: OFF, receipts=self.root / "absent"),
                  conveyor=lambda: Acted(None, "not known"))
        self.assert_nobody("conveyor_acted_before")

    def test_neg_a_no_never_frees_the_entry_of_another_call(self):  # F4: only its own token
        off = self.desk(phase3=lambda: OFF, receipts=self.root / "absent")

        def outer():
            self.turn(desk=off)  # the same key again, and this one acts
            return Acted(False, "the outer call did nothing")
        self.turn(desk=off, conveyor=outer)
        self.assertEqual(self.ran, ["conveyor"])
        self.assert_nobody("conveyor_acted_before")

    def test_neg_a_later_no_never_frees_an_earlier_act(self):
        off = self.desk(phase3=lambda: OFF, receipts=self.root / "absent")
        self.turn(desk=off)
        self.turn(desk=off, conveyor=lambda: Acted(False, "nothing this time"))
        self.assert_nobody("conveyor_acted_before")

    def test_neg_a_refused_conveyor_attempt_is_not_remembered(self):  # F8
        def n6():
            self.assertEqual(self.turn(desk=self.desk(phase3=lambda: OFF)).reason, "already_claimed")
            return Acted(False, "nothing")
        self.assertEqual(self.turn(n6=n6).who, "n6")
        self.assertEqual((self.turn().who, self.ran), ("n6", ["n6"]))

    def test_neg_unc_and_device_folders_build_no_desk(self):  # F5
        with mock.patch.object(Path, "is_dir", side_effect=AssertionError("looked")):
            for folder in ("\\\\srv\\share\\x", "//srv/share/x", "\\\\?\\C:\\x", "\\\\.\\C:\\x"):
                with self.subTest(folder=folder), self.assertRaisesRegex(ValueError, "UNC or device path"):
                    n6_cede.desk_at(Path(folder), lambda: 0.0, mock.Mock())

    def test_quiet_hides_only_the_conveyor_without_a_record(self):
        def broken():
            raise OSError("x")
        quiet = self.desk(quiet=True)
        self.turn("signed", desk=quiet)
        self.turn("signed", desk=quiet)
        self.turn("unsigned", desk=self.desk(quiet=True, phase3=lambda: OFF))
        self.assertEqual([e["who"] for e in self.events], ["n6", "nobody", "conveyor"])
        self.record_path(CI).unlink()
        self.turn("none", desk=quiet)
        with self.assertRaises(OSError):
            self.turn("raised", desk=quiet, conveyor=broken)
        self.assertEqual(len(self.events), 3)
        self.turn("loud")
        self.assertEqual(self.events[-1]["reason"], n6_cede.NO_RECORD)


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
        """R10 is retired, so its adapter is asked as if the group were still ceded; a given desk decides itself."""
        still = mock.patch.object(n6_cede, "ceded", return_value=n6_cede.Ceded(True, "signed"))
        with contextlib.nullcontext() if desk else still:
            return self._power(answer, desk, idle)

    def _power(self, answer, desk, idle):
        plan = presence.PowerProposal(presence.AWAY, "JarvisFocus", True)
        ref = "present->away@1"
        own = self.root.resolve() / "power"
        own.mkdir(exist_ok=True)
        return ADAPTERS["R10"](
            desk or self.desk(), proposal=plan, ref=ref, approval=presence.PowerApproval(plan, ref),
            approved_at=10_000.0, now=10_000.0, max_age_s=900, pace=presence.Pace(3, 5, 10, power_switch=True),
            query_rc=0, query_out="Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)",
            idle_s=lambda: idle, switch=lambda p: self.effect(answer, p), receipts=own)

    def test_neg_retired_r10_adapter_switches_nothing(self):
        self.gate("R10", tk.gate_output(len(GROUPS) - 1))
        got = self.power(desk=self.desk())
        self.assertIs(got.happened, False)
        self.assertEqual(self.ran, [])
        self.assertIs(self.power().happened, True)  # only the group's place in the order stood against it
        self.assertEqual(len(self.ran), 1)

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
        for answer in (None, 0, 1, "yes", ()):  # each contract says what an odd answer means
            with self.subTest(answer=answer):
                self.assertIsNone(self.ci(answer).happened)  # a lane may be queued
                self.assertIs(self.seq(answer).happened, False)  # nothing started

    def test_neg_a_dispatch_that_started_nothing_releases_the_key(self):
        seen = {}
        got = self.turn(n6=lambda: self.seq(None, seen=seen), group="R31")
        self.assertEqual((got.who, got.answer.result.outcome, seen, self.files()), ("n6", "failed", {}, []))
        self.assertEqual(self.turn(n6=lambda: self.seq(seen=seen), group="R31").answer.happened, True)
        self.assertEqual(self.turn(group="R31").who, "nobody")
        self.turn("k2", n6=lambda: self.seq(OSError("x")), group="R31")
        self.assertEqual(self.turn("k2", group="R31").who, "nobody")  # a raise is not known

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


class ReadTests(Base):
    """R26: the reader act module behind its adapter and its builder."""

    def setUp(self):
        super().setUp()
        (self.receipts / "reader").mkdir()
        self.path = self.root.resolve() / "L1.md"
        self.path.write_bytes(b"STATUS: BLOCKED\n")
        self.words: list[tuple[str, str]] = []

    def read(self, answer=True, desk=None, **changes):
        def forward(verdict):
            self.words.append((verdict.kind, verdict.reader))
            if isinstance(answer, Exception):
                raise answer
            return answer
        facts = {"lane": "L1", "path": str(self.path), "status": "BLOCKED", "kind": "stalled", "forward": forward}
        if "sha256" not in changes:
            facts["sha256"] = hashlib.sha256(self.path.read_bytes()).hexdigest()
        return n6_cede.WIRED["R26"](desk or self.desk(), **{**facts, **changes})

    def assert_not_sent(self, detail, **kw):
        got = self.read(**kw)
        self.assertEqual((got.happened, got.detail, self.words), (False, detail, []))

    def test_done_once_with_the_word_of_n6(self):
        self.assertIs(self.read().happened, True)
        self.assertEqual(self.words, [("blocked", "stalled")])
        got = self.read()
        self.assertEqual((got.happened, len(self.words)), (None, 1), got)  # an earlier call sent it

    def test_neg_a_record_revoked_before_the_effect(self):
        got = self.read(desk=self.desk(phase3=lambda: OFF))
        self.assertEqual((got.happened, self.words), (False, []), got)

    def test_neg_the_end_of_forward(self):
        self.assertIs(self.read(False).happened, False)
        self.assertIsNone(self.read(OSError("after the act")).happened)

    def test_neg_report_that_cannot_be_read(self):
        self.assert_not_sent("refused: report file is not the lane's", path=str(self.path) + ".x")
        read = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.path.unlink()
        self.assert_not_sent("refused: report not readable: FileNotFoundError", sha256=read)

    def test_neg_report_over_the_cap(self):
        cap = n6_act_reader.MAX_BYTES
        self.path.write_bytes(b"x" * (cap + 1))
        self.assert_not_sent("refused: report too big")
        self.path.write_bytes(b"x" * cap)
        self.assertIs(self.read().happened, True)

    def test_neg_a_report_rewritten_after_it_was_read(self):  # CDX-FIX2 F6
        read = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.path.write_bytes(b"STATUS: PASS\n")
        self.assert_not_sent("refused: report changed", sha256=read)
        self.assertEqual(list((self.receipts / "reader").iterdir()), [])

    def test_neg_odd_words(self):
        for changes in ({"kind": "great"}, {"kind": None}, {"status": 1}, {"status": None}, {"lane": "L2"},
                        {"lane": "../L1"}, {"sha256": None}, {"sha256": "A" * 64}, {"sha256": b"a" * 64}):
            with self.subTest(changes=changes):
                got = self.read(**changes)
                self.assertEqual((got.happened, self.words), (False, []), got)


class DeskTests(unittest.TestCase):
    """The conveyor's desk, its keys and its claims."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def at(self):
        return n6_cede.desk_at(self.root, lambda: 1_000.0, lambda *_a, **_k: None)

    def test_neg_without_a_records_folder_nothing_is_made(self):
        desk = self.at()
        self.assertEqual((list(self.root.iterdir()), desk.quiet), ([], True))
        self.assertEqual(ceded(CI, desk).reason, n6_cede.NO_RECORD)

    def test_the_places_of_the_desk(self):
        n6 = self.root / "build" / "n6"
        (n6 / "takeover").mkdir(parents=True)
        desk = self.at()
        self.assertEqual((desk.records, desk.gates, desk.receipts), (n6 / "takeover", n6 / "gates", n6 / "cede"))
        self.assertEqual(sorted(p.name for p in desk.receipts.iterdir()), ["ci", "power", "push", "reader", "seq"])
        self.assertEqual(desk.now(), datetime.fromtimestamp(1_000, UTC))
        self.assertIs(desk.phase3().on, False)

    def test_the_signed_files_of_phase3(self):
        with mock.patch.object(n6_cede, "phase3_open") as ask:
            self.at().phase3()
        packet, inputs, verdicts, signature = ask.call_args.args
        self.assertEqual({p.parent for p in (packet, inputs, *verdicts, signature)},
                         {self.root / "build" / "n6" / "phase3"})
        self.assertEqual([p.name for p in (packet, inputs, *verdicts, signature)],
                         ["packet.md", "inputs.json", "verdict1.txt", "verdict2.txt", "signature.json"])

    def test_neg_receipts_that_cannot_be_made_do_not_raise(self):
        n6 = self.root / "build" / "n6"
        (n6 / "takeover").mkdir(parents=True)
        (n6 / "cede").write_text("a file", encoding="utf-8")
        self.assertEqual(self.at().receipts, n6 / "cede")

    def test_event_key_is_always_usable(self):
        self.assertEqual(n6_cede.event_key("L1", None, 2.5), "L1 None 2.5")
        for part in ("x" * (n6_cede.KEY_CAP + 1), "a\nb", "a\x00b", "\ud800"):
            with self.subTest(part=part[:9]):
                self.assertRegex(n6_cede.event_key("L1", part), r"\A[0-9a-f]{64}\Z")
        self.assertNotEqual(n6_cede.event_key("a\nb"), n6_cede.event_key("a\nc"))

    def test_a_claim_is_a_file_and_survives_a_restart(self):
        self.assertIs(n6_cede.Claims(self.root).claim(SHA), True)
        self.assertIs(n6_cede.Claims(self.root).claim(SHA), False)
        n6_cede.Claims(self.root).release(SHA)
        self.assertIs(n6_cede.Claims(self.root).claim(SHA), True)

    def test_neg_a_claim_that_cannot_be_written_leaves_no_file(self):  # CDX-FIX2 F8
        for error in (OSError("disk full"), KeyboardInterrupt()):
            with self.subTest(error=type(error)), Base.full_disk(self, error), self.assertRaises(type(error)):
                n6_cede.Claims(self.root).claim(SHA)
            self.assertEqual(list(self.root.iterdir()), [])
        self.assertIs(n6_cede.Claims(self.root).claim(SHA), True)

    def test_neg_a_failed_claim_never_removes_the_file_of_another(self):
        self.assertIs(n6_cede.Claims(self.root).claim(SHA), True)
        with Base.full_disk(self):
            self.assertIs(n6_cede.Claims(self.root).claim(SHA), False)
        self.assertEqual([p.read_text(encoding="utf-8") for p in self.root.iterdir()], [SHA])

    def test_neg_claim_with_an_odd_item_or_folder(self):
        class Text(str):
            pass
        for item in (None, 1, True, b"x", "", "a\nb", "x" * (n6_cede.KEY_CAP + 1), Text("x")):
            with self.subTest(item=str(item)[:9]), self.assertRaisesRegex(ValueError, "claim item"):
                n6_cede.Claims(self.root).claim(item)
        for folder in (self.root / "none", Path("//srv/share/x")):
            with self.subTest(folder=folder), mock.patch.object(n6_cede, "open", create=True) as opened, \
                    self.assertRaises(OSError):
                n6_cede.Claims(folder).claim("x")
            opened.assert_not_called()


class PushClaimsTests(unittest.TestCase):
    """The claims of the push on disk: a file that is not exactly right never frees a push."""

    SHA, OTHER, REMOTE = "a" * 40, "b" * 40, "C:/temp/remote.git"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve() / "push"
        self.folder.mkdir()
        self.claims = n6_cede._PushClaims(self.folder)

    def file(self, suffix=".claim"):
        return self.folder / (self.SHA + suffix)

    def test_a_claim_is_taken_once_and_names_its_owner_and_remote(self):
        self.assertIs(self.claims.claim(self.SHA, self.REMOTE), True)
        raw = self.file().read_bytes()
        self.assertEqual(raw, f"{self.SHA} {n6_cede._OWNER} {self.REMOTE}".encode())
        self.assertIs(self.claims.claim(self.SHA, "x"), False)
        self.assertIs(n6_cede._PushClaims(self.folder).claim(self.SHA, "x"), False)
        self.assertEqual(self.file().read_bytes(), raw)
        self.assertEqual(self.claims.remote_of(self.SHA), self.REMOTE)
        self.claims.release(self.SHA)
        self.assertIs(self.claims.claim(self.SHA, self.REMOTE), True)

    def test_neg_two_callers_at_once_take_one_claim(self):
        start, won = threading.Barrier(8), []

        def take():
            start.wait()
            won.append(n6_cede._PushClaims(self.folder).claim(self.SHA, self.REMOTE))

        threads = [threading.Thread(target=take) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(won), [False] * 7 + [True])

    def test_neg_only_an_exact_sha_names_a_file(self):
        class Text(str):
            pass

        for sha in ("", "a" * 39, "A" * 40, "a" * 40 + "\n", "../" + "a" * 37, None, 7, b"a" * 40, Text("a" * 40)):
            for call in (lambda s: self.claims.claim(s, "x"), self.claims.release, self.claims.remote_of,
                         self.claims.settle, self.claims.settled, lambda s: self.claims.adopt(s, "x")):
                with self.subTest(sha=repr(sha)[:50]), self.assertRaisesRegex(ValueError, "push claim is not a sha"):
                    call(sha)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_neg_a_folder_that_is_not_usable_holds_everything(self):
        with mock.patch.object(n6_cede, "_bad_folder", return_value="folder is a link"):
            for call in (lambda: self.claims.claim(self.SHA, "x"), lambda: self.claims.settled(self.SHA),
                         lambda: self.claims.remote_of(self.SHA)):
                with self.assertRaisesRegex(OSError, "folder is a link"):
                    call()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_neg_a_remote_that_does_not_fit_is_kept_as_unknown(self):
        for remote in (None, 7, "", "a\nb", "\u0131", "x" * (n6_cede.KEY_CAP + 1)):
            with self.subTest(remote=repr(remote)[:40]):
                self.assertIs(self.claims.claim(self.SHA, remote), True)
                self.assertTrue(self.file().read_bytes().endswith(b" -"))
                self.assertIsNone(self.claims.remote_of(self.SHA))
                self.assertIs(self.claims.adopt(self.SHA, remote), False)
                self.claims.release(self.SHA)

    def test_neg_a_damaged_claim_names_no_remote_and_stays_held(self):
        owner, big = n6_cede._OWNER, "x" * (n6_cede.CLAIM_MAX + 5)
        for text in ("", self.SHA, f"{self.OTHER} {owner} r", f"{self.SHA} {owner} r\n", f"{self.SHA} {owner} ",
                     f"{self.SHA} {owner[:-1]} r", f"{self.SHA} {owner} \u0131", f"{self.SHA} {owner} {big}"):
            with self.subTest(text=text[-30:]):
                self.file().write_bytes(text.encode())
                self.assertIsNone(self.claims.remote_of(self.SHA))
                self.assertIs(self.claims.adopt(self.SHA, "r"), False)
                self.assertIs(self.claims.claim(self.SHA, "r"), False)

    def test_neg_only_this_process_and_the_same_remote_adopt(self):
        self.assertIs(self.claims.adopt(self.SHA, "r"), False)  # no claim at all
        self.claims.claim(self.SHA, "r")
        self.assertIs(self.claims.adopt(self.SHA, "r"), True)
        for remote in ("s", None, ""):
            self.assertIs(self.claims.adopt(self.SHA, remote), False)
        with mock.patch.object(n6_cede, "_OWNER", "0" * 32):  # another process, or this one after a restart
            self.assertIs(self.claims.adopt(self.SHA, "r"), False)

    def test_neg_settled_is_said_only_by_the_exact_file(self):
        self.assertIs(self.claims.settled(self.SHA), False)
        self.claims.settle(self.SHA)
        self.claims.settle(self.SHA)  # a second time is no error
        self.assertIs(self.claims.settled(self.SHA), True)
        self.assertIs(self.claims.settled(self.OTHER), False)
        for raw in (b"", self.OTHER.encode(), self.SHA.encode() + b"\n"):
            self.file(".settled").write_bytes(raw)
            for call in (self.claims.settle, self.claims.settled):
                with self.subTest(raw=raw[-4:]), self.assertRaisesRegex(ValueError, "settled file not usable"):
                    call(self.SHA)
            self.assertEqual(self.file(".settled").read_bytes(), raw)

    def test_neg_a_claim_that_cannot_be_written_is_no_claim(self):
        with mock.patch.object(n6_cede, "_identity", side_effect=OSError("disk")), self.assertRaises(OSError):
            self.claims.claim(self.SHA, "r")


class BuilderTests(Base):
    """What each builder makes of the conveyor's facts; the act modules are real."""

    def setUp(self):
        super().setUp()
        for name in ("ci", "seq", "power"):
            (self.receipts / name).mkdir()
        self.top = self.root.resolve()
        self.refusals: list[tuple[str, str]] = []

    def test_the_question_of_the_act_modules_gets_an_exact_bool(self):  # CROSSREV1 F10
        self.assertIs(n6_cede._yes(self.desk())(CI), True)
        self.assertIs(n6_cede._yes(self.desk(phase3=lambda: OFF))(CI), False)

    def test_facts_are_asked_only_when_n6_acts(self):
        facts = mock.Mock(side_effect=OSError("git"))
        self.assertEqual(n6_cede.decide(CI, self.desk(phase3=lambda: OFF), "a", self.conveyor, facts).who, "conveyor")
        facts.assert_not_called()
        turn = n6_cede.decide(CI, self.desk(), "b", self.conveyor, facts)
        self.assertEqual((turn.who, turn.answer), ("n6", None))
        self.assertEqual((facts.call_count, self.ran), (1, ["conveyor"]))

    def ci(self, ids=("tests.test_alpha.AlphaTests.test_one",), answer=True, sha=SHA):
        return n6_cede.WIRED[CI](self.desk(), lane="INT94", sha=sha, test_ids=list(ids),
                                 queue_fix=lambda: self.ran.append("fix") or answer)

    def test_ci_queues_once_per_sha(self):
        self.assertIs(self.ci().happened, True)
        self.assertIsNone(self.ci().happened)  # another desk, the same receipts folder
        self.assertEqual(self.ran, ["fix"])
        self.assertIs(self.ci(answer=False, sha=MAIN).happened, False)

    def test_neg_ci_a_queue_that_cannot_be_called_claims_nothing(self):  # CDX-PK2ACT1 F1
        test_id = "tests.test_alpha.AlphaTests.test_one"
        decision = n6_cifix.decide_ci(CiVerdict(SHA, "red", "r", (), (test_id,)), "INT94", "INT94",
                                      lambda: [{"event": "int_candidate", "int": "INT94", "sha": SHA}], ())
        self.assertEqual(decision.outcome, "propose")
        claims = self.receipts / "ci"

        def adapter(queue):
            return ADAPTERS[CI](self.desk(), decision=decision, queue_fix=queue, seen=n6_cede.Claims(claims))

        def builder(queue):
            return n6_cede.WIRED[CI](self.desk(), lane="INT94", sha=SHA, test_ids=[test_id], queue_fix=queue)
        for call in (adapter, builder):
            for odd in (None, True, "fix", {}):
                with self.subTest(call=call.__name__, odd=odd):
                    got = call(odd)
                    self.assertEqual((got.happened, got.detail), (False, "refused: queue_fix_not_callable"))
                    self.assertEqual(list(claims.iterdir()), [])
            with self.subTest(call=call.__name__, odd="the next good call"):
                self.assertIs(call(lambda *_: True).happened, True)
                for left in claims.iterdir():
                    left.unlink()

    def test_neg_ci_without_test_names_queues_nothing(self):
        answer = self.ci(ids=())
        self.assertEqual((answer.happened, answer.detail), (False, "nothing: not_proposed: no_failing_ids"))
        self.assertEqual(self.ran, [])

    def clean(self, facts=None, lane="L1", **changes):
        tree = self.top / ".claude" / "worktrees" / "L1"
        tree.mkdir(parents=True, exist_ok=True)
        full = {"worktree": ".claude/worktrees/l1", "branch": "worktree-L1", "head": SHA, "status": "PASS",
                "finished_ts": "2026-12-20T09:00:00+00:00", "main_shas": [SHA],
                "evidence": {"report": True, "receipt": "c" * 64, "merged": True, "picks": {}}, **changes}

        def remove(worktree, _branch):
            self.ran.append(Path(worktree).name)
            os.rmdir(worktree)
            return True
        return n6_cede.WIRED["R21"](
            self.desk(), lane=lane, facts=full if facts is None else facts, timeout_s=3600, root=self.top, remove=remove,
            probe=lambda _w, branch: {"clean": True, "running": False, "branch": branch, "head": SHA})

    def test_clean_finds_the_worktree_of_a_lower_case_path(self):
        self.assertIs(self.clean().happened, True)
        self.assertEqual(self.ran, ["L1"])

    def test_neg_clean_never_takes_the_folder_of_another_lane(self):
        (self.top / ".claude" / "worktrees" / "L2").mkdir(parents=True)  # its own folder is there too
        got = self.clean(lane="L2")
        self.assertIs(got.happened, False, got)
        self.assertEqual(self.ran, [])

    def test_neg_clean_without_facts(self):
        got = n6_cede.WIRED["R21"](self.desk(), lane="L1", facts=None, timeout_s=1, root=self.top, probe=self.fail,
                                   remove=self.fail)
        self.assertEqual((got.happened, got.detail), (False, "no cleanup facts"))

    def test_neg_clean_keeps_what_the_plan_keeps(self):
        for changes in ({"status": "RUNNING"}, {"finished_ts": NOW.isoformat()}, {"main_shas": []}):
            with self.subTest(changes=changes):
                got = self.clean(**changes)
                self.assertEqual((got.happened, got.detail[:6], self.ran), (False, "kept: ", []), got)

    def picked(self, picks, commits, main_shas=("d" * 40,)):
        return self.clean(commits=commits, main_shas=list(main_shas), evidence={
            "report": True, "receipt": "c" * 64, "merged": True, "picks": picks})

    def test_clean_takes_a_lane_whose_commits_are_picked(self):
        self.assertIs(self.picked({"b" * 40: "e" * 40, SHA: "d" * 40}, ["b" * 40, SHA], ("d" * 40, "e" * 40)).happened,
                      True)
        self.assertEqual(self.ran, ["L1"])

    def test_neg_clean_keeps_an_unpicked_commit_the_plan_let_through(self):
        """The act step is told only what the picks prove, so it still refuses when the plan is wrong."""
        yes = {"L1": n6_cede.n6_cleanup.Plan("remove", "x")}
        with mock.patch.object(n6_cede.n6_cleanup, "plan", return_value=yes):
            got = self.picked({SHA: "d" * 40}, ["b" * 40, SHA])
        self.assertEqual((got.happened, self.ran), (False, []), got)
        self.assertIn("not on main", got.detail)

    def test_neg_clean_keeps_a_lane_with_a_commit_that_is_not_picked(self):
        on = "d" * 40
        for picks, commits in (({SHA: on}, ["b" * 40, SHA]), ({SHA: on, "b" * 40: "e" * 40}, ["b" * 40, SHA]),
                               ({"b" * 40: on}, ["b" * 40]), ({SHA: on}, []), ({SHA: on}, None), ({}, [SHA])):
            with self.subTest(picks=len(picks), commits=commits and len(commits)):
                got = self.picked(picks, commits)
                self.assertEqual((got.happened, got.detail[:6], self.ran), (False, "kept: ", []), got)

    def seq(self, start=None, rows=("INT-1",)):
        full = [{"id": name, "picks": ["1" * 40], "files": ["a.py"], "key": "auto", "protected": False,
                 "patch_ids": ["2" * 40], "age_s": 30, "base": MAIN} for name in rows]
        return n6_cede.WIRED["R31"](self.desk(), rows=full, main_sha=MAIN, max_batch=1, start=start or self.ran.append,
                                    refused=lambda *why: self.refusals.append(why))

    def test_seq_starts_once_until_it_is_reopened(self):  # CROSSREV1 F13
        self.assertIs(self.seq().happened, True)
        self.assertIsNot(self.seq().happened, True)  # nothing is kept in the process: the claim is a file
        self.assertEqual((self.ran, self.refusals), (["INT-1"], [("INT-1", n6_cede.ALREADY)]))
        n6_cede.reopen(self.desk(), "INT-1", MAIN)
        self.assertIs(self.seq().happened, True)
        self.assertEqual(self.ran, ["INT-1", "INT-1"])

    def test_neg_seq_a_claim_that_cannot_be_written_is_told_and_gone(self):  # CDX-FIX2 F8
        with self.full_disk():
            self.assertIsNot(self.seq().happened, True)
        self.assertEqual((self.ran, self.refusals), ([], [("INT-1", "claim_OSError")]))
        self.assertEqual(list((self.receipts / "seq").iterdir()), [])
        self.assertIs(self.seq().happened, True)

    def test_open_claims_names_what_is_held(self):
        self.seq()
        seq = self.receipts / "seq"
        self.assertEqual(n6_cede.open_claims(self.desk()), ([("INT-1", MAIN)], []))
        good = f"INT-2 {MAIN}".encode()
        name = hashlib.sha256(good).hexdigest()
        for raw in (b"", good[:-1], good + b"\n", good + b" ", b"\xff" + good, good + b"0" * n6_cede.CLAIM_MAX,
                    f"INT-3 {MAIN}".encode()):
            with self.subTest(raw=raw[:9]):
                (seq / f"{name}.claim").write_bytes(raw)
                self.assertEqual(n6_cede.open_claims(self.desk()), ([("INT-1", MAIN)], [f"{name}.claim"]))
        (seq / f"{name}.claim").write_bytes(good)
        self.assertEqual(sorted(n6_cede.open_claims(self.desk())[0]), [("INT-1", MAIN), ("INT-2", MAIN)])
        self.assertEqual(len(list(seq.iterdir())), 2)  # it removes nothing

    def test_neg_open_claims_without_a_folder(self):
        (self.receipts / "seq").rmdir()
        with self.assertRaises(OSError):
            n6_cede.open_claims(self.desk())

    def test_neg_open_claims_in_a_linked_folder(self):
        """The claims of another place are not ours to free."""
        link = SimpleNamespace(st_mode=stat.S_IFLNK)
        with mock.patch("jarvis.n6_act_power._lstat", return_value=link), self.assertRaisesRegex(OSError, "linked"):
            n6_cede.open_claims(self.desk())

    def test_neg_seq_reopen_of_nothing_is_quiet(self):
        n6_cede.reopen(self.desk(), "INT-9", MAIN)
        self.assertEqual(list((self.receipts / "seq").iterdir()), [])

    def test_neg_power_without_an_approval_switches_nothing(self):
        got = n6_cede.WIRED["R10"](
            self.desk(), presence="away", was="present", pace={"power_switch": True}, ref="away 1.0",
            approval=(None, None), query=lambda: (0, "x (Balanced)"), idle_s=lambda: 9_999, switch=self.fail)
        self.assertIs(got.happened, False, got)

    def test_neg_power_with_the_flag_off_asks_nothing(self):  # CDX-FIX2 F7
        for pace in ({"power_switch": False}, {}, {"power_switch": 1}, {"power_switch": "yes"}):
            with self.subTest(pace=pace):
                got = n6_cede.WIRED["R10"](
                    self.desk(), presence="away", was="present", pace=pace, ref="away 1.0", approval=(None, None),
                    query=self.fail, idle_s=self.fail, switch=self.fail)
                self.assertEqual((got.happened, got.detail), (False, "power_switch is off"))


class PassBackTests(Base):
    """A red run without usable test ids goes back to the conveyor, once, and only when N6 certainly did nothing."""

    NOTHING = "nothing: not_proposed: "

    def setUp(self):
        super().setUp()
        self.claims = self.receipts / "ci"
        self.claims.mkdir()

    def red(self, key="k1", desk=None, conveyor=None, before=lambda: None, **changes):
        """One pass over a red lane; ``before`` runs inside N6's own act."""
        def facts():
            before()
            return {"lane": "INT94", "sha": SHA, "test_ids": [], "log_read": True,
                    "queue_fix": lambda: self.ran.append("fix") or True, **changes}
        return n6_cede.decide(CI, desk or self.desk(), key, conveyor or self.conveyor, facts)

    def answer(self, acted, key="k1", **changes):
        """The same for an N6 that answers ``acted``."""
        with mock.patch.dict(n6_cede.WIRED, {CI: lambda _desk, **_facts: acted}):
            return self.red(key, **changes)

    def told(self):
        return [(e["who"], e["reason"]) for e in self.events]

    def kept(self):
        return len(list(self.receipts.glob("*.json"))), len(list(self.claims.iterdir()))

    def after_n6(self, step):
        """A desk whose event function runs ``step`` once: after N6's receipt went, before the conveyor's claim."""
        steps = [step]

        def event(kind, **fields):
            self.events.append({"kind": kind, **fields})
            if steps:
                steps.pop()()
        return self.desk(event=event)

    def assert_left_to_n6(self, turn, ran=()):
        self.assertEqual((turn.who, self.ran), ("n6", list(ran)))
        self.assertNotIn("passed_back", str(self.told()))

    def test_both_reasons_without_ids_pass_back_and_the_log_says_why(self):
        self.assertEqual(n6_cede.NO_IDS, {"no_failing_ids", "bad_failing_ids"})
        for n, (ids, why) in enumerate((([], "no_failing_ids"), (["not an id"], "bad_failing_ids"))):
            with self.subTest(why=why):
                self.events.clear()
                self.ran.clear()
                turn = self.red(f"k{n}", test_ids=ids, sha=str(n + 1) * 40)
                self.assertEqual((turn.who, turn.answer, self.ran), ("conveyor", "conveyor did it", ["conveyor"]))
                self.assertEqual(self.told(), [("n6", f"signed; {self.NOTHING}{why}"),
                                               ("conveyor", f"passed_back_by_n6: {why}")])
        self.assertEqual(self.kept(), (2, 2))  # the receipt and the claim on the sha stay

    def test_neg_a_real_refusal_is_not_passed_back(self):
        many = [f"tests.test_alpha.AlphaTests.test_{n}" for n in range(500)]
        for n, (changes, why) in enumerate((({"test_ids": many}, "too_many_ids"), ({"sha": "x"}, "bad_sha"),
                                            ({"lane": "L1"}, "bad_int"),
                                            ({"queue_fix": None}, "queue_fix_not_callable"))):
            with self.subTest(why=why):
                turn = self.red(f"k{n}", **changes)
                self.assertIn(why, turn.reason)
                self.assert_left_to_n6(turn)
        self.assertEqual(self.kept(), (0, 0))

    def test_neg_an_unknown_reason_is_not_passed_back(self):
        class Text(str):
            pass
        odd = ("no_failing_ids_2", "NO_FAILING_IDS", "", "not_proposed", "internal_error", None, 0, True,
               ["no_failing_ids"], Text("no_failing_ids"))
        for n, reason in enumerate(odd):
            with self.subTest(reason=repr(reason)):
                self.assert_left_to_n6(self.answer(Acted(False, "x", back=n6_cede.Back(reason, SHA)), f"k{n}"))
        for n, back in enumerate((None, ("no_failing_ids", SHA), "no_failing_ids")):
            with self.subTest(back=repr(back)):
                self.assert_left_to_n6(self.answer(Acted(False, "no_failing_ids", back=back), f"b{n}"))
        self.assertEqual(self.kept(), (0, 0))

    def test_neg_an_answer_of_another_form_is_not_passed_back(self):
        back = n6_cede.Back("no_failing_ids", SHA)
        for n, answer in enumerate((None, False, SimpleNamespace(happened=False, detail="x", back=back))):
            with self.subTest(answer=type(answer).__name__):
                self.assert_left_to_n6(self.answer(answer, f"k{n}"))
        # and on its own check, for a turn that says its receipt is gone
        turn = n6_cede.Turn("n6", "x", SimpleNamespace(happened=False, detail="x", back=back), released=True)
        kept = self.kept()
        self.assertIs(n6_cede._pass_back(turn, CI, self.desk(), "k9", self.conveyor), turn)
        self.assertEqual((self.ran, self.kept()), ([], kept))

    def test_neg_a_log_that_was_not_read_is_not_passed_back(self):
        for n, read in enumerate((False, None, 1, "yes")):
            with self.subTest(read=read):
                self.assert_left_to_n6(self.red(f"k{n}", log_read=read))
        facts = {"lane": "INT94", "sha": SHA, "test_ids": [], "queue_fix": lambda: True}
        self.assertIsNone(n6_cede.WIRED[CI](self.desk(), **facts).back)  # a caller that does not say

    def test_neg_a_reason_without_ids_after_a_claim_is_not_passed_back(self):
        """Only the act's own "not proposed" says that no claim was tried."""
        real = ADAPTERS[CI]
        for n, result in enumerate((n6_cede.n6_act_ci.Act("nothing", "already_claimed"),
                                    n6_cede.n6_act_ci.Act("refused", "not_proposed"), None)):
            def adapter(*a, _result=result, **k):
                return real(*a, **k)._replace(result=_result)
            with self.subTest(result=str(result)), mock.patch.object(n6_cede, "_ci", adapter):
                self.assert_left_to_n6(self.red(f"k{n}"))

    def test_neg_a_queued_n6_fix_starts_no_second_fix(self):
        ids = ["tests.test_alpha.AlphaTests.test_one"]
        self.assert_left_to_n6(self.red(test_ids=ids), ["fix"])
        self.assertEqual(self.red(test_ids=ids).who, "nobody")
        self.assertEqual(self.red("k2", test_ids=[]).who, "nobody")  # the log reads otherwise later, same sha
        self.assertEqual((self.ran, self.told()[-1]),
                         (["fix"], ("nobody", "passed_back_by_n6: no_failing_ids; ci_already_claimed")))
        back = n6_cede.Back("no_failing_ids", SHA)
        for n, happened in enumerate((True, None, 0, "no")):  # done, or not known
            with self.subTest(happened=happened):
                self.assertEqual(self.answer(Acted(happened, "x", back=back), f"h{n}").who, "n6")
        self.assertEqual(self.ran, ["fix"])

    def test_neg_the_same_key_twice_starts_one_fix(self):
        self.assertEqual(self.red().who, "conveyor")
        for _ in range(2):
            self.assertEqual(self.red().who, "nobody")
            n6_cede._CONVEYOR_ACTED.clear()  # and in the next process
        self.assertEqual(self.ran, ["conveyor"])

    def test_neg_a_new_key_of_the_same_sha_starts_no_second_fix(self):
        self.assertEqual(self.red("k1").who, "conveyor")
        turn = self.red("k2")
        self.assertEqual((turn.who, turn.reason), ("nobody", "passed_back_by_n6: no_failing_ids; ci_already_claimed"))
        self.assertEqual((self.ran, self.kept()), (["conveyor"], (1, 1)))

    def test_neg_a_restart_between_answer_and_act_starts_at_most_one_fix(self):
        def die():
            raise SystemExit
        with self.assertRaises(SystemExit):
            self.red(desk=self.after_n6(die))
        self.assertEqual((self.ran, self.kept()), ([], (0, 0)))
        n6_cede._CONVEYOR_ACTED.clear()
        self.assertEqual(self.red().who, "conveyor")
        n6_cede._CONVEYOR_ACTED.clear()
        self.assertEqual(self.red().who, "nobody")
        self.assertEqual(self.ran, ["conveyor"])

    def test_neg_an_act_that_raises_or_dies_is_never_repeated(self):
        for n, error in enumerate((SystemExit, OSError)):
            def act(_error=error):
                self.ran.append("began")
                raise _error
            with self.subTest(error=error.__name__):
                self.ran.clear()
                with self.assertRaises(error):
                    self.red(f"k{n}", sha=str(n + 1) * 40, conveyor=act)
                self.assertEqual(self.told()[-1],
                                 ("conveyor", f"passed_back_by_n6: no_failing_ids; act raised {error.__name__}"))
                n6_cede._CONVEYOR_ACTED.clear()
                self.assertEqual(self.red(f"k{n}", sha=str(n + 1) * 40).who, "nobody")
                self.assertEqual((self.ran, self.kept()), (["began"], (n + 1, n + 1)))

    def test_neg_a_second_caller_between_answer_and_act_leaves_one_actor(self):
        inner = []
        turn = self.red(desk=self.after_n6(lambda: inner.append(self.red())))
        self.assertEqual((inner[0].who, turn.who), ("conveyor", "nobody"))
        self.assertIn("already_claimed", turn.reason)
        self.assertEqual((self.ran, self.kept()), (["conveyor"], (1, 1)))

    def test_neg_two_callers_at_once_leave_one_actor(self):
        gate, turns = threading.Barrier(2, timeout=60), []

        def event(kind, **fields):
            self.events.append({"kind": kind, **fields})
        threads = [threading.Thread(target=lambda: (gate.wait(), turns.append(self.red(desk=self.desk(event=event)))))
                   for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual((len(turns), self.ran), (2, ["conveyor"]))
        self.assertEqual(sum(t.who == "conveyor" for t in turns), 1)

    def test_neg_a_key_the_conveyor_acted_on_meanwhile_is_left(self):
        """Its receipt may be gone; what this process remembers still counts."""
        turn = self.red(desk=self.after_n6(lambda: n6_cede._CONVEYOR_ACTED.update({(CI, "k1"): object()})))
        self.assertEqual((turn.who, turn.reason), ("nobody", "passed_back_by_n6: no_failing_ids; conveyor_acted_before"))
        self.assertEqual((self.ran, self.kept()), ([], (0, 0)))

    def test_the_conveyors_act_is_remembered_when_its_receipts_are_lost(self):
        self.assertEqual(self.red().who, "conveyor")
        for left in (*self.receipts.glob("*.json"), *self.claims.iterdir()):
            left.unlink()
        self.assertEqual(self.red().who, "nobody")
        self.assertEqual(self.ran, ["conveyor"])

    def test_neg_a_receipt_that_stands_passes_nothing_back(self):
        def gone():
            for left in self.receipts.glob("*.json"):
                left.unlink()

        def other():
            for left in self.receipts.glob("*.json"):
                left.unlink()
                left.write_text("{}", encoding="utf-8")
        for n, (step, stands) in enumerate(((gone, 0), (other, 1))):  # not known, and still there
            with self.subTest(step=step.__name__):
                turn = self.red(f"k{n}", before=step)
                self.assertIs(turn.released, False)
                self.assertIn("no_failing_ids", turn.reason)
                self.assert_left_to_n6(turn)
                self.assertEqual(self.kept(), (stands, 0))
        self.assertEqual(self.red("k1").who, "nobody")  # the file of another still holds the key

    def test_neg_no_receipt_no_act(self):
        """The conveyor's own claim comes first; a disk that refuses it stops the act."""
        opened = []

        def fails():
            opened.append(self.no_open())
            opened[0].start()
        turn = self.red(desk=self.after_n6(fails))
        opened[0].stop()
        self.assertEqual((turn.who, self.ran), ("nobody", []))
        self.assertIn("PermissionError", turn.reason)
        self.assertEqual(self.kept(), (0, 0))

    def test_neg_no_claim_on_the_sha_no_act(self):
        self.claims.rmdir()
        turn = self.red()
        self.assertEqual((turn.who, self.ran), ("nobody", []))
        self.assertRegex(turn.reason, r"^passed_back_by_n6: no_failing_ids; ci_claim_\w+$")
        self.assertEqual(list(self.receipts.glob("*.json")), [])
        self.claims.mkdir()
        self.assertEqual(self.red().who, "conveyor")  # nothing happened, so the key is free again

    def test_a_clock_that_fails_leaves_only_the_time_empty(self):
        times = [NOW]

        def now():
            if not times:
                raise OSError("clock")
            return times.pop()
        self.assertEqual(self.red(desk=self.desk(now=now)).who, "conveyor")
        (path,) = self.receipts.glob("*.json")
        self.assertIsNone(json.loads(path.read_text(encoding="utf-8"))["ts"])

    def test_neg_the_conveyors_own_turn_is_not_repeated(self):
        """The takeover is off, and the conveyor's act happens to answer like N6."""
        def act():
            self.ran.append("conveyor")
            return Acted(False, "x", back=n6_cede.Back("no_failing_ids", SHA))
        self.assertEqual(self.red(desk=self.desk(phase3=lambda: OFF), conveyor=act).who, "conveyor")
        self.assertEqual(self.ran, ["conveyor"])


class ConveyorFirstTests(Base):
    """N6SEQROW1: the conveyor starts a row that lacks a field, under the claim N6's own dispatch takes."""

    MAIN = "a" * 40

    def setUp(self):
        super().setUp()
        (self.receipts / n6_cede.SEQ).mkdir()

    def first(self, main: object = MAIN, desk=None):
        got = n6_cede.conveyor_first(desk or self.desk(), "k", "INT-A", main, ["patch_ids", "age_s"])
        return got.who, got.reason

    def claims(self):
        return n6_cede.open_claims(self.desk())

    def test_it_starts_once_and_the_event_names_the_missing_fields(self):
        self.assertEqual(self.first(), ("conveyor", "n6_missing: patch_ids, age_s"))
        self.assertEqual(self.first(), ("nobody", n6_cede.ALREADY))
        self.assertEqual([(e["group"], e["who"], e["reason"]) for e in self.events],
                         [("R31", "conveyor", "n6_missing: patch_ids, age_s"), ("R31", "nobody", n6_cede.ALREADY)])
        self.assertEqual(self.claims(), ([("INT-A", self.MAIN)], []))

    def test_neg_an_unreadable_main_starts_nothing_and_claims_nothing(self):
        for main in (None, "", "a" * 39, "A" * 40, "a" * 40 + "\n", 7, ["a" * 40]):
            with self.subTest(main=main):
                self.assertEqual(self.first(main), ("nobody", "main_unknown"))
        self.assertEqual(self.claims(), ([], []))

    def test_neg_a_claim_that_cannot_be_made_starts_nothing(self):
        with mock.patch.object(n6_cede.Claims, "claim", side_effect=PermissionError("x")):
            self.assertEqual(self.first(), ("nobody", "claim_PermissionError"))
        self.assertEqual(self.first()[0], "conveyor")

    def test_neg_an_event_that_fails_after_the_claim_keeps_the_claim(self):
        def broken(*_a, **_kw):
            raise OSError("disk full")
        self.assertEqual(self.first(desk=self.desk(event=broken))[0], "conveyor")
        self.assertEqual(self.first(), ("nobody", n6_cede.ALREADY))

    def test_reopen_frees_it_and_another_main_is_another_claim(self):
        self.first()
        self.assertEqual(self.first("b" * 40)[0], "conveyor")
        n6_cede.reopen(self.desk(), "INT-A", self.MAIN)
        self.assertEqual(self.first()[0], "conveyor")

    def test_neg_of_eight_callers_at_once_one_starts(self):
        start, who = threading.Barrier(8), []

        def call():
            start.wait(30)
            who.append(self.first()[0])
        threads = [threading.Thread(target=call) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(sorted(who), ["conveyor"] + ["nobody"] * 7)


class BoundaryTests(unittest.TestCase):
    def test_every_group_is_named_once(self):
        self.assertEqual(sorted([*ADAPTERS, *NOT_WIRED]), sorted([*GROUPS, RETIRED]))

    def test_neg_no_push_process_or_network_import(self):
        tree = ast.parse(Path(n6_cede.__file__).read_text(encoding="utf-8"))
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {f"{n.module}.{a.name}" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        source = Path(n6_cede.__file__).resolve()
        push = {"jarvis.n6_act_push", "jarvis.n6_pushgate"} if source == ROOT / "scripts" / "n6_cede.py" else set[str]()
        self.assertEqual({n for n in names if n.startswith("jarvis")}, push | {
            "jarvis.n6_act_ci", "jarvis.n6_act_clean", "jarvis.n6_act_power", "jarvis.n6_act_reader",
            "jarvis.n6_act_seq", "jarvis.n6_cifix", "jarvis.n6_cleanup", "jarvis.n6_intseq", "jarvis.n6_presence",
            "jarvis.n6_reader2", "jarvis.n6_act_power._bad_folder", "jarvis.n6_ci_watch.CiVerdict",
            "jarvis.n6_takeover.GROUPS", "jarvis.n6_takeover.RETIRED", "jarvis.n6_takeover.is_taken_over"})
        self.assertFalse({n.split(".")[0] for n in names} & {"subprocess", "socket", "urllib", "http", "os", "asyncio"})

    def test_nothing_uses_it_yet(self):
        """Nothing but the conveyor (N6CEDEWIRE1)."""
        self.assertEqual(users(ROOT), ["scripts/conveyor.py"])

    def test_neg_a_user_in_a_subfolder_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("scripts/a.py", "scripts/n6_cede.py", "scripts/sub/n6_cede.py", "jarvis/sub/b.py",
                         "jarvis/sub/deep/c.py", "jarvis/n6_cede.py"):
                path = Path(tmp, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("from scripts import n6_cede\n", encoding="utf-8")
            self.assertEqual(users(Path(tmp)), ["jarvis/n6_cede.py", "jarvis/sub/b.py", "jarvis/sub/deep/c.py",
                                                "scripts/a.py", "scripts/sub/n6_cede.py"])


if __name__ == "__main__":
    unittest.main()
