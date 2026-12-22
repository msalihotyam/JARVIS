"""PHONECARDSRC1: from a reply to the one card shown under it. Rows in memory only."""

import unittest
from types import SimpleNamespace

from jarvis import card_flow
from jarvis.phone_card_source import TITLE_MAX, PhoneCard, card_for_reply

REPLY, HASH = "reply-1", "ab" * 32
ID, OTHER_ID = "card-" + "1" * 32, "card-" + "2" * 32


class _Str(str):
    """Equal to a real string, but not the exact type."""


class _Dict(dict):
    def get(self, *_):
        raise RuntimeError("private")


class _Hostile:
    __hash__ = None

    def __eq__(self, other):
        raise RuntimeError("private")


def shown(kind="plan", body="Three slices"):
    return f"{kind} run-7\n{HASH}\n\n{body}"


def row(**changes):
    return {"kind": "approval_card", "who": "jarvis", "card_id": ID, "text": shown(),
            "state": "PENDING", "reply_to": REPLY, "secret": False, **changes}


def without(name):
    out = row()
    del out[name]
    return out


OPEN = PhoneCard(ID, "plan", "Three slices", False)


class NegativeTests(unittest.TestCase):
    def none(self, *rows, key=REPLY):
        self.assertIsNone(card_for_reply(list(rows), key))

    def test_neg_closed_card_not_returned(self):
        for state in ("APPROVED", "REJECTED", "EXPIRED", "FAILED", "pending", "", None, 1, _Str("PENDING")):
            with self.subTest(state=state):
                self.none(row(state=state))
                self.none(row(), row(state=state))
                self.none(row(state=state), row())  # newest first, or a late PENDING row

    def test_neg_closing_row_without_reply_still_closes(self):
        closing = without("reply_to")
        closing["state"] = "APPROVED"
        self.none(row(), closing)

    def test_neg_failed_mark_closes(self):
        self.none(row(failed=True))

    def test_neg_card_of_another_reply_not_returned(self):
        self.none(row(reply_to="reply-2"))
        self.none(row(reply_to=_Str(REPLY)))
        self.none(row(reply_to=True), key=1)
        self.none(row(reply_to="1"), key=1)
        self.none(row(), row(reply_to="reply-2"))  # one card, two replies: doubt

    def test_neg_row_without_reply_not_returned(self):
        self.none(without("reply_to"))
        self.none(without("reply_to"), key=None)

    def test_neg_bad_reply_key_returns_none(self):
        for key in (None, "", "  ", 0, -1, True, 1.0, b"reply-1", [], _Str(REPLY), _Hostile()):
            with self.subTest(key=type(key).__name__):
                self.none(row(reply_to=key), key=key)

    def test_neg_unknown_class_not_returned(self):
        for kind in ("action_approval", "command", "security", "scope", "Plan", "plans", "", "plan plan"):
            with self.subTest(kind=kind):
                self.none(row(text=shown(kind)))

    def test_neg_text_of_another_shape_not_returned(self):
        for text in (None, 7, b"plan", "", "plan", "plan run-7\nThree slices", "x" + shown(), "\n" + shown(),
                     shown().replace(HASH, HASH[1:]), _Str(shown()), _Hostile()):
            with self.subTest(text=type(text).__name__):
                self.none(row(text=text))

    def test_neg_two_cards_for_one_reply_returns_none(self):
        self.none(row(), row(card_id=OTHER_ID))
        self.none(row(), row(card_id=OTHER_ID, text=shown("command")))

    def test_neg_rows_of_one_card_that_disagree_return_none(self):
        self.none(row(), row(text=shown(body="Something else")))
        self.none(row(), row(secret=True))

    def test_neg_secret_card_has_no_title(self):
        for secret in (True, None, 0, "", "False", _Hostile()):
            with self.subTest(secret=type(secret).__name__):
                self.assertEqual(card_for_reply([row(secret=secret)], REPLY), PhoneCard(ID, "plan", "", True))
        self.assertEqual(card_for_reply([without("secret")], REPLY), PhoneCard(ID, "plan", "", True))

    def test_neg_unreadable_title_not_returned(self):
        self.none(row(text=shown(body=" \n\u202e\u200b\x00\n")))

    def test_neg_other_row_kind_not_returned(self):
        self.none(row(kind="message"))
        self.none(row(kind=_Hostile()))
        self.none(without("kind"))

    def test_neg_bad_card_id_not_returned(self):
        for card_id in (None, 7, "", "card-1", ID.upper(), ID + "\n", ID + ":x", _Str(ID), [], _Hostile()):
            with self.subTest(card_id=type(card_id).__name__):
                self.none(row(card_id=card_id))

    def test_neg_bad_rows_input_returns_none(self):
        for rows in (None, 7, "rows", row(), {ID: row()}, iter([row()]), _Hostile()):
            with self.subTest(rows=type(rows).__name__):
                self.assertIsNone(card_for_reply(rows, REPLY))


class CardTests(unittest.TestCase):
    def test_pending_plan_card_returned(self):
        self.assertEqual(card_for_reply([row()], REPLY), OPEN)
        self.assertEqual(card_for_reply((row(reply_to=12),), 12), OPEN)

    def test_repeated_row_is_one_card(self):
        self.assertEqual(card_for_reply([row(), row()], REPLY), OPEN)

    def test_closed_card_and_other_replies_do_not_hide_the_open_one(self):
        rows = [row(card_id=OTHER_ID), row(card_id=OTHER_ID, state="REJECTED"),
                row(card_id="card-" + "3" * 32, reply_to="reply-2"), row()]
        self.assertEqual(card_for_reply(rows, REPLY), OPEN)

    def test_bad_row_does_not_stop_the_pass(self):
        bad = [None, 7, "x", [], _Dict(row()), {}, row(card_id=[]), row(kind="message", state="APPROVED")]
        self.assertEqual(card_for_reply([*bad, row()], REPLY), OPEN)

    def test_title_is_one_clean_short_line(self):
        for body, title in (("\n  \n A\tb\u202e c \nsecond", "A b c"), ("x" * TITLE_MAX, "x" * TITLE_MAX),
                            ("x" * (TITLE_MAX + 1), "x" * (TITLE_MAX - 1) + "…")):
            with self.subTest(title=title):
                self.assertEqual(card_for_reply([row(text=shown(body=body))], REPLY).title, title)

    def test_input_rows_unchanged(self):
        rows = [row(), row(card_id=OTHER_ID, state="REJECTED")]
        before = [dict(r) for r in rows]
        card_for_reply(rows, REPLY)
        self.assertEqual(rows, before)


class CardFlowRowTests(unittest.TestCase):
    """The rows come from the real card_flow; store and card layer are stand-ins."""

    def setUp(self):
        self.rows = []
        api = SimpleNamespace(CREATED="created", APPROVED="approved", REJECTED="REJECTED", PENDING="PENDING",
                              Tap=lambda *a: a)
        store = SimpleNamespace(
            create=lambda *a: SimpleNamespace(verdict="created", card=SimpleNamespace(card_id=ID)),
            resolve=lambda tap: SimpleNamespace(verdict="REJECTED"))
        self.flow = card_flow.CardFlow(
            store=store, card_api=api, check_tap=lambda *a: SimpleNamespace(allowed=True),
            write_row=self.write, actions={"plan": lambda *a: True, "command": lambda *a: True},
            clock=lambda: 1.0, random_bytes=bytes, ttl=60.0)

    def write(self, line):
        self.rows.append(line)
        return True

    def under_reply(self):
        return [{**r, "reply_to": REPLY, "secret": False} for r in self.rows]

    def test_real_rows_open_then_closed(self):
        self.assertEqual(self.flow.create("plan", "Three slices", "run-7", HASH).verdict, card_flow.CREATED)
        self.assertEqual(card_for_reply(self.under_reply(), REPLY), OPEN)
        self.assertIsNone(card_for_reply(self.rows, REPLY))  # as written today: no reply key
        self.assertEqual(self.flow.tap({"card_id": ID, "choice": "reject"}).verdict, card_flow.REJECTED)
        self.assertIsNone(card_for_reply(self.under_reply(), REPLY))

    def test_real_command_row_not_returned(self):
        self.assertEqual(self.flow.create("command", "Run it", "run-7", HASH).verdict, card_flow.CREATED)
        self.assertIsNone(card_for_reply(self.under_reply(), REPLY))


if __name__ == "__main__":
    unittest.main()
