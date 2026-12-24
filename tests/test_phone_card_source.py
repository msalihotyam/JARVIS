"""PHONECARDSRC1: from a reply to the one card shown under it. Rows in memory only."""

import unittest
from itertools import permutations
from types import SimpleNamespace

from jarvis import card_flow, talk_redact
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


def look(rows, key, redact=talk_redact.redact):
    """With the real filter unless a test names another one."""
    return card_for_reply(rows, key, redact)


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
SECRET = PhoneCard(ID, "plan", "", True)

# Made-up keys, put together here so no scanner takes this file for a leak.
KEYS = {
    "aws": "AKIA" + "Q7RT" * 4,
    "google": "AIza" + "Sy4bC7d" * 5,
    "github": "ghp_" + "a1B2c3" * 6,
    "openai": "sk-" + "a1b2c3d4" * 4,
    "telegram": "1234567890:" + "AAb3cD5" * 5,
}


class NegativeTests(unittest.TestCase):
    def none(self, *rows, key=REPLY):
        self.assertIsNone(look(list(rows), key))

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

    def test_second_pending_card_with_other_reply_gives_none(self):
        here, there = row(), row(reply_to="reply-2")
        for rows in ([here, there], [there, here], [here, there, here]):
            for key in (REPLY, "reply-2"):  # the same card, open under two replies: neither can answer it
                with self.subTest(order=[r["reply_to"] for r in rows], key=key):
                    self.none(*rows, key=key)
        # A second card, open here and under another reply, hides the first one in every order.
        trio = {"A": row(), "B": row(card_id=OTHER_ID), "B2": row(card_id=OTHER_ID, reply_to="reply-2")}
        for order in permutations(trio):
            with self.subTest(order=order):
                self.none(*[trio[name] for name in order])

    def test_neg_second_card_with_any_other_reply_value_gives_none(self):
        bare = without("reply_to")
        bare["card_id"] = OTHER_ID
        there = [row(card_id=OTHER_ID, reply_to=value)
                 for value in (None, "", 1, True, [], _Str(REPLY), REPLY.upper(), REPLY + " ", _Hostile())]
        for other in (bare, *there):
            with self.subTest(reply_to=type(other.get("reply_to")).__name__):
                self.none(row(), row(card_id=OTHER_ID), other)
                self.none(other, row(card_id=OTHER_ID), row())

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
                self.assertEqual(look([row(secret=secret)], REPLY), PhoneCard(ID, "plan", "", True))
        self.assertEqual(look([without("secret")], REPLY), PhoneCard(ID, "plan", "", True))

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
                self.assertIsNone(look(rows, REPLY))


class KeyInTitleTests(unittest.TestCase):
    """The filter sees the whole original body, so no part of a key gets into the title."""

    def secret(self, body, redact=talk_redact.redact):
        self.assertEqual(look([row(text=shown(body=body))], REPLY, redact), SECRET)

    def test_neg_whole_key_gives_secret_card(self):
        for name, key in KEYS.items():
            with self.subTest(key=name):
                self.secret("Use " + key + " now")

    def test_neg_key_across_the_cut_gives_secret_card(self):
        for name, key in KEYS.items():
            for inside in (1, 5, len(key) // 2, len(key) - 1):  # characters of the key before the cut
                with self.subTest(key=name, inside=inside):
                    self.secret("x" * (TITLE_MAX - 2 - inside) + " " + key)

    def test_neg_break_inside_key_gives_secret_card(self):
        breaks = ("\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029",
                  "\t", "\x00", "\x07", "\x1f", "\x7f", "\u200b", "\u200d", "\u202e", "\u2060", "\ufeff", "\u00ad")
        for name, key in KEYS.items():
            for mark in breaks:
                for at in (2, len(key) // 2, len(key) - 2):
                    with self.subTest(key=name, mark=ascii(mark), at=at):
                        self.secret(key[:at] + mark + key[at:])

    def test_neg_key_below_the_title_line_gives_secret_card(self):
        self.secret("Three slices\n\nUse " + KEYS["aws"])

    def test_neg_failed_filter_gives_secret_card(self):
        def broken(_):
            raise RuntimeError("private")

        answers = [None, "Three slices", talk_redact.Refusal("redaction_failed")]
        answers += [SimpleNamespace(text="Three slices", flagged=flag) for flag in (True, None, 0, "")]
        for redact in (None, "redact", broken, *[lambda _, got=got: got for got in answers]):
            with self.subTest(redact=repr(redact)[:80]):
                self.secret("Three slices", redact)

    def test_filter_gets_the_original_body_once(self):
        seen = []

        def redact(text):
            seen.append(text)
            return talk_redact.redact(text)

        body = "\n A\tb\u202e c \r\n" + "x" * 200 + "\u2028end"
        self.assertEqual(look([row(text=shown(body=body))], REPLY, redact).title, "A b c")
        self.assertEqual(seen, [body])


class CardTests(unittest.TestCase):
    def test_pending_plan_card_returned(self):
        self.assertEqual(look([row()], REPLY), OPEN)
        self.assertEqual(look((row(reply_to=12),), 12), OPEN)

    def test_repeated_row_is_one_card(self):
        self.assertEqual(look([row(), row()], REPLY), OPEN)

    def test_closed_card_and_other_replies_do_not_hide_the_open_one(self):
        rows = [row(card_id=OTHER_ID), row(card_id=OTHER_ID, state="REJECTED"),
                row(card_id="card-" + "3" * 32, reply_to="reply-2"), row()]
        self.assertEqual(look(rows, REPLY), OPEN)

    def test_closed_second_card_under_two_replies_does_not_hide_the_open_one(self):
        second = [row(card_id=OTHER_ID), row(card_id=OTHER_ID, reply_to="reply-2")]
        for reply in (REPLY, "reply-2", None):  # the closing row counts wherever it stands
            closing = row(card_id=OTHER_ID, reply_to=reply, state="REJECTED")
            with self.subTest(reply=reply):
                self.assertEqual(look([row(), *second, closing], REPLY), OPEN)
                self.assertEqual(look([closing, *second, row()], REPLY), OPEN)

    def test_bad_row_does_not_stop_the_pass(self):
        bad = [None, 7, "x", [], _Dict(row()), {}, row(card_id=[]), row(kind="message", state="APPROVED")]
        self.assertEqual(look([*bad, row()], REPLY), OPEN)

    def test_title_is_one_clean_short_line(self):
        for body, title in (("\n  \n A\tb\u202e c \nsecond", "A b c"), ("x" * TITLE_MAX, "x" * TITLE_MAX),
                            ("x" * (TITLE_MAX + 1), "x" * (TITLE_MAX - 1) + "…")):
            with self.subTest(title=title):
                self.assertEqual(look([row(text=shown(body=body))], REPLY).title, title)

    def test_input_rows_unchanged(self):
        rows = [row(), row(card_id=OTHER_ID, state="REJECTED")]
        before = [dict(r) for r in rows]
        look(rows, REPLY)
        self.assertEqual(rows, before)


class CardFlowRowTests(unittest.TestCase):
    """The rows come from the real card_flow; store and card layer are stand-ins."""

    def setUp(self):
        self.rows = []
        api = SimpleNamespace(CREATED="created", APPROVED="approved", REJECTED="REJECTED", PENDING="PENDING",
                              Tap=lambda *a: a)
        store = SimpleNamespace(
            create=lambda *a: SimpleNamespace(verdict="created", card=SimpleNamespace(card_id=ID)),
            resolve=lambda tap: SimpleNamespace(verdict="REJECTED", reason=""))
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
        self.assertEqual(look(self.under_reply(), REPLY), OPEN)
        self.assertIsNone(look(self.rows, REPLY))  # as written today: no reply key
        self.assertEqual(self.flow.tap({"card_id": ID, "choice": "reject"}).verdict, card_flow.REJECTED)
        self.assertIsNone(look(self.under_reply(), REPLY))

    def test_real_command_row_not_returned(self):
        self.assertEqual(self.flow.create("command", "Run it", "run-7", HASH).verdict, card_flow.CREATED)
        self.assertIsNone(look(self.under_reply(), REPLY))


if __name__ == "__main__":
    unittest.main()
