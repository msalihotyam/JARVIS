"""PROMOTE1B1: the promotion card wiring (fakes and an isolated temp sqlite only; injected clock, no I/O)."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import cmd_guard, promote_card as pc
from jarvis import promote_flow, promote_store as ps, talk_card, typed_ops

TRUSTED = {"python": "C:\\Py\\python.exe", "git": "C:\\Git\\git.exe"}
WORKDIR = "C:\\w"
LIST, GIT = typed_ops.ListDir(), typed_ops.GitStatus()
KEY_LIST, KEY_GIT = (typed_ops.shape_key(r, WORKDIR, TRUSTED) for r in (LIST, GIT))
OK, FAILED = "approved_ok", "approved_failed"


class _Rig(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = ps.connect(Path(tmp.name) / "card.db")
        self.assertIsInstance(self.conn, sqlite3.Connection)
        self.addCleanup(self.conn.close)
        self.now, self.n, self.shown = 1_800_000_000.0, 0, []
        self.cards = pc.PromotionCards(self.conn, card_api=talk_card, clock=lambda: self.now, random_bytes=self.rand,
                                       show=lambda cid, text: self.shown.append((cid, text)))

    def rand(self, size):
        self.n += 1
        return self.n.to_bytes(size, "big")

    def go(self, request=LIST, outcome=OK, times=1):
        last = None
        for _ in range(times):
            last = self.cards.on_outcome(request, WORKDIR, TRUSTED, outcome)
        return last

    def events(self, event):
        return self.conn.execute("SELECT COUNT(*) FROM cmd_shape_events WHERE event = ?", (event,)).fetchone()[0]

    def total(self):
        return self.conn.execute("SELECT COUNT(*) FROM cmd_shape_events").fetchone()[0]

    def due(self, request=LIST):
        self.assertIsNone(self.go(request, times=ps.N - 1))
        card_id = self.go(request)
        self.assertIsNotNone(card_id)
        return card_id


class AskTest(_Rig):
    def test_five_ok_runs_give_one_card_and_the_sixth_while_pending_gives_none(self):
        card_id = self.due()
        self.assertEqual(self.cards.pending(), card_id)
        self.assertIsNone(self.go())
        self.assertEqual(self.shown, [(card_id, pc.card_text(KEY_LIST))])
        self.assertEqual(self.events(OK), ps.N + 1)

    def test_not_built_requests_record_nothing_and_never_ask(self):
        shell = cmd_guard.shape_key("Get-ChildItem -Recurse .", "powershell", WORKDIR)
        refused = typed_ops.ReadFile("..\\..\\x.txt")
        self.assertIsInstance(typed_ops.build(refused, WORKDIR, TRUSTED), typed_ops.Refused)
        for bad in ("ls", shell, KEY_LIST, None, refused):
            for outcome in (OK, FAILED, "rejected", "bogus"):
                self.assertIsNone(self.go(bad, outcome, times=ps.N + 1), repr(bad))
        self.assertEqual((self.total(), self.shown), (0, []))

    def test_a_failed_run_breaks_the_streak_so_no_ask(self):
        self.go(times=ps.N - 1)
        self.go(outcome=FAILED)
        self.assertIsNone(self.go(times=ps.N - 1))
        self.assertEqual(self.shown, [])

    def test_a_promoted_key_is_not_asked_again(self):
        self.assertEqual(self.cards.answer(self.due(), "approve", "pc", 1), "promoted")
        self.assertIsNone(self.go(times=3))
        self.assertEqual(len(self.shown), 1)

    def test_expiry_gives_a_re_ask_with_one_pending_card(self):
        first = self.due()
        self.now += pc.TTL_SECONDS
        self.assertIsNone(self.cards.pending())
        second = self.go()
        self.assertNotIn(second, (None, first))
        self.assertEqual((self.cards.pending(), len(self.shown)), (second, 2))
        self.assertIsNone(self.go())

    def test_two_keys_due_only_one_card_then_the_second_after_the_first_resolves(self):
        first = self.due(LIST)
        self.assertIsNone(self.go(GIT, times=ps.N + 1))
        self.assertEqual((self.cards.pending(), len(self.shown)), (first, 1))
        self.assertEqual(self.cards.answer(first, "reject", "pc", 1), "rejected")
        second = self.go(GIT)
        self.assertIsNotNone(second)
        self.assertEqual((self.cards.pending(), self.shown[-1][1]), (second, pc.card_text(KEY_GIT)))

    def test_store_failure_leaves_no_card_and_does_not_raise(self):
        self.conn.close()
        self.assertIsNone(self.go(times=ps.N + 1))
        self.assertEqual(self.shown, [])

    def test_a_raising_store_or_random_source_is_swallowed(self):
        with mock.patch.object(ps, "record", side_effect=sqlite3.Error("x")):
            self.assertIsNone(self.go(times=ps.N))
        self.assertEqual(self.shown, [])
        self.go(times=ps.N - 1)
        with mock.patch.object(self.cards, "_random", side_effect=OSError("x")):
            self.assertIsNone(self.go())
        self.assertIsNone(self.cards.pending())

    def test_a_failing_delivery_keeps_the_card(self):
        self.cards._show = mock.Mock(side_effect=OSError("x"))
        self.assertEqual(self.due(), self.cards.pending())


class AnswerTest(_Rig):
    def test_yes_promotes_once(self):
        card_id = self.due()
        self.assertEqual(self.cards.answer(card_id, "approve", "pc", 1), "promoted")
        self.assertEqual((ps.is_promoted(self.conn, KEY_LIST), self.events("promoted")), (True, 1))
        self.assertEqual((self.cards.answer(card_id, "approve", "pc", 2), self.events("promoted")), ("refused", 1))
        self.assertIsNone(self.cards.pending())

    def test_no_rejects_keeps_the_record_and_never_promotes(self):
        card_id = self.due()
        with mock.patch.object(ps, "promote") as spy:
            self.assertEqual(self.cards.answer(card_id, "reject", "telegram", 1), "rejected")
        spy.assert_not_called()
        self.assertEqual((self.events("rejected"), self.events(OK), self.events("promoted")), (1, ps.N, 0))
        self.assertEqual((ps.count_since_revoke(self.conn, KEY_LIST), ps.is_promoted(self.conn, KEY_LIST)), (0, False))

    def test_promote_is_never_called_without_a_verified_yes_tap(self):
        with mock.patch.object(ps, "promote", wraps=ps.promote) as spy:
            self.go(times=ps.N - 1)
            first = self.go()
            for args in (("card-" + "0" * 32, "approve", "pc", 1), (first, "maybe", "pc", 1), (first, "approve", "web", 1),
                         (first, "approve", "pc", -1), (first, "approve", "pc", True), ({}, [], None, object())):
                self.assertEqual(self.cards.answer(*args), "refused", args)
            with mock.patch.object(talk_card, "verify", return_value=False):
                self.assertEqual(self.cards.answer(first, "approve", "pc", 1), "refused")
            spy.assert_not_called()
            self.assertEqual(self.events("promoted"), 0)
        self.assertIsNone(self.cards.pending())

    def test_verify_is_what_gates_the_promote_call(self):
        card_id = self.due()
        with mock.patch.object(ps, "promote", wraps=ps.promote) as spy:
            self.assertEqual(self.cards.answer(card_id, "approve", "pc", 1), "promoted")
        spy.assert_called_once_with(self.conn, KEY_LIST, pc._ts(self.now))

    def test_a_tap_after_expiry_promotes_nothing_and_the_next_outcome_re_asks(self):
        card_id = self.due()
        self.now += pc.TTL_SECONDS
        with mock.patch.object(ps, "promote") as spy:
            self.assertEqual(self.cards.answer(card_id, "approve", "pc", 1), "refused")
        spy.assert_not_called()
        self.assertIsNone(self.cards.pending())
        self.assertIsNotNone(self.go())

    def test_a_streak_broken_before_the_yes_is_not_promoted(self):
        card_id = self.due()
        self.go(outcome=FAILED)
        self.assertEqual(self.cards.answer(card_id, "approve", "pc", 1), "refused")
        self.assertEqual((self.events("promoted"), ps.is_promoted(self.conn, KEY_LIST)), (0, False))

    def test_a_store_fault_on_the_no_is_refused_without_raising(self):
        card_id = self.due()
        self.conn.close()
        self.assertEqual(self.cards.answer(card_id, "reject", "pc", 1), "refused")


class WiringTest(unittest.TestCase):
    def test_the_module_never_names_the_card_layer_it_is_handed(self):
        text = (Path(pc.__file__)).read_text(encoding="utf-8")
        self.assertNotIn("talk_card", text)
        self.assertNotIn("card_grant", text)

    def test_the_key_comes_from_the_same_builder_as_the_store_key(self):
        self.assertEqual(promote_flow.key_for(LIST, WORKDIR, TRUSTED), KEY_LIST)
        self.assertNotEqual(KEY_LIST, KEY_GIT)
