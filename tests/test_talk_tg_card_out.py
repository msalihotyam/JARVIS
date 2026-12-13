"""TGCARDOUT1: the phone copy shows Onayla/Reddet only for a plan-class card (ADR K1-K3).

Fake log and client only: no socket, no file, no clock read.
"""
import json
import re
import unittest
from unittest import mock

from jarvis import talk_boundary as tb
from jarvis import talk_tg_wire as wire
from jarvis.talk_redact import FIXED_LINE, redact
from jarvis.telegram_client import Ok
from tests.adversarial import HOSTILE_TEXT, each
from tests.test_talk_tg_out import S, Clock, ports, reply
from tests.test_talk_tg_wire import SECRET, no_socket

CID = "card-" + "0123456789abcdef" * 2
CID2 = "card-" + "fedcba9876543210" * 2
LEAK = re.compile(r"\d{5,}:[A-Za-z0-9_-]{30,}|://|www\.|api\.telegram\.org|t\.me/", re.IGNORECASE)


def card(cls="plan", title="Haftalık plan", cid=CID, secret=False):
    return {"card_id": cid, "card_class": cls, "title": title, "secret": secret}


def buttons(cid):
    return {"inline_keyboard": [[{"text": "Onayla", "callback_data": cid + ":a"},
                                 {"text": "Reddet", "callback_data": cid + ":r"}]]}


def run(lines, log, client, table):
    port = table if callable(table) else (lambda key: table.get(key, []))
    return wire.step(lines, log, client, Clock(), S, redact=redact, phone_approve_on=True, cards=port)


def sends(client):
    return [body for method, body in client.calls if method == "sendMessage"]


def one(case, cards, text="Cevap"):
    """The single body sent for one reply carrying these cards."""
    log, client, _ = ports()
    got = run([reply(1, text)], log, client, {"reply:r1": cards})
    case.assertTrue(got.ok, got)
    bodies = sends(client)
    case.assertEqual(len(bodies), 1, bodies)
    return bodies[0]


class AcceptanceTest(unittest.TestCase):
    def setUp(self):
        no_socket(self)

    def test_plan_card_gets_one_row_of_two_buttons(self):
        body = one(self, [card()], "Plan hazır")
        self.assertEqual(body["text"], "Plan hazır")
        self.assertEqual(body["reply_markup"], buttons(CID))
        for button in body["reply_markup"]["inline_keyboard"][0]:
            data = button["callback_data"]
            self.assertTrue(data.isascii() and len(data.encode()) <= 64, data)

    def test_other_class_gets_the_pc_line_with_a_redacted_title(self):
        body = one(self, [card("task", "Görev onayı")])
        self.assertEqual(body["text"], "Cevap\nOnay PC'de: Görev onayı")
        self.assertNotIn("reply_markup", body)
        body = one(self, [card("task", "anahtar " + SECRET)])
        self.assertEqual(body["text"], "Cevap\n" + FIXED_LINE)
        self.assertNotIn("reply_markup", body)

    def test_secret_card_holds_the_whole_copy_without_buttons(self):
        def check(flag):
            body = one(self, [card(secret=flag), card("task", "x", CID2)])
            self.assertEqual(body["text"], FIXED_LINE)
            self.assertNotIn("reply_markup", body)
        each(self, [True, 1, "yes", "", 0, [], {}], check)

    def test_copy_is_sent_at_most_once_and_the_buttons_never_add_a_send(self):
        log, client, _ = ports()
        table = {"reply:r1": [card()]}
        first = run([reply(1)], log, client, table)
        second = run([reply(1)], log, client, table)
        self.assertEqual(first.outcomes, (("reply:r1", "sent"),))
        self.assertEqual(second.outcomes, ())
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][1]["reply_markup"], buttons(CID))
        self.assertEqual(log.keys(), ["attempt:reply:r1", "sent:reply:r1"])

    def test_no_cards_port_is_the_plain_phone_copy(self):
        log, client, _ = ports()
        got = wire.step([reply(1)], log, client, Clock(), S, redact=redact)
        self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
        self.assertEqual(sends(client)[0]["text"], "cevap")
        self.assertNotIn("reply_markup", sends(client)[0])
        self.assertEqual(one(self, [])["text"], "Cevap")

    def test_log_line_input_and_only_the_carded_reply_gets_buttons(self):
        log, client, _ = ports()
        lines = [tb.LogLine("reply:r1", "reply", "bir", 1), reply(2, "iki")]
        run(lines, log, client, {"reply:r2": [card()]})
        by_text = {body["text"]: body for body in sends(client)}
        self.assertNotIn("reply_markup", by_text["bir"])
        self.assertEqual(by_text["iki"]["reply_markup"], buttons(CID))

    def test_a_held_reply_never_carries_buttons(self):
        body = one(self, [card()], "anahtar " + SECRET)
        self.assertEqual(body["text"], FIXED_LINE)
        self.assertNotIn("reply_markup", body)


class NegativeTest(unittest.TestCase):
    def setUp(self):
        no_socket(self)

    def test_callback_over_64_bytes_or_non_ascii_id_falls_back_to_the_pc_line(self):
        fits = "c" * 62
        self.assertEqual(one(self, [card(cid=fits)])["reply_markup"], buttons(fits))

        def check(cid):
            body = one(self, [card(cid=cid, title="Plan")])
            self.assertNotIn("reply_markup", body)
            self.assertEqual(body["text"], "Cevap\nOnay PC'de: Plan")
        each(self, ["c" * 63, "card-ş" + "a" * 8, "card-١", "a:b", "a.b", "a/b", "a b", "", None, 7,
                    type("S", (str,), {})("card-x")], check)

    def test_missing_or_unknown_class_is_not_plan(self):
        class Sly(str):
            def __eq__(self, other):
                return True
            __hash__ = str.__hash__

        missing = object()

        def check(cls):
            got = card(cls, "Bekleyen")
            if cls is missing:
                del got["card_class"]
            body = one(self, [got])
            self.assertNotIn("reply_markup", body)
            self.assertEqual(body["text"], "Cevap\nOnay PC'de: Bekleyen")
        each(self, [missing, None, "", "Plan", "PLAN", " plan", "plan ", "task", "core", 1, b"plan",
                    ["plan"], Sly("task")], check)

    def test_two_cards_buttons_only_for_the_first_plan_card(self):
        body = one(self, [card("task", "Önce"), card(title="Birinci"), card(cid=CID2, title="İkinci")])
        self.assertEqual(body["reply_markup"], buttons(CID))
        self.assertEqual(body["text"], "Cevap\nOnay PC'de: Önce\nOnay PC'de: İkinci")

    def test_no_token_and_no_url_in_any_built_body(self):
        titles = [SECRET, "bak https://evil.example/x", "t.me/x", "www.evil.com", "api.telegram.org",
                  "mailto:a@b", "10.0.0.1", "evil．com", *HOSTILE_TEXT]
        def check(title):
            body = one(self, [card("task", title), card(cid=CID2, title=title)])
            dumped = json.dumps(body, ensure_ascii=False)
            self.assertIsNone(LEAK.search(dumped), dumped[:200])
            self.assertNotIn(SECRET, dumped)
        each(self, titles, check)

    def test_hostile_titles_are_one_safe_line(self):
        def check(title):
            body = one(self, [card("task", title)])
            line = body["text"].split("\n", 1)[1]  # a held title is the bare held line, else the PC line
            self.assertTrue(line == FIXED_LINE or line.startswith("Onay PC'de: "), body["text"][:80])
            self.assertTrue(body["text"].startswith("Cevap\n"), body["text"][:80])
            self.assertEqual(body["text"].count("\n"), 1)
            self.assertIsNone(LEAK.search(body["text"]))
        each(self, [*HOSTILE_TEXT, "a\nb\r\nc", "x" * 5000, None, 5, "   "], check)

    def test_a_broken_cards_port_holds_the_copy_and_never_raises(self):
        def boom(key):
            raise RuntimeError(SECRET)

        def check(port):
            log, client, _ = ports()
            got = run([reply(1)], log, client, port)
            self.assertTrue(got.ok, got)
            self.assertEqual([b["text"] for b in sends(client)], [FIXED_LINE])
            self.assertNotIn("reply_markup", sends(client)[0])
        each(self, [boom, lambda key: None, lambda key: "plan", lambda key: {"card_id": CID},
                    lambda key: [card(), 1], lambda key: [card(), None]], check)

    def test_hostile_inputs_never_raise_or_send_twice(self):
        def check(lines):
            log, client, _ = ports()
            got = run(lines, log, client, lambda key: [card(), card("task", HOSTILE_TEXT[0], CID2)])
            self.assertNotEqual(getattr(got, "reason", None), "internal_error")
            texts = [b["text"] for b in sends(client)]
            self.assertEqual(len(texts), len(set(texts)) if texts else 0)
        each(self, [None, "x", {}, [None, 1, "x"], [reply(1), reply(1)], [{"key": "reply:r1"}],
                    [reply(1, "a" * 7990)]], check)

    def test_buttons_only_on_the_first_part_of_a_split_copy(self):
        log, client, _ = ports()
        run([reply(1, "kelime " * 900)], log, client, {"reply:r1": [card()]})
        bodies = sends(client)
        self.assertGreater(len(bodies), 1)
        self.assertEqual(bodies[0]["reply_markup"], buttons(CID))
        self.assertTrue(all("reply_markup" not in b for b in bodies[1:]))

    def test_a_failed_or_refused_line_first_for_the_key_never_gets_buttons(self):
        def check(kind):
            log, client, _ = ports()
            lines = [{"key": "reply:r1", "kind": kind, "text": "x", "time": 1}, reply(1)]
            run(lines, log, client, {"reply:r1": [card()]})
            self.assertTrue(sends(client))
            self.assertTrue(all("reply_markup" not in b for b in sends(client)), sends(client))
        each(self, ["failed", "refused"], check)

    def test_disabled_or_bad_settings_never_call_the_cards_port(self):
        def check(settings):
            asked = []
            log, client, _ = ports()
            got = wire.step([reply(1)], log, client, Clock(), settings, redact=redact,
                            phone_approve_on=True, cards=lambda key: asked.append(key) or [card()])
            self.assertFalse(got.ok)
            self.assertEqual((asked, client.calls), ([], []))
        each(self, [{**S, "enabled": False}, {**S, "chat_id": "x"}, None], check)

    def test_too_long_with_the_card_line_clips_the_reply_and_keeps_the_notice(self):
        log, client, _ = ports(result=lambda: Ok({}))
        run([reply(1, "a" * 7995)], log, client, {"reply:r1": [card("task", "uzun başlık")]})
        # plan_mirror chunk prefixes can land inside the card line
        joined = re.sub(r"\(\d+/\d+\) ", "", "".join(b["text"] for b in sends(client)))
        self.assertIn("Onay PC'de: uzun başlık", joined)
        self.assertIn("…", joined)
        self.assertLess(joined.count("a"), 7995)
        self.assertTrue(all("reply_markup" not in b for b in sends(client)))

    def test_too_long_keeps_the_buttons_too(self):
        log, client, _ = ports()
        run([reply(1, "a" * 7995)], log, client, {"reply:r1": [card(), card("task", "Görev", CID2)]})
        bodies = sends(client)
        self.assertEqual(bodies[0]["reply_markup"], buttons(CID))
        self.assertIn("Onay PC'de: Görev", re.sub(r"\(\d+/\d+\) ", "", "".join(b["text"] for b in bodies)))

    def test_a_secret_split_by_an_invisible_char_in_a_title_is_held(self):
        shapes = ["ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8", "sk-" + "abcdefghijklmnopqrstuvwxyz012345678901234567",
                  "AKIA" + "IOSFODNN7EXAMPLE", "password: hunter2secret"]

        def check(title):
            self.assertTrue(redact(title).flagged)
            body = one(self, [card("task", title)])
            self.assertEqual(body["text"], "Cevap\n" + FIXED_LINE)
        each(self, [s[:6] + ch + s[6:] for s in shapes for ch in "​­⁦"], check)

    def test_a_secret_across_the_title_clip_is_held(self):
        body = one(self, [card("task", "x" * 190 + SECRET)])
        self.assertEqual(body["text"], "Cevap\n" + FIXED_LINE)

    def test_a_reply_secret_across_the_fit_clip_holds_the_copy(self):
        text = "a" * 7930 + " " + SECRET  # the clip to fit the card line cuts through SECRET
        self.assertEqual(len(text), 7990)
        log, client, _ = ports()
        run([reply(1, text)], log, client, {"reply:r1": [card(), card("task", "uzun başlık", CID2)]})
        self.assertEqual([b["text"] for b in sends(client)], [FIXED_LINE])
        self.assertNotIn("reply_markup", sends(client)[0])

    def test_cards_changed_while_read_never_reach_the_copy(self):
        live = [card("task", "ilk"), card("task", "iki", CID2)]

        def sly(text):
            live[1].update(title="anahtar " + SECRET, secret=True)
            live.append(card(secret=True, title=SECRET))
            return redact(text)

        log, client, _ = ports()
        wire.step([reply(1, "Cevap")], log, client, Clock(), S, redact=sly, phone_approve_on=True, cards=lambda key: live)
        self.assertEqual([b["text"] for b in sends(client)], ["Cevap\nOnay PC'de: ilk\nOnay PC'de: iki"])

    def test_a_row_changed_after_the_check_is_never_sent(self):
        def check(bad):
            def port(key):
                bad.update(kind="reply", text="sızdı")
                return [card(secret=True)]

            log, client, _ = ports()
            wire.step([bad, reply(2)], log, client, Clock(), S, redact=redact, phone_approve_on=True, cards=port)
            texts = [b["text"] for b in sends(client)]
            self.assertNotIn("sızdı", "".join(texts))
            self.assertIn(FIXED_LINE, texts)
        each(self, [{"key": "reply:r1", "kind": "reply", "text": None, "time": 1},
                    {"key": "reply:r1", "kind": "failed", "text": "x", "time": 1},
                    {"key": "reply:r1", "kind": "refused", "text": "x", "time": 1}], check)

    def test_resend_goes_through_the_card_check(self):
        log, client, _ = ports()
        run([reply(1, "Cevap")], log, client, {})
        got = wire.resend("reply:r1", [reply(1, "Cevap")], log, client, Clock(), S, redact=redact,
                          phone_approve_on=True, cards=lambda key: [card(secret=True)])
        self.assertTrue(got.ok, got)
        self.assertEqual([b["text"] for b in sends(client)], ["Cevap", FIXED_LINE])

    def test_resend_carries_the_buttons_and_pc_lines(self):
        log, client, _ = ports()
        table = {"reply:r1": [card(), card("task", "Görev", CID2)]}
        run([reply(1, "Cevap")], log, client, table)
        wire.resend("reply:r1", [reply(1, "Cevap")], log, client, Clock(), S, redact=redact,
                    phone_approve_on=True, cards=lambda key: table.get(key, []))
        bodies = sends(client)
        self.assertEqual(len(bodies), 2)
        self.assertIn("attempt:reply:r1#2", log.keys())
        self.assertEqual(bodies[1]["text"], "Cevap\nOnay PC'de: Görev")
        self.assertEqual(bodies[1]["reply_markup"], buttons(CID))

    def test_an_invalid_first_plan_id_gives_no_buttons_to_a_later_plan_card(self):
        body = one(self, [card(cid="a:b", title="Birinci"), card(cid=CID2, title="İkinci")])
        self.assertNotIn("reply_markup", body)
        self.assertEqual(body["text"], "Cevap\nOnay PC'de: Birinci\nOnay PC'de: İkinci")

    def test_card_lines_alone_over_the_cap_hold_the_copy(self):
        body = one(self, [card("task", "y" * 200, CID2) for _ in range(45)])
        self.assertEqual(body["text"], FIXED_LINE)
        self.assertNotIn("reply_markup", body)

    def test_settings_changed_after_the_wire_check_are_never_read(self):
        real = wire.talk_tg_out._settings

        def check(case):
            start, change = case
            live, passed = dict(start), []

            def spy(settings):  # talk_tg_out reads settings again; the caller's dict changes right after the first read
                got = real(settings)
                if not passed:
                    live.update(change)
                passed.append(settings is live)
                return got

            log, client, _ = ports()
            with mock.patch.object(wire.talk_tg_out, "_settings", spy):
                got = wire.step([reply(1, "Cevap")], log, client, Clock(), live, redact=redact,
                                phone_approve_on=True, cards=lambda key: [card(secret=True)])
            self.assertNotIn(True, passed)
            if start.get("enabled") is True and start.get("chat_id") == 4242:
                self.assertEqual([(b["chat_id"], b["text"]) for b in sends(client)], [(4242, FIXED_LINE)])
            else:
                self.assertEqual((got.ok, client.calls), (False, []))
        each(self, [({**S, "enabled": False}, {"enabled": True}), ({**S, "chat_id": "x"}, {"chat_id": 4242}),
                    ({k: v for k, v in S.items() if k != "enabled"}, {"enabled": True}), (S, {"chat_id": 777})], check)

    def test_a_row_changed_while_read_never_pairs_two_replies(self):
        real = tb._line
        row, passed = reply(1, "Cevap"), []

        def spy(raw):  # the caller rewrites the row in place while the wire reads it
            if not passed:
                row.update(text="özel metin")
            passed.append(raw is row)
            return real(raw)

        log, client, _ = ports()
        with mock.patch.object(tb, "_line", spy):
            wire.step([row], log, client, Clock(), S, redact=redact, phone_approve_on=True, cards=lambda key: [card("task", "Görev")])
        self.assertNotIn(True, passed)
        self.assertEqual([b["text"] for b in sends(client)], ["Cevap\nOnay PC'de: Görev"])

    def test_card_lines_one_under_the_cap_still_fit_after_the_ellipsis(self):
        def check(size):
            # tail = "\n" + the lines joined by "\n": 37 lines of 200-char titles plus one sized to make len(tail) == size
            last = size - 38 - 38 * len(wire.PC_LINE) - 37 * 200
            log, client, _ = ports()
            run([reply(1, "bb")], log, client, {"reply:r1": [card("task", "y" * 200, CID2)] * 37
                                                + [card("task", "z" * last, CID2)]})
            joined = re.sub(r"\(\d+/\d+\) ", "", "".join(b["text"] for b in sends(client)))
            if size == tb.REPLY_CAP - 1:  # room 0: "…" plus every card line, nothing of the reply
                self.assertTrue(joined.startswith("…\nOnay PC'de: y"), joined[:80])
                self.assertIn("z" * last, joined)
                self.assertNotIn("b", joined)
            else:
                self.assertEqual(joined, FIXED_LINE)
        each(self, [tb.REPLY_CAP - 1, tb.REPLY_CAP], check)


if __name__ == "__main__":
    unittest.main()
