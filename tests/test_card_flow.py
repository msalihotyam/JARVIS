"""CARDFLOW1: create, show, check the tap, act once (the real store and source check, in TEMP)."""

import itertools
import os
import tempfile
import threading
import unicodedata
import unittest
from collections.abc import Mapping
from types import SimpleNamespace
from unittest import mock

from jarvis import card_flow, talk_card, talk_card_source, talk_card_store
from jarvis.face import card_view, port
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each

RUN, HASH = "run-7", "ab" * 32
TEXT = "Three slices, tests first."


class _Str(str):
    """Equal to a real string, but not the exact type."""


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "cards.jsonl")
        self.now = 1000.0
        self.rows = []
        self.calls = []
        self.answer = True
        self.flow = self.make()

    def make(self, **changes):
        store = talk_card_store.open_store(self.path)
        self.assertIsInstance(store, talk_card_store.CardStore)
        ids = itertools.count(1)
        parts = {"store": store, "card_api": talk_card, "check_tap": talk_card_source.check_tap,
                 "write_row": self.write_row, "actions": {"plan": self.act}, "clock": lambda: self.now,
                 "random_bytes": lambda n: next(ids).to_bytes(n, "big"), "ttl": 60.0}
        return card_flow.CardFlow(**{**parts, **changes})

    def write_row(self, row):
        self.rows.append(row)
        return True

    def act(self, ref, ref_hash):
        self.calls.append((ref, ref_hash))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def card(self, flow=None, kind="plan"):
        out = (flow or self.flow).create(kind, TEXT, RUN, HASH)
        self.assertEqual((out.verdict, out.reason), (card_flow.CREATED, ""))
        return out.card_id

    def entry(self, card_id, choice="approve", source="pc", **extra):
        return {"card_id": card_id, "choice": choice, "source": source, "sequence": 1, **extra}

    def data(self):
        with open(self.path, "rb") as fh:
            return fh.read()

    def states(self):
        return [r["state"] for r in self.rows]

    def assert_result(self, out, verdict, reason=""):
        self.assertEqual((out.verdict, out.reason), (verdict, reason))


class RefusedTapTests(_Base):
    def test_tap_is_checked_before_resolve(self):
        order = []
        real = talk_card_store.open_store(self.path)

        def check(card, entry):
            order.append("check")
            return talk_card_source.check_tap(card, entry)

        def resolve(tap):
            order.append("resolve")
            return real.resolve(tap)

        flow = self.make(store=SimpleNamespace(create=real.create, resolve=resolve), check_tap=check)
        card_id = self.card(flow)
        before = self.data()
        for bad in ({"source": "phone"}, {"override": True}, {"card_class": "plan"}, {"view": "telegram"}):
            out = flow.tap(self.entry(card_id, **bad))
            self.assertEqual(out.verdict, card_flow.REFUSED, bad)
        self.assertEqual(order, ["check"] * 4)
        self.assertEqual((self.data(), self.calls, self.states()), (before, [], [talk_card.PENDING]))
        self.assert_result(flow.tap(self.entry(card_id)), card_flow.APPROVED)
        self.assertEqual(order[4:], ["check", "resolve"])

    def test_only_an_exact_true_check_passes(self):
        verdict = SimpleNamespace(allowed=1, reason="odd", note="")
        flow = self.make(check_tap=lambda card, entry: verdict)
        card_id = self.card(flow)
        self.assert_result(flow.tap(self.entry(card_id)), card_flow.REFUSED, "odd")
        self.assertEqual(self.calls, [])

    def test_expired_card_does_nothing(self):
        card_id = self.card()
        self.now = 1060.0
        self.assert_result(self.flow.tap(self.entry(card_id)), card_flow.REFUSED, "card expired")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.states(), [talk_card.PENDING, talk_card.EXPIRED])
        self.now = 1010.0  # a clock set back does not revive it
        self.assert_result(self.flow.tap(self.entry(card_id)), card_flow.REFUSED, "already resolved")
        self.assertEqual((self.calls, len(self.rows)), ([], 2))

    def test_second_tap_does_nothing(self):
        card_id = self.card()
        self.assert_result(self.flow.tap(self.entry(card_id)), card_flow.APPROVED)
        rows = len(self.rows)
        for choice in ("approve", "reject"):
            out = self.flow.tap(self.entry(card_id, choice, sequence=2))
            self.assert_result(out, card_flow.REFUSED, "already resolved")
        self.assertEqual((len(self.calls), len(self.rows)), (1, rows))

    def test_late_tap_keeps_the_final_state(self):
        for choice, final in (("approve", talk_card.APPROVED), ("reject", talk_card.REJECTED)):
            self.now = 1000.0
            self.rows, self.calls = [], []
            flow = self.make(random_bytes=lambda n, c=choice: c.encode()[:1] * n)
            card_id = self.card(flow)
            flow.tap(self.entry(card_id, choice))
            calls = len(self.calls)
            self.now = 1100.0
            self.assert_result(flow.tap(self.entry(card_id, sequence=2)), card_flow.REFUSED, "already resolved")
            self.assertEqual((len(self.calls), self.states()), (calls, [talk_card.PENDING, final]))

    def test_reject_never_calls_the_action(self):
        card_id = self.card()
        self.assert_result(self.flow.tap(self.entry(card_id, "reject")), card_flow.REJECTED)
        self.assert_result(self.flow.tap(self.entry(card_id)), card_flow.REFUSED, "already resolved")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.states(), [talk_card.PENDING, talk_card.REJECTED])

    def test_unknown_kind_is_pc_only(self):
        flow = self.make(actions={"brand_new": self.act})
        card_id = self.card(flow, "brand_new")
        before = self.data()
        out = flow.tap(self.entry(card_id, source="telegram"))
        self.assertEqual((out.verdict, out.note), (card_flow.REFUSED, talk_card_source.PC_ONLY_NOTE))
        self.assertEqual((self.data(), self.calls), (before, []))
        self.assert_result(flow.tap(self.entry(card_id)), card_flow.APPROVED)
        self.assertEqual(self.calls, [(RUN, HASH)])

    def test_store_refusal_leaves_the_card_open(self):
        card_id = self.card()
        for bad, reason in (({"choice": "yes"}, "invalid choice"), ({"sequence": None}, "invalid sequence")):
            self.assert_result(self.flow.tap({**self.entry(card_id), **bad}), card_flow.REFUSED, reason)
        self.assertEqual((self.calls, self.states()), ([], [talk_card.PENDING]))
        self.assert_result(self.flow.tap(self.entry(card_id)), card_flow.APPROVED)

    def test_unknown_card_is_refused(self):
        card_id = self.card()
        for bad in (None, 7, ["x"], "card-" + "0" * 32, _Str(card_id)):
            self.assert_result(self.flow.tap(self.entry(bad)), card_flow.REFUSED, "unknown card")
        restarted = self.make()  # what it approved is not on disk
        self.assert_result(restarted.tap(self.entry(card_id)), card_flow.REFUSED, "unknown card")
        self.assertEqual(self.calls, [])

    def test_tap_must_be_a_record(self):
        for bad in (None, "tap", 7, [("card_id", self.card())]):
            self.assert_result(self.flow.tap(bad), card_flow.REFUSED, "not a record")

    def test_tap_is_read_once(self):
        class Shifting(Mapping):
            def __init__(self, data):
                self.data, self.sources = data, iter(["pc"])

            def __getitem__(self, key):
                return next(self.sources, "telegram") if key == "source" else self.data[key]

            def __iter__(self):
                return iter(self.data)

            def __len__(self):
                return len(self.data)

        card_id = self.card()
        self.assert_result(self.flow.tap(Shifting(self.entry(card_id))), card_flow.APPROVED)
        self.assertNotIn(b"telegram", self.data())


class CreateRefusalTests(_Base):
    def refused(self, reason, kind="plan", text=TEXT, ref=RUN, ref_hash=HASH, flow=None):
        self.assert_result((flow or self.flow).create(kind, text, ref, ref_hash), card_flow.REFUSED, reason)
        self.assertEqual(self.rows, [])

    def test_kind_without_an_action(self):
        for kind in ("scope", "", None, ["plan"], _Str("plan")):
            self.refused("unknown kind", kind=kind)
        self.refused("unknown kind", flow=self.make(actions={"plan": None}))

    def test_text_must_be_real_text(self):
        for text in (None, 7, "", " \n\t", _Str(TEXT)):
            self.refused("invalid text", text=text)

    def test_ref_is_a_closed_pattern(self):
        for ref in (None, "", "../x", "run 7", "run-7\n" + HASH, "r" * 65, _Str(RUN)):
            self.refused("invalid ref", ref=ref)

    def test_hash_is_64_lowercase_hex(self):
        for ref_hash in (None, "", "ab", HASH + "\n", HASH.upper(), _Str(HASH)):
            self.refused("invalid hash", ref_hash=ref_hash)

    def test_text_over_what_the_face_shows(self):
        room = card_flow.MAX_SHOWN - len(f"plan {RUN}\n{HASH}\n\n")
        self.refused("text too long to show", text="x" * (room + 1))
        self.assertEqual(self.flow.create("plan", "x" * room, RUN, HASH).verdict, card_flow.CREATED)
        row = port._row({**self.rows[0], "id": 1, "ts": 1.0, "source": "pc"})
        self.assertEqual(card_view.to_face(row, True)["body"], self.rows[0]["text"])

    def test_store_refusal_is_passed_on(self):
        self.refused("invalid ttl", flow=self.make(ttl=0))

    def test_card_that_was_not_shown_cannot_act(self):
        def boom(row):
            raise OSError("disk")

        for writer in (boom, lambda row: None, lambda row: 1):
            flow = self.make(write_row=writer, random_bytes=os.urandom)
            out = flow.create("plan", TEXT, RUN, HASH)
            self.assert_result(out, card_flow.REFUSED, "card not shown")
            self.assert_result(flow.tap(self.entry(out.card_id)), card_flow.REFUSED, "unknown card")
        self.assertEqual(self.calls, [])

    def test_hostile_input_never_raises(self):
        card_id = self.card()

        def check(value):
            for args in ((value, TEXT, RUN, HASH), ("plan", TEXT, RUN, value)):
                self.assertEqual(self.flow.create(*args).verdict, card_flow.REFUSED)
            for args in (("plan", value, RUN, HASH), ("plan", TEXT, value, HASH)):  # some are plain text or a legal ref
                self.assertIn(self.flow.create(*args).verdict, (card_flow.CREATED, card_flow.REFUSED))
            for key in ("card_id", "choice", "source"):
                out = self.flow.tap({**self.entry(card_id), key: value})
                self.assertEqual(out.verdict, card_flow.REFUSED)

        for values in (HOSTILE_TEXT, HOSTILE_NUMBERS, HOSTILE_JSON):
            each(self, values, check)
        self.assertEqual(self.calls, [])

    def test_broken_part_is_a_refusal(self):
        card_id = self.card()
        broken = mock.Mock(side_effect=RuntimeError("private"))
        self.assert_result(self.make(clock=broken).create("plan", TEXT, RUN, HASH),
                           card_flow.REFUSED, "internal error")
        with mock.patch.object(self.flow, "_check_tap", broken):
            self.assert_result(self.flow.tap(self.entry(card_id)), card_flow.REFUSED, "internal error")
        self.assertEqual(self.calls, [])


class ActionTests(_Base):
    def test_failed_action_is_not_shown_as_approved(self):
        for answer, reason in ((RuntimeError("private"), "action raised RuntimeError"),
                               (False, "action refused"), (None, "action refused"), (1, "action refused")):
            with self.subTest(reason=reason, answer=type(answer).__name__):
                self.rows.clear()
                self.calls.clear()
                self.answer = answer
                flow = self.make(random_bytes=os.urandom)
                card_id = self.card(flow)
                self.assert_result(flow.tap(self.entry(card_id)), card_flow.FAILED, reason)
                self.assertEqual(self.states(), [talk_card.PENDING, "FAILED"])
                self.assertIs(self.rows[1]["failed"], True)
                self.assertNotIn("private", repr(self.rows))
                self.answer = True  # a failed action is not tried again
                self.assert_result(flow.tap(self.entry(card_id)), card_flow.REFUSED, "already resolved")
                self.assertEqual(len(self.calls), 1)

    def test_plan_card_approves_the_hash_it_showed(self):
        card_id = self.card()
        shown = self.rows[0]
        self.assertEqual(shown["text"].split("\n")[:2], [f"plan {RUN}", HASH])
        self.assertIn(TEXT, shown["text"])
        other = "cd" * 32
        out = self.flow.tap(self.entry(card_id, source="telegram", ref_hash=other, plan_hash=other))
        self.assert_result(out, card_flow.APPROVED)
        self.assertEqual(self.calls, [(RUN, HASH)])
        self.assertEqual(self.states(), [talk_card.PENDING, talk_card.APPROVED])
        self.assertEqual(self.rows[1]["text"], shown["text"])

    def test_content_the_card_does_not_cover_never_acts(self):
        other = talk_card.create("other text", "plan", [RUN, HASH], 1000.0, 60.0, lambda n: b"\x09" * n, cards={})
        real = talk_card_store.open_store(self.path)

        def resolve(tap):
            swapped = talk_card.Tap(other.card.card_id, tap.choice, tap.view, tap.sequence, tap.time)
            return talk_card.resolve(other.cards, swapped)

        flow = self.make(store=SimpleNamespace(create=real.create, resolve=resolve))
        card_id = self.card(flow)
        self.assert_result(flow.tap(self.entry(card_id)), card_flow.FAILED, "content mismatch")
        self.assertEqual((self.calls, self.states()), ([], [talk_card.PENDING, "FAILED"]))

    def test_only_an_exact_true_verify_passes(self):
        api = SimpleNamespace(**{**vars(talk_card), "verify": lambda *args: 1})
        flow = self.make(card_api=api)
        self.assert_result(flow.tap(self.entry(self.card(flow))), card_flow.FAILED, "content mismatch")
        self.assertEqual(self.calls, [])

    def test_lost_result_row_keeps_the_verdict(self):
        answers = iter([True, False])
        flow = self.make(write_row=lambda row: next(answers))
        card_id = self.card(flow)
        self.assert_result(flow.tap(self.entry(card_id)), card_flow.APPROVED, "result not shown")
        self.assert_result(flow.tap(self.entry(card_id)), card_flow.REFUSED, "already resolved")
        self.assertEqual(len(self.calls), 1)

    def test_lost_result_row_keeps_the_failure_reason(self):
        answers = iter([True, False])
        self.answer = False
        flow = self.make(write_row=lambda row: next(answers))
        self.assert_result(flow.tap(self.entry(self.card(flow))), card_flow.FAILED, "action refused")

    def test_rows_fit_the_face(self):
        self.answer = False
        flow = self.make()
        flow.tap(self.entry(self.card(flow)))
        waiting, closed = (port._row({**r, "id": i, "ts": 1.0, "source": "pc"}) for i, r in enumerate(self.rows, 1))
        self.assertTrue(waiting.buttons)
        self.assertFalse(closed.buttons)
        self.assertEqual((waiting.failed, closed.failed), (False, True))


class OnceTests(_Base):
    """CARDFLOW2: a card acts once in the life of the process, whatever the store file says."""

    def put_back(self, data):
        with open(self.path, "wb") as fh:
            fh.write(data)

    def test_neg_rolled_back_store_never_runs_a_card_twice(self):
        for name, choice, answer, wait, calls in (
                ("approved", "approve", True, 0, 1), ("failed", "approve", False, 0, 1),
                ("raised", "approve", RuntimeError("x"), 0, 1), ("rejected", "reject", True, 0, 0),
                ("expired", "approve", True, 60, 0)):
            with self.subTest(name):
                self.now, self.answer = 1000.0, answer
                self.rows.clear()
                self.calls.clear()
                flow = self.make(random_bytes=os.urandom)
                card_id = self.card(flow)
                created_only = self.data()
                self.now += wait
                flow.tap(self.entry(card_id, choice))
                self.assertEqual((len(self.calls), len(self.rows)), (calls, 2))
                self.now, self.answer = 1000.0, True
                self.put_back(created_only)
                self.assert_result(flow.tap(self.entry(card_id)), card_flow.REFUSED, "already resolved")
                self.assertEqual((len(self.calls), len(self.rows)), (calls, 2))
                tap = talk_card.Tap(card_id, "approve", "pc", 1, self.now)  # the file itself would allow it
                self.assertEqual(talk_card_store.open_store(self.path).resolve(tap).verdict, talk_card.APPROVED)

    def test_neg_tap_from_inside_the_action_is_refused(self):
        inner = []

        def act(ref, ref_hash):
            self.calls.append(ref)
            self.put_back(created_only)
            if len(self.calls) == 1:
                inner.append(flow.tap(self.entry(card_id)))
            return True

        flow = self.make(actions={"plan": act})
        card_id = self.card(flow)
        created_only = self.data()
        self.assert_result(flow.tap(self.entry(card_id)), card_flow.APPROVED)
        self.assert_result(inner[0], card_flow.REFUSED, "already resolved")
        self.assertEqual((self.calls, self.states()), ([RUN], [talk_card.PENDING, talk_card.APPROVED]))

    def test_neg_second_caller_between_the_store_and_the_action(self):
        real, inner = talk_card_store.open_store(self.path), []

        def resolve(tap):
            out = real.resolve(tap)
            if not inner:  # the second caller gets through the store before the first one acts
                inner.append(None)
                self.put_back(created_only)
                inner[0] = flow.tap(self.entry(card_id))
            return out

        flow = self.make(store=SimpleNamespace(create=real.create, resolve=resolve))
        card_id = self.card(flow)
        created_only = self.data()
        self.assert_result(flow.tap(self.entry(card_id)), card_flow.REFUSED, "already resolved")
        self.assert_result(inner[0], card_flow.APPROVED)
        self.assertEqual((len(self.calls), self.states()), (1, [talk_card.PENDING, talk_card.APPROVED]))

    def test_waiting_card_survives_many_closed(self):
        real, inner = talk_card_store.open_store(self.path), []

        def resolve(tap):
            out = real.resolve(tap)
            if tap.card_id == slow and not inner:  # this tap waits here while its card and more than the cap close
                inner.append(None)
                self.put_back(created_only)
                for card_id in (slow, *others):
                    inner.append(flow.tap(self.entry(card_id)))
            return out

        flow = self.make(store=SimpleNamespace(create=real.create, resolve=resolve))
        with mock.patch.object(card_flow, "MAX_CLOSED", 2):
            waiting, slow, *others = [self.card(flow) for _ in range(5)]
            created_only = self.data()
            self.assert_result(flow.tap(self.entry(slow)), card_flow.REFUSED, "already resolved")
            for got in inner[1:]:
                self.assert_result(got, card_flow.APPROVED)
            self.assertEqual(len(self.calls), 4)
            self.assert_result(flow.tap(self.entry(slow)), card_flow.REFUSED, "unknown card")  # the cap still holds
            self.assert_result(flow.tap(self.entry(waiting)), card_flow.APPROVED)
        self.assertEqual(len(self.calls), 5)

    def test_neg_only_the_newest_closed_cards_are_remembered(self):
        self.assertEqual(card_flow.MAX_CLOSED, 256)
        with mock.patch.object(card_flow, "MAX_CLOSED", 2):
            cards = [self.card() for _ in range(3)]
            for card_id in cards:
                self.assert_result(self.flow.tap(self.entry(card_id)), card_flow.APPROVED)
            for card_id, reason in zip(cards, ("unknown card", "already resolved", "already resolved"), strict=True):
                self.assert_result(self.flow.tap(self.entry(card_id)), card_flow.REFUSED, reason)
        self.assertEqual(len(self.calls), 3)

    def test_neg_a_card_id_is_never_given_twice(self):
        flow = self.make(random_bytes=lambda n: b"\x05" * n)
        empty = self.data() if os.path.exists(self.path) else b""
        card_id = self.card(flow)
        for close in (False, True):  # live, then closed
            if close:
                self.assert_result(flow.tap(self.entry(card_id)), card_flow.APPROVED)
            self.put_back(empty)
            rows = len(self.rows)
            self.assert_result(flow.create("plan", "Other text.", RUN, HASH), card_flow.REFUSED, "card id already used")
            self.assertEqual(len(self.rows), rows)
            self.put_back(empty)
            real = talk_card_store.open_store(self.path)
            real.create(self.rows[0]["text"], "plan", [RUN, HASH], self.now, 60.0, lambda n: b"\x05" * n)
        self.assert_result(flow.tap(self.entry(card_id)), card_flow.REFUSED, "already resolved")
        self.assertEqual(len(self.calls), 1)


class ShownTextTests(_Base):
    """CARDFLOW2: what the face draws is what was digested."""

    def test_neg_separator_in_the_text_is_refused(self):
        found = [c for c in map(chr, range(0x10000)) if c != "\n" and len(f"a{c}b".splitlines()) > 1]
        self.assertLessEqual({"\u2028", "\u2029", "\x85", "\r", "\v", "\f"}, set(found))
        for char in [*found, "\x1f"]:
            with self.subTest(ascii(char)):
                out = self.flow.create("plan", f"first{char}second", RUN, HASH)
                self.assert_result(out, card_flow.REFUSED, "line separator in text")
        self.assertEqual(self.rows, [])

    def test_shown_text_is_the_digested_text(self):
        spaces = [c for c in map(chr, range(0x10000)) if unicodedata.category(c) == "Zs"]
        self.assertIn("\xa0", spaces)
        text = "".join(f"e\u0301{c}b" for c in spaces) + "\n\tend"
        out = self.flow.create("plan", text, RUN, HASH)
        self.assertEqual(out.verdict, card_flow.CREATED)
        body = card_view.to_face(port._row({**self.rows[0], "id": 1, "ts": 1.0, "source": "pc"}), True)["body"]
        self.assertEqual(body, f"plan {RUN}\n{HASH}\n\n" + "\xe9 b" * len(spaces) + "\n\tend")
        self.assertEqual(body, self.rows[0]["text"])
        tap = talk_card.Tap(out.card_id, "approve", "pc", 1, self.now)
        stored = talk_card_store.open_store(self.path).resolve(tap).card
        self.assertIs(talk_card.verify(stored, body, "plan", [RUN, HASH]), True)

    def test_neg_length_counts_before_and_after_the_normal_form(self):
        room = card_flow.MAX_SHOWN - len(f"plan {RUN}\n{HASH}\n\n")
        for text in ("\u0958" * room, "e\u0301" * room):  # grows to two each; shrinks to one each
            self.assert_result(self.flow.create("plan", text, RUN, HASH), card_flow.REFUSED, "text too long to show")
        self.assertEqual(self.rows, [])


class RowTests(_Base):
    """CARDFLOW2: the binding and the rows go together, and a lost row is always told."""

    def test_tap_before_the_row_is_written_works(self):
        inner = []

        def write_row(row):
            if row["state"] == talk_card.PENDING:
                inner.append(flow.tap(self.entry(row["card_id"])))
            return self.write_row(row)

        flow = self.make(write_row=write_row)
        card_id = self.card(flow)
        self.assert_result(inner[0], card_flow.APPROVED)
        self.assertEqual((self.calls, self.states()), ([(RUN, HASH)], [talk_card.APPROVED, talk_card.PENDING]))
        self.assert_result(flow.tap(self.entry(card_id)), card_flow.REFUSED, "already resolved")

    def test_failed_row_write_takes_the_binding_back(self):
        early = []

        def write_row(row):
            if row["state"] == talk_card.PENDING:
                if early:
                    early.append(flow.tap(self.entry(row["card_id"])))
                return False
            return self.write_row(row)

        flow = self.make(write_row=write_row)
        out = flow.create("plan", TEXT, RUN, HASH)
        self.assert_result(out, card_flow.REFUSED, "card not shown")
        self.assert_result(flow.tap(self.entry(out.card_id)), card_flow.REFUSED, "unknown card")
        self.assertEqual(self.calls, [])
        early.append(None)  # a tap that got in first did act: create must not say refused
        out = flow.create("plan", TEXT, RUN, HASH)
        self.assert_result(out, card_flow.CREATED, "card not shown")
        self.assert_result(early[1], card_flow.APPROVED)
        self.assert_result(flow.tap(self.entry(out.card_id)), card_flow.REFUSED, "already resolved")
        self.assertEqual(len(self.calls), 1)

    def test_tap_before_failed_row_write_one_answer(self):
        real = talk_card_store.open_store(self.path)
        for choice in ("approve", "reject"):
            with self.subTest(choice):
                in_store, created, tapped, threads = threading.Event(), threading.Event(), [], []

                def resolve(tap, in_store=in_store, created=created):
                    out = real.resolve(tap)
                    in_store.set()  # the store took the tap; create gives up before the tap can claim the card
                    created.wait(30)
                    return out

                def write_row(row, choice=choice, in_store=in_store, tapped=tapped, threads=threads):
                    self.rows.append(row)
                    threads.append(threading.Thread(
                        target=lambda: tapped.append(flow.tap(self.entry(row["card_id"], choice)))))
                    threads[-1].start()
                    in_store.wait(30)
                    return False

                self.rows.clear()
                flow = self.make(store=SimpleNamespace(create=real.create, resolve=resolve), write_row=write_row,
                                 random_bytes=os.urandom)
                try:
                    out = flow.create("plan", TEXT, RUN, HASH)
                finally:
                    created.set()
                    for thread in threads:
                        thread.join(60)
                self.assertTrue(in_store.is_set())
                self.assert_result(out, card_flow.REFUSED, "card not shown")
                self.assertEqual(tapped, [out])  # both callers hear the same: never shown, nothing done
                self.assertEqual((self.calls, self.states()), ([], [talk_card.PENDING]))
                self.assert_result(flow.tap(self.entry(out.card_id)), card_flow.REFUSED, "unknown card")

    def test_closing_row_says_what_it_replaces(self):
        for choice, answer, wait, state in (
                ("approve", True, 0, talk_card.APPROVED), ("reject", True, 0, talk_card.REJECTED),
                ("approve", False, 0, "FAILED"), ("approve", True, 60, talk_card.EXPIRED)):
            with self.subTest(state):
                self.rows.clear()
                self.now, self.answer = 1000.0, answer
                flow = self.make(random_bytes=os.urandom)
                card_id = self.card(flow)
                self.now += wait
                self.assertEqual(flow.tap(self.entry(card_id, choice)).note, "")
                pending, closing = self.rows
                self.assertNotIn("replaces", pending)
                self.assertEqual((closing["state"], closing["card_id"], closing["replaces"]), (state, card_id, card_id))

    def test_failed_closing_row_is_reported_beside_the_reason(self):
        def boom(row):
            raise OSError("private")

        for lost in (lambda row: False, boom):
            for choice, answer, wait, verdict, reason in (
                    ("approve", False, 0, card_flow.FAILED, "action refused"),
                    ("approve", True, 60, card_flow.REFUSED, "card expired"),
                    ("approve", True, 0, card_flow.APPROVED, "result not shown"),
                    ("reject", True, 0, card_flow.REJECTED, "result not shown")):
                with self.subTest(reason=reason, verdict=verdict):
                    self.now, self.answer = 1000.0, answer
                    flow = self.make(random_bytes=os.urandom, write_row=lambda row, lost=lost: (
                        self.write_row if row["state"] == talk_card.PENDING else lost)(row))
                    card_id = self.card(flow)
                    self.now += wait
                    out = flow.tap(self.entry(card_id, choice))
                    self.assert_result(out, verdict, reason)
                    self.assertEqual((out.note, out.card_id), ("sonuç satırı yazılamadı", card_id))


if __name__ == "__main__":
    unittest.main()
