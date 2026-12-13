"""PHONEAPPROVE1B: phone buttons on a card only where phone_approve.decide allows them (K191),
and every card line the phone gets is the exact text egress_render passed (K201). Hermetic: fake ports."""

import inspect
import json
import unittest
from unittest import mock

from jarvis import egress_one, phone_approve, talk_tg_out
from jarvis import talk_tg_wire as wire
from jarvis.talk_redact import FIXED_LINE, redact
from tests.adversarial import HOSTILE_TEXT, each
from tests.test_talk_tg_out import S, Clock, ports, reply
from tests.test_talk_tg_wire import SECRET, no_socket

CID = "card-" + "0123456789abcdef" * 2
TITLE = "Haftalık plan"
HELD = talk_tg_out.HELD_LINE
CAP = wire.tb.REPLY_CAP
_UNSET = object()


def card(cls="plan", title=TITLE, secret=False):
    return {"card_id": CID, "card_class": cls, "title": title, "secret": secret}


def send(cards, *, resend=False, **kw):
    """The bodies sent for one reply "Cevap" carrying these cards."""
    log, client, _ = ports()
    port = lambda key: cards  # noqa: E731
    if resend:
        wire.step([reply(1, "Cevap")], log, client, Clock(), S, redact=redact, cards=lambda key: [])
        got = wire.resend("reply:r1", [reply(1, "Cevap")], log, client, Clock(), S, redact=redact, cards=port, **kw)
    else:
        got = wire.step([reply(1, "Cevap")], log, client, Clock(), S, redact=redact, cards=port, **kw)
    assert got.ok, got
    return [body for method, body in client.calls if method == "sendMessage"]


class PcOnlyTest(unittest.TestCase):
    def setUp(self):
        no_socket(self)

    def test_pc_only_kinds_get_the_pc_line_and_no_markup(self):
        def check(kind):
            body, = send([card(kind)], phone_approve_on=True)
            self.assertNotIn("reply_markup", body)
            self.assertEqual(body["text"], "Cevap\nOnay PC'de: " + TITLE)
        each(self, sorted(phone_approve.PC_ONLY), check)

    def test_unknown_card_class_gets_no_markup(self):
        def check(kind):
            body, = send([card(kind)], phone_approve_on=True)
            self.assertNotIn("reply_markup", body)
            self.assertTrue(body["text"].startswith("Cevap\nOnay PC'de: "), body["text"][:60])
        each(self, ["Plan", " plan", "plan ", "x", None, 5, b"plan", *HOSTILE_TEXT], check)

    def test_a_held_title_on_the_pc_line_is_the_bare_held_line(self):
        def check(title):
            for kind in ("task", "x", None, *sorted(phone_approve.PC_ONLY)):
                body, = send([card(kind, title=title)], phone_approve_on=True)
                self.assertEqual(body["text"], "Cevap\n" + HELD)
                self.assertNotIn("reply_markup", body)
        each(self, [SECRET, "anahtar " + SECRET, "password: hunter2", "x" * 9000], check)


class MaskedTest(unittest.TestCase):
    def setUp(self):
        no_socket(self)

    def test_masked_card_shows_the_masked_line_and_never_its_title(self):
        def check(flag):
            bodies = send([card(title="Gizli başlık " + TITLE, secret=flag)], phone_approve_on=True)
            self.assertEqual([b["text"] for b in bodies], [phone_approve.LINES["masked"]])
            dumped = json.dumps(bodies, ensure_ascii=False)
            self.assertNotIn("reply_markup", dumped)
            self.assertNotIn("Gizli", dumped)
            self.assertNotIn(TITLE, dumped)
        each(self, [True, 1, "x"], check)

    def test_a_secret_that_is_not_exactly_false_masks_the_card(self):
        missing = {k: v for k, v in card(title="Gizli başlık " + TITLE).items() if k != "secret"}

        def check(cards):
            for resend in (False, True):
                bodies = send(cards, resend=resend, phone_approve_on=True)
                dumped = json.dumps(bodies, ensure_ascii=False)
                self.assertEqual(bodies[-1]["text"], phone_approve.LINES["masked"])
                self.assertNotIn("reply_markup", dumped)
                self.assertNotIn("Gizli", dumped)
        odd = [None, 0, 0.0, "", "False", "false", "0", [], {}, b"", [False], (False,)]
        each(self, [[missing], [card("task", title="Görev"), missing]]
             + [[card(title="Gizli başlık " + TITLE, secret=flag)] for flag in odd], check)

    def test_held_line_is_the_masked_line(self):
        self.assertEqual(HELD, phone_approve.LINES["masked"])
        self.assertEqual(HELD, FIXED_LINE)


class ToggleTest(unittest.TestCase):
    def setUp(self):
        no_socket(self)

    def test_toggle_off_by_default_gives_no_markup_for_any_kind(self):
        kinds = sorted(phone_approve.PC_ONLY | phone_approve.PHONE_OK) + ["x"]

        def check(kind):
            for resend in (False, True):
                body = send([card(kind)], resend=resend)[-1]
                self.assertNotIn("reply_markup", body)
                self.assertEqual(body["text"], "Cevap\nOnay PC'de: " + TITLE)
        each(self, kinds, check)

    def test_a_toggle_that_is_not_exactly_true_is_off(self):
        def check(flag):
            body, = send([card()], phone_approve_on=flag)
            self.assertNotIn("reply_markup", body)
        each(self, [False, None, 1, "yes", "True", [True]], check)

    def test_toggle_on_unmasked_plan_with_clean_text_gets_markup(self):
        for resend in (False, True):
            body = send([card()], resend=resend, phone_approve_on=True)[-1]
            self.assertEqual(body["text"], "Cevap")
            self.assertEqual([b["callback_data"] for b in body["reply_markup"]["inline_keyboard"][0]],
                             [CID + ":a", CID + ":r"])

    def test_toggle_on_flagged_title_is_held_without_markup(self):
        def check(title):
            body, = send([card(title=title)], phone_approve_on=True)
            self.assertEqual(body["text"], "Cevap\n" + HELD)
            self.assertNotIn("reply_markup", body)
            self.assertNotIn(SECRET, json.dumps(body, ensure_ascii=False))
        each(self, [SECRET, "anahtar " + SECRET, "password: hunter2"], check)

    def test_an_over_cap_title_is_held_before_decide_sees_it(self):
        over = "x" * (CAP + 1)

        def check(kind):
            for resend in (False, True):
                for title in (over, over[:-1] + SECRET, "\u202e" * (CAP + 1)):
                    with mock.patch.object(phone_approve, "decide", wraps=phone_approve.decide) as spy:
                        body = send([card(kind, title=title)], resend=resend, phone_approve_on=True)[-1]
                    spy.assert_not_called()
                    self.assertEqual(body["text"], "Cevap\n" + HELD)
                    self.assertNotIn("reply_markup", body)
        each(self, ["plan", "task", "x", None, *sorted(phone_approve.PC_ONLY)], check)

    def test_a_title_at_the_cap_still_reaches_decide(self):
        with mock.patch.object(phone_approve, "decide", wraps=phone_approve.decide) as spy:
            send([card(title="x" * CAP)], phone_approve_on=True)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(len(spy.call_args.args[3]), CAP)

    def test_build_forwards_phone_approve_on_to_the_inner_build(self):
        def check(flag):
            with mock.patch.object(wire, "_build", return_value="built") as inner:
                kw = {} if flag is _UNSET else {"phone_approve_on": flag}
                self.assertEqual(wire.build("root", object(), **kw), "built")
            self.assertIs(inner.call_args.kwargs["phone_approve_on"], False if flag is _UNSET else flag)
        each(self, [_UNSET, True, False, None, 1, "True"], check)
        self.assertIs(inspect.signature(wire._build).parameters["phone_approve_on"].default, False)
        self.assertIs(inspect.signature(wire.build).parameters["phone_approve_on"].default, False)

    def test_a_title_that_is_not_text_gets_no_markup(self):
        def check(title):
            body, = send([card(title=title)], phone_approve_on=True)
            self.assertNotIn("reply_markup", body)
        each(self, [None, 5, b"x", ["x"]], check)


class EgressTest(unittest.TestCase):
    def setUp(self):
        no_socket(self)

    def test_every_card_line_is_exactly_a_text_egress_passed(self):
        seen, real = [], egress_one.egress_render

        def spy(text):
            seen.append(text)
            return real(text)

        with mock.patch.object(wire.egress_one, "egress_render", spy):
            body, = send([card("task", "Görev"), card("cap_over", "Tavan")])
        tail = body["text"].split("\n")[1:]
        self.assertEqual(tail, ["Onay PC'de: Görev", "Onay PC'de: Tavan"])
        self.assertEqual(seen, tail)

    def test_a_refusing_or_broken_egress_holds_the_line_and_the_buttons(self):
        def check(fake):
            with mock.patch.object(wire.egress_one, "egress_render", fake):
                body, = send([card(), card("task", "Görev")], phone_approve_on=True)
            self.assertEqual(body["text"], "Cevap\n" + HELD + "\n" + HELD)
            self.assertNotIn("reply_markup", body)

        def boom(text):
            raise RuntimeError(SECRET)
        each(self, [lambda t: egress_one.Refused("redaction_failed"), lambda t: None, boom], check)


if __name__ == "__main__":
    unittest.main()
