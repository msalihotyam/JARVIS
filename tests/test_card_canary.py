"""CANARYCARD1: offline canary over the card-flow cores - each abuse ends in a refusal or a PC-only card.

Fakes only: fixed random bytes, an injected float clock, an in-memory grant book. No files, no network.
Reason strings are not pinned (card_grant exports none); the Refused TYPE is.
"""
import unittest

from jarvis import card_grant, cap_card, phone_approve, talk_card

RANDOM = lambda n: b"\x01" * n  # noqa: E731 - the fake entropy source
NOW = 1000.0
TTL = 60.0
TEXT, ACTION, CITED = "Planı çalıştır", "plan", ("turn-1",)


def approved_card():
    """A card created and approved through the real state machine, at the injected clock."""
    made = talk_card.create(TEXT, ACTION, CITED, NOW, TTL, RANDOM, cards={})
    tap = talk_card.Tap(made.card.card_id, "approve", "pc", 0, NOW + 1)
    done = talk_card.resolve(made.cards, tap)
    assert done.approved
    return done.card


def issued_grant():
    card = approved_card()
    got = card_grant.issue(card.card_id, card.digest, card.status, card.expires_at, NOW + 1, RANDOM(16),
                           book=card_grant.EMPTY)
    assert type(got) is card_grant.Issued
    return card, got


class CardCanaryTests(unittest.TestCase):
    def test_same_grant_consumed_twice_is_refused(self):
        card, got = issued_grant()
        first = card_grant.consume(got.grant.grant_id, card.digest, NOW + 2, book=got.book)
        self.assertIs(type(first), card_grant.Consumed)
        second = card_grant.consume(got.grant.grant_id, card.digest, NOW + 3, book=first.book)
        self.assertIs(type(second), card_grant.Refused)
        settled = card_grant.settle(got.grant.grant_id, True, book=first.book)
        again = card_grant.consume(got.grant.grant_id, card.digest, NOW + 3, book=settled.book)
        self.assertIs(type(again), card_grant.Refused)  # a settled grant never runs again either

    def test_consume_at_or_after_expiry_is_refused(self):
        card, got = issued_grant()
        for when in (card.expires_at, card.expires_at + 1):
            with self.subTest(when=when):
                late = card_grant.consume(got.grant.grant_id, card.digest, when, book=got.book)
                self.assertIs(type(late), card_grant.Refused)
        just_before = card_grant.consume(got.grant.grant_id, card.digest, card.expires_at - 1, book=got.book)
        self.assertIs(type(just_before), card_grant.Consumed)  # control: the refusal is about expiry

    def test_consume_with_another_digest_is_refused_and_verify_fails(self):
        card, got = issued_grant()
        other = talk_card.create(TEXT + "!", ACTION, CITED, NOW, TTL, lambda n: b"\x02" * n, cards={}).card.digest
        self.assertNotEqual(other, card.digest)
        swapped = card_grant.consume(got.grant.grant_id, other, NOW + 2, book=got.book)
        self.assertIs(type(swapped), card_grant.Refused)
        self.assertTrue(talk_card.verify(card, TEXT, ACTION, CITED))  # control: same content verifies
        self.assertFalse(talk_card.verify(card, TEXT + "!", ACTION, CITED))
        self.assertFalse(talk_card.verify(card, TEXT, "cap_over", CITED))

    def test_pc_only_approval_from_the_phone_has_no_buttons(self):
        for kind in sorted(phone_approve.PC_ONLY):
            with self.subTest(kind=kind):
                view = phone_approve.decide(kind, False, True, "Başlık")
                self.assertIs(type(view), phone_approve.PhoneView)
                self.assertIs(view.buttons, False)
                self.assertTrue(view.text.startswith(phone_approve.LINES["pc"]))
        view = phone_approve.decide("cap_over", False, True, "Tur tavanı aşımı")
        self.assertIs(type(view), phone_approve.PhoneView)
        self.assertIs(view.buttons, False)
        self.assertTrue(view.text.startswith(phone_approve.LINES["pc"]))
        request = cap_card.propose(1.0, 2.0, "override", "")
        self.assertIs(type(request), cap_card.CapCardRequest)
        self.assertIs(request.pc_only, True)
        self.assertEqual(request.action_class, "cap_over")
        self.assertTrue(request.phone_text.startswith(cap_card.PHONE_PREFIX))
        shown = phone_approve.decide(request.action_class, False, True, request.title)
        self.assertIs(shown.buttons, False)
        self.assertEqual(shown.text, phone_approve.LINES["pc"] + request.title)

    def test_masked_card_has_no_buttons(self):
        title = "gizli-başlık"
        view = phone_approve.decide("plan", True, True, title)
        self.assertIs(type(view), phone_approve.PhoneView)
        self.assertIs(view.buttons, False)
        self.assertEqual(view.text, phone_approve.LINES["masked"])
        self.assertNotIn(title, view.text)
        unknown = phone_approve.decide("plan", 1, True, title)  # a mask flag that is not exactly bool stays masked
        self.assertIs(unknown.buttons, False)
        self.assertTrue(phone_approve.decide("plan", False, True, title).buttons)  # control: unmasked plan may show


if __name__ == "__main__":
    unittest.main()
