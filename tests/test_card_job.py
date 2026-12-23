"""CARDJOB1: one approval starts one job (the real card flow, card store and grant ledger, in TEMP)."""

import itertools
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from jarvis import card_flow, card_grant, card_grant_store, card_job, talk_card, talk_card_source, talk_card_store
from jarvis.card_grant import Refused
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each

RUN, HASH = "run-7", "ab" * 32
OTHER, OTHER_HASH = "run-8", "cd" * 32
FAILED = (card_flow.FAILED, "action refused")
NOT_TEXT = [n for n in HOSTILE_NUMBERS if type(n) is not str]


class _Str(str):
    """Equal to a real string, but not the exact type."""


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)
        self.ledger = os.path.join(self.root, "ledger.jsonl")
        self.addCleanup(card_grant_store._SEEN.clear)
        self.now = 1000.0
        self.jobs = {ref: card_job.Job(ref, digest, card_job.WAITING)
                     for ref, digest in ((RUN, HASH), (OTHER, OTHER_HASH))}
        self.pairs = {}
        self.started = []
        self.answer = True
        ids = itertools.count(1)
        self.random = lambda n: next(ids).to_bytes(n, "big")
        self.store = talk_card_store.open_store(os.path.join(self.root, "cards.jsonl"))
        self.job = self.make()
        self.flow = card_flow.CardFlow(
            store=self.store, card_api=talk_card, check_tap=talk_card_source.check_tap,
            write_row=lambda row: True, actions={"plan": lambda *pair: self.job.approve(*pair)},
            clock=lambda: self.now, random_bytes=self.random, ttl=60.0)

    def make(self, **changes):
        parts = {"read_job": self.jobs.get, "read_card": self.read_card, "start": self.start,
                 "ledger": self.ledger, "clock": lambda: self.now, "random_bytes": self.random}
        return card_job.CardJob(**{**parts, **changes})

    def read_card(self, ref, ref_hash):
        return self.store.cards.get(self.pairs.get((ref, ref_hash)))

    def start(self, ref, ref_hash, grant):
        # what the ledger proves at the moment of the start
        self.started.append((ref, ref_hash, grant, card_grant_store.load(self.ledger).grants.get(grant.grant_id)))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def card(self, ref=RUN, ref_hash=HASH):
        out = self.flow.create("plan", "Three slices, tests first.", ref, ref_hash)
        self.assertEqual((out.verdict, out.reason), (card_flow.CREATED, ""))
        self.pairs[ref, ref_hash] = out.card_id
        return out.card_id

    def tap(self, card_id, source="pc"):
        out = self.flow.tap({"card_id": card_id, "choice": "approve", "source": source, "sequence": 1})
        return out.verdict, out.reason

    def approved(self, ref=RUN, ref_hash=HASH):
        """An approved card whose tap called no action yet."""
        card_id = self.card(ref, ref_hash)
        self.store.resolve(talk_card.Tap(card_id, "approve", "pc", 1, self.now))
        self.assertEqual(self.store.cards[card_id].status, talk_card.APPROVED)
        return card_id

    def grants(self):
        return dict(card_grant_store.load(self.ledger).grants)

    def assert_nothing(self, out, reason):
        """Refused with this reason, no start and no grant in the ledger."""
        self.assertEqual(out, Refused(reason))
        self.assertEqual(self.started, [])
        self.assertEqual(self.grants(), {})


class RefusedJobTests(_Base):
    def test_neg_other_job_refused(self):
        self.jobs[RUN] = card_job.Job(OTHER, HASH, card_job.WAITING)
        self.assertEqual(self.tap(self.card()), FAILED)

        def check(ref):
            self.jobs[RUN] = card_job.Job(ref, HASH, card_job.WAITING)
            self.assert_nothing(self.job.approve(RUN, HASH), "other_job")
        each(self, [OTHER, "", RUN.upper(), RUN + " ", RUN + "\n"], check)

    def test_neg_changed_hash_refused(self):
        card_id = self.card()
        self.jobs[RUN] = card_job.Job(RUN, OTHER_HASH, card_job.WAITING)
        self.assertEqual(self.tap(card_id), FAILED)

        def check(ref_hash):
            self.jobs[RUN] = card_job.Job(RUN, ref_hash, card_job.WAITING)
            self.assert_nothing(self.job.approve(RUN, HASH), "job_changed")
        each(self, [OTHER_HASH, "", HASH.upper(), HASH[:-1], HASH + "\n"], check)

    def test_neg_ended_job_refused(self):
        card_id = self.card()
        self.jobs[RUN] = card_job.Job(RUN, HASH, card_job.ENDED)
        self.assertEqual(self.tap(card_id), FAILED)
        self.assert_nothing(self.job.approve(RUN, HASH), "job_ended")

    def test_neg_gone_job_refused(self):
        card_id = self.card()
        del self.jobs[RUN]
        self.assertEqual(self.tap(card_id), FAILED)
        self.assert_nothing(self.job.approve(RUN, HASH), "job_gone")

    def test_neg_job_in_any_other_state_refused(self):
        self.approved()

        def check(state):
            self.jobs[RUN] = card_job.Job(RUN, HASH, state)
            self.assert_nothing(self.job.approve(RUN, HASH), "job_not_waiting")
        each(self, ["", "running", "Waiting", "waiting ", "waiting\n", *HOSTILE_TEXT, *HOSTILE_JSON], check)

    def test_neg_job_of_a_wrong_type_refused(self):
        self.approved()
        lookalike = SimpleNamespace(ref=RUN, ref_hash=HASH, state=card_job.WAITING)
        values = [lookalike, vars(lookalike), (RUN, HASH, card_job.WAITING), "", False,
                  card_job.Job(_Str(RUN), HASH, card_job.WAITING), card_job.Job(RUN, _Str(HASH), card_job.WAITING),
                  card_job.Job(RUN, HASH, _Str(card_job.WAITING)), *(card_job.Job(RUN, HASH, n) for n in NOT_TEXT)]

        def check(value):
            self.jobs[RUN] = value
            self.assert_nothing(self.job.approve(RUN, HASH), "job_unreadable")
        each(self, values, check)

    def test_neg_bad_ref_refused(self):
        job = self.make(read_job=lambda ref: card_job.Job(ref, HASH, card_job.WAITING),
                        read_card=lambda *pair: self.store.cards[card_id])
        card_id = self.approved()
        each(self, ["", "../run-7", "run 7", "run-7\n", "r" * 65, _Str(RUN), b"run-7", *NOT_TEXT],
             lambda ref: self.assert_nothing(job.approve(ref, HASH), "bad_ref"))

    def test_neg_bad_hash_refused(self):
        card_id = self.approved()

        def check(value):
            job = self.make(read_job=lambda ref: card_job.Job(ref, value, card_job.WAITING),
                            read_card=lambda *pair: self.store.cards[card_id])
            self.assert_nothing(job.approve(RUN, value), "bad_hash")
        each(self, ["", HASH.upper(), HASH[1:], HASH + "a", HASH + "\n", _Str(HASH), *NOT_TEXT], check)


class RefusedCardTests(_Base):
    def test_neg_expired_card_refused(self):
        card_id = self.card()
        self.now += 60.0
        self.assertEqual(self.tap(card_id), (card_flow.REFUSED, "card expired"))
        self.assertEqual((self.started, self.grants()), ([], {}))
        self.approved(OTHER, OTHER_HASH)
        self.now += 60.0  # the tap was in time, the grant is not
        self.assert_nothing(self.job.approve(OTHER, OTHER_HASH), "expired")

    def test_neg_card_that_is_not_approved_refused(self):
        card_id = self.card()
        self.assert_nothing(self.job.approve(RUN, HASH), "not_approved")
        self.flow.tap({"card_id": card_id, "choice": "reject", "source": "pc", "sequence": 1})
        self.assertEqual(self.store.cards[card_id].status, talk_card.REJECTED)
        self.assert_nothing(self.job.approve(RUN, HASH), "not_approved")

    def test_neg_missing_card_refused(self):
        self.assert_nothing(self.job.approve(RUN, HASH), "card_gone")

    def test_neg_damaged_card_refused(self):
        card_id = self.approved()
        good = self.store.cards[card_id]
        fields = {n: getattr(good, n) for n in ("card_id", "digest", "status", "expires_at")}
        bad = [("card_id", "card-1"), ("digest", None), ("status", None), ("expires_at", "soon"), ("expires_at", True)]

        def check(change):
            card = SimpleNamespace(**{**fields, change[0]: change[1]})
            self.assert_nothing(self.make(read_card=lambda *pair: card).approve(RUN, HASH), "malformed")
        each(self, bad, check)
        self.assert_nothing(self.make(read_card=lambda *pair: object()).approve(RUN, HASH), "internal_error")


class LedgerTests(_Base):
    def test_neg_ledger_write_failure_starts_nothing(self):
        self.ledger = os.path.join(self.root, "none", "ledger.jsonl")
        self.job = self.make()
        self.assertEqual(self.tap(self.card()), FAILED)
        self.assert_nothing(self.job.approve(RUN, HASH), "not_committed")

    def test_neg_unknown_ledger_write_starts_nothing(self):
        self.approved()
        with mock.patch.object(card_grant_store, "_save", return_value=False):  # the line landed, the mark did not
            self.assertEqual(self.job.approve(RUN, HASH), Refused("not_committed"))
        self.assertEqual(self.job.approve(RUN, HASH), Refused("already_issued"))
        self.assertEqual(self.started, [])

    def test_neg_damaged_ledger_starts_nothing(self):
        self.approved()
        with open(self.ledger, "wb") as fh:
            fh.write(b"{half")
        self.assertEqual(self.job.approve(RUN, HASH), Refused("corrupt_file"))
        self.assertEqual(self.started, [])


    def test_neg_odd_ledger_path_clock_or_random_starts_nothing(self):
        self.approved()
        short = card_grant.MIN_RANDOM_BYTES - 1
        parts = [*(("ledger", p) for p in ("", "ledger.jsonl", None, self.root, os.fsencode(self.ledger), 7)),
                 *(("clock", lambda n=n: n) for n in (True, None, "1", -1.0, float("nan"), float("inf"), 10**400)),
                 *(("random_bytes", lambda n, b=b: b) for b in (b"", b"x" * short, "x" * 16, None, bytearray(16)))]

        def check(part):
            out = self.make(**dict([part])).approve(RUN, HASH)
            self.assertIs(type(out), Refused)
            self.assertEqual((self.started, self.grants()), ([], {}))
        each(self, parts, check)


class OnceTests(_Base):
    def test_neg_second_tap_starts_nothing(self):
        card_id = self.card()
        self.assertEqual(self.tap(card_id), (card_flow.APPROVED, ""))
        self.assertEqual(self.tap(card_id), (card_flow.REFUSED, "already resolved"))
        self.assertEqual(self.job.approve(RUN, HASH), Refused("already_issued"))
        card_grant_store._SEEN.clear()  # a restart: only the ledger file remembers
        self.assertEqual(self.make().approve(RUN, HASH), Refused("already_issued"))
        self.assertEqual(len(self.started), 1)

    def test_neg_two_cards_for_one_job_start_it_once(self):
        for want in ((card_flow.APPROVED, ""), FAILED):  # the reader still calls the job waiting
            self.assertEqual(self.tap(self.card()), want)
        self.assertEqual(len(self.started), 1)
        self.approved()
        self.assertEqual(self.job.approve(RUN, HASH), Refused("already_started"))

    def test_neg_two_approvals_at_once_start_one_job(self):
        ids = [self.approved() for _ in range(2)]
        cards = [self.store.cards[card_id] for card_id in ids]
        for name, given in (("one card", [cards[0], cards[0]]), ("two cards", cards)):
            with self.subTest(name):
                self.started.clear()
                self.ledger = os.path.join(self.root, name.replace(" ", "-") + ".jsonl")
                both, left, out = threading.Barrier(2, timeout=30), iter(given), []

                def clock():
                    both.wait()  # both have read a ledger without a grant
                    return self.now
                job = self.make(read_card=lambda *pair: next(left), clock=clock)
                threads = [threading.Thread(target=lambda: out.append(job.approve(RUN, HASH))) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(60)
                self.assertEqual((len(out), out.count(True), len(self.started)), (2, 1, 1))

    def test_neg_failed_start_is_not_tried_again(self):
        card_id = self.card()
        self.answer = OSError("private text")
        self.assertEqual(self.tap(card_id), FAILED)
        self.answer = True
        self.approved()
        self.assertEqual(self.job.approve(RUN, HASH), Refused("already_started"))
        self.assertEqual(len(self.started), 1)

    def test_neg_only_true_from_start_is_a_start(self):
        for i, answer in enumerate([None, 1, "ok", Refused("no"), OSError("private text")]):
            with self.subTest(answer=repr(answer)):
                self.answer = answer
                self.approved()
                self.assertEqual(self.make().approve(RUN, HASH), Refused("start_failed"))
                self.assertEqual(len(self.started), i + 1)

    def test_neg_no_part_that_raises_gets_out(self):
        self.approved()

        def boom(*args):
            raise RuntimeError("private text")
        for part in ("read_job", "read_card", "clock", "random_bytes"):
            with self.subTest(part):
                self.assert_nothing(self.make(**{part: boom}).approve(RUN, HASH), "internal_error")


class ApprovedTests(_Base):
    def test_neg_two_open_cards_each_hit_own_job(self):
        first, second = self.card(), self.card(OTHER, OTHER_HASH)
        self.assertEqual(self.tap(second), (card_flow.APPROVED, ""))
        self.assertEqual([(s[0], s[1], s[2].card_id) for s in self.started], [(OTHER, OTHER_HASH, second)])
        self.assertEqual(self.tap(first), (card_flow.APPROVED, ""))
        self.assertEqual([(s[0], s[1], s[2].card_id) for s in self.started[1:]], [(RUN, HASH, first)])

    def test_approved_tap_starts_the_right_job_once(self):
        for source, ref, digest in (("pc", RUN, HASH), ("telegram", OTHER, OTHER_HASH)):
            with self.subTest(source):
                self.started.clear()
                card_id = self.card(ref, digest)
                self.assertEqual(self.tap(card_id, source), (card_flow.APPROVED, ""))
                [(got_ref, got_hash, grant, on_disk)] = self.started
                card = self.store.cards[card_id]
                self.assertEqual((got_ref, got_hash), (ref, digest))
                self.assertEqual((grant.card_id, grant.digest, grant.expires_at, grant.state),
                                 (card_id, card.digest, card.expires_at, card_grant.ISSUED))
                self.assertEqual(on_disk, grant)  # durable before the start


if __name__ == "__main__":
    unittest.main()
