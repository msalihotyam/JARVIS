"""PROMOTE1B1: the promotion card wiring (fakes and an isolated temp sqlite only; injected clock, no I/O)."""

import asyncio
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import cmd_guard, promote_card as pc
from tests import adversarial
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
        self.db = Path(tmp.name) / "card.db"
        self.conn = ps.connect(self.db)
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

    def test_a_failing_delivery_frees_the_slot_and_the_next_due_outcome_asks_again(self):
        self.cards._show = mock.Mock(side_effect=OSError("x"))
        self.go(times=ps.N - 1)
        self.assertIsNone(self.go())
        self.assertEqual(self.cards._show.call_count, 1)
        undelivered = self.cards._show.call_args.args[0]
        self.assertIsNone(self.cards.pending())
        self.cards._show = lambda cid, text: self.shown.append((cid, text))
        card_id = self.go(GIT, times=ps.N)
        self.assertNotIn(card_id, (None, undelivered))
        self.assertEqual((self.cards.pending(), self.shown), (card_id, [(card_id, pc.card_text(KEY_GIT))]))
        self.assertEqual(self.cards.answer(undelivered, "approve", "pc", 1), "refused")
        self.assertFalse(ps.is_promoted(self.conn, KEY_LIST))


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


class _GatedCards:
    """The real card layer, with create/resolve held at a gate so a second thread can try to cut in."""

    def __init__(self):
        self.entered, self.gate = threading.Event(), threading.Event()
        self.gate.set()

    def __getattr__(self, name):
        return getattr(talk_card, name)

    def _hold(self):
        self.entered.set()
        self.gate.wait(10)

    def create(self, *args, **kwargs):
        self._hold()
        return talk_card.create(*args, **kwargs)

    def resolve(self, *args, **kwargs):
        self._hold()
        return talk_card.resolve(*args, **kwargs)


class RaceTest(_Rig):
    """Event-ordered two-thread races; a missing lock shows as two cards or a lost ask, never as a timeout."""

    def setUp(self):
        super().setUp()
        shared = sqlite3.connect(self.db, check_same_thread=False)
        self.addCleanup(shared.close)
        self.api = _GatedCards()
        self.cards = pc.PromotionCards(shared, card_api=self.api, clock=lambda: self.now, random_bytes=self.rand,
                                       show=lambda cid, text: self.shown.append((cid, text)))

    def race(self, first, second):
        out = {}
        self.api.entered.clear()
        self.api.gate.clear()
        a = threading.Thread(target=lambda: out.__setitem__("a", first()))
        b = threading.Thread(target=lambda: out.__setitem__("b", second()))
        a.start()
        self.assertTrue(self.api.entered.wait(10))
        b.start()
        b.join(0.2)  # room for b to cut in; a slow machine can only hide a bug, never fail a correct run
        self.api.gate.set()
        a.join(10)
        b.join(10)
        self.assertFalse(a.is_alive() or b.is_alive())
        return out["a"], out["b"]

    def test_two_due_outcomes_at_once_raise_one_card(self):
        self.go(LIST, times=ps.N - 1)
        self.go(GIT, times=ps.N - 1)
        a, b = self.race(lambda: self.go(LIST), lambda: self.go(GIT))
        self.assertIsNotNone(a)
        self.assertIsNone(b)
        self.assertEqual((self.cards.pending(), self.shown), (a, [(a, pc.card_text(KEY_LIST))]))
        self.assertEqual(len(self.cards._cards), 1)

    def test_an_outcome_during_a_tap_waits_and_asks_after_the_tap(self):
        first = self.due(LIST)
        self.go(GIT, times=ps.N - 1)
        a, b = self.race(lambda: self.cards.answer(first, "reject", "pc", 1), lambda: self.go(GIT))
        self.assertEqual(a, "rejected")
        self.assertIsNotNone(b)
        self.assertEqual((self.cards.pending(), self.shown[-1]), (b, (b, pc.card_text(KEY_GIT))))
        self.assertEqual(self.cards.answer(b, "approve", "pc", 1), "promoted")
        self.assertEqual((ps.is_promoted(self.conn, KEY_GIT), ps.is_promoted(self.conn, KEY_LIST)), (True, False))

    def test_two_taps_at_once_promote_once(self):
        first = self.due(LIST)
        a, b = self.race(lambda: self.cards.answer(first, "approve", "pc", 1),
                         lambda: self.cards.answer(first, "approve", "telegram", 1))
        self.assertEqual(sorted((a, b)), ["promoted", "refused"])
        self.assertEqual(self.events("promoted"), 1)


class RenderTest(_Rig):
    ODD = ("\u115f", "\u3164", "\u200b", "\ufe0f", "\u0301", "\u0430", "\u015f", "\n", "\t", "\x00", "\x7f", "\ud800",
           "\ue000", "\U000e0100", "\u202e", "<", "<U+0041>", "A", "")

    def test_every_key_char_renders_and_two_keys_never_share_a_text(self):
        keys = ["op:list_dir|in:C:\\P" + odd for odd in self.ODD]
        texts = [pc.card_text(k) for k in keys]
        self.assertEqual(len(set(texts)), len(keys))
        for key, text in zip(keys, texts):
            self.assertTrue(all(" " <= ch <= "~" for ch in text), ascii(key))
            made = talk_card.create(text, pc.ACTION_CLASS, [], self.now, 60.0, self.rand, cards={})
            self.assertEqual(made.verdict, talk_card.CREATED, ascii(key))
            tap = talk_card.Tap(made.card.card_id, "approve", "pc", 1, self.now)
            out = talk_card.resolve(made.cards, tap)
            self.assertTrue(talk_card.verify(out.card, pc.card_text(key), pc.ACTION_CLASS, []), ascii(key))
        self.assertEqual(pc.card_text("op:a|in:C:\\B"), "Promote op:a|in:C:\\B to run without asking?")

    def test_a_key_with_an_invisible_letter_is_asked_and_promoted(self):
        for folder in ("C:\\PROJ\u115f", "C:\\Proj\u0430", "C:\\T\u00fcrk\u015f"):
            key = typed_ops.shape_key(GIT, folder, TRUSTED)
            self.assertIsNotNone(key, ascii(folder))
            for _ in range(ps.N - 1):
                self.cards.on_outcome(GIT, folder, TRUSTED, OK)
            card_id = self.cards.on_outcome(GIT, folder, TRUSTED, OK)
            self.assertIsNotNone(card_id, ascii(folder))
            self.assertEqual(self.shown[-1], (card_id, pc.card_text(key)))
            self.assertEqual(self.cards.answer(card_id, "approve", "pc", 1), "promoted")
            self.assertTrue(ps.is_promoted(self.conn, key), ascii(folder))

    def test_a_key_too_long_to_render_fails_closed(self):
        self.go(times=ps.N - 1)
        with mock.patch.object(promote_flow, "key_for", return_value="op:list_dir|in:C:\\" + "\u015f" * 1000):
            self.assertIsNone(self.go())
        self.assertEqual((self.cards.pending(), self.shown, self.events("promoted")), (None, [], 0))
        self.assertIsNotNone(self.go())


class PromoteFix2Tests(_Rig):
    """PROMOTE1B1FIX2 (K247/K248-1): an undelivered card is pruned; an exact False from show is not a delivery."""

    def pending_cards(self):
        return [c for c in self.cards._cards.values() if c.status == self.cards._api.PENDING]

    def test_show_raising_five_times_leaves_no_pending_card(self):
        self.cards._show = mock.Mock(side_effect=OSError("x"))
        self.go(times=ps.N - 1)
        for i in range(5):
            self.assertIsNone(self.go(), i)
            self.assertEqual((self.cards._show.call_count, self.cards._open), (i + 1, None))
            self.assertEqual((self.pending_cards(), self.cards._cards, self.cards.pending()), ([], {}, None))

    def test_show_returning_false_is_not_delivered_and_the_next_due_outcome_asks_again(self):
        self.cards._show = mock.Mock(return_value=False)
        self.go(times=ps.N - 1)
        self.assertIsNone(self.go())
        dropped = self.cards._show.call_args.args[0]
        self.assertEqual((self.pending_cards(), self.cards._open, self.cards.pending()), ([], None, None))
        self.cards._show = lambda cid, text: self.shown.append((cid, text))
        card_id = self.go()
        self.assertNotIn(card_id, (None, dropped))
        self.assertEqual((self.cards.pending(), self.shown), (card_id, [(card_id, pc.card_text(KEY_LIST))]))

    def test_any_return_other_than_false_is_delivered_as_today(self):
        def check(value):
            cards = pc.PromotionCards(self.conn, card_api=talk_card, clock=lambda: self.now, random_bytes=self.rand,
                                      show=lambda cid, text: value)
            asked = [cid for cid in (cards.on_outcome(LIST, WORKDIR, TRUSTED, OK) for _ in range(ps.N)) if cid]
            self.assertEqual(len(asked), 1)  # the shared store keeps the streak, so a later value asks earlier
            card_id = asked[0]
            self.assertEqual(cards.pending(), card_id)
            self.assertEqual([c.card_id for c in cards._cards.values() if c.status == talk_card.PENDING], [card_id])
        values = (None, 0, "", 0.0, [], {}, (), "False", "false", 1, True, object())
        adversarial.each(self, values + tuple(v for v in adversarial.HOSTILE_NUMBERS if v is not False), check)

    def test_a_tap_on_a_dropped_card_is_refused(self):
        self.cards._show = mock.Mock(return_value=False)
        self.go(times=ps.N - 1)
        self.go()
        dropped = self.cards._show.call_args.args[0]
        self.assertEqual(self.cards.answer(dropped, "approve", "pc", 1), "refused")
        self.cards._show = lambda cid, text: self.shown.append((cid, text))
        live = self.go()
        for choice in ("approve", "reject"):
            self.assertEqual(self.cards.answer(dropped, choice, "telegram", 2), "refused")
        self.assertEqual((self.cards.pending(), ps.is_promoted(self.conn, KEY_LIST), self.events("rejected")), (live, False, 0))

    def test_a_successful_ask_after_failures_leaves_exactly_one_pending_card(self):
        self.go(times=ps.N - 1)
        for side in ({"side_effect": OSError("x")}, {"return_value": False}, {"side_effect": RuntimeError("y")}):
            self.cards._show = mock.Mock(**side)
            self.assertIsNone(self.go())
        self.cards._show = lambda cid, text: self.shown.append((cid, text))
        card_id = self.go()
        self.assertEqual(([c.card_id for c in self.pending_cards()], list(self.cards._cards)), ([card_id], [card_id]))
        self.assertIsNone(self.go())
        self.assertEqual(len(self.pending_cards()), 1)

    def test_a_tap_during_a_failing_show_keeps_the_resolved_card(self):
        seen = []  # show only records: _notify swallows an AssertionError raised inside it

        def show(cid, text):
            seen.append(self.cards.answer(cid, "reject", "pc", 1))
            raise OSError("late failure")
        self.cards._show = show
        self.go(times=ps.N - 1)
        self.assertIsNone(self.go())
        self.assertEqual(seen, ["rejected"])
        (card,) = self.cards._cards.values()
        self.assertEqual((card.status, self.cards._open, self.events("rejected")), (talk_card.REJECTED, None, 1))

    def test_expiry_during_a_failing_show_still_drops_the_card(self):
        seen = []

        def show(cid, text):
            self.now += pc.TTL_SECONDS
            seen.append(self.cards.pending())  # frees the slot before the failure is seen
            return False
        self.cards._show = show
        self.go(times=ps.N - 1)
        self.assertIsNone(self.go())
        self.assertEqual(seen, [None])
        self.assertEqual((self.cards._cards, self.cards._open), ({}, None))

    def test_a_base_exception_from_show_propagates_and_leaves_no_pending_card(self):
        def check(exc):
            show = mock.Mock(side_effect=exc)
            self.cards = pc.PromotionCards(self.conn, card_api=talk_card, clock=lambda: self.now,
                                           random_bytes=self.rand, show=show)
            with self.assertRaises(exc):
                self.go(times=ps.N)  # the shared store keeps the streak, so a later value raises earlier
            self.assertEqual(show.call_count, 1)
            self.assertEqual((self.pending_cards(), self.cards._cards, self.cards._open, self.cards.pending()),
                             ([], {}, None, None))
            self.cards._show = lambda cid, text: self.shown.append((cid, text))
            card_id = self.go()  # the freed slot asks again at the next due outcome
            self.assertIsNotNone(card_id)
            self.assertEqual((self.cards.pending(), [c.card_id for c in self.pending_cards()]), (card_id, [card_id]))
        adversarial.each(self, (KeyboardInterrupt, asyncio.CancelledError, SystemExit, GeneratorExit), check)


class WiringTest(unittest.TestCase):
    def test_the_module_never_names_the_card_layer_it_is_handed(self):
        text = (Path(pc.__file__)).read_text(encoding="utf-8")
        self.assertNotIn("talk_card", text)
        self.assertNotIn("card_grant", text)

    def test_the_key_comes_from_the_same_builder_as_the_store_key(self):
        self.assertEqual(promote_flow.key_for(LIST, WORKDIR, TRUSTED), KEY_LIST)
        self.assertNotEqual(KEY_LIST, KEY_GIT)
