"""TGCARDOUT1: the phone copy shows Onayla/Reddet only for a plan-class card (ADR K1-K3).

Fake log and client only: no socket, no file, no clock read.
"""
import json
import re
import unittest
from unittest import mock

from jarvis import job_sources
from jarvis import talk_boundary as tb
from jarvis import talk_tg_out
from jarvis import talk_tg_wire as wire
from jarvis.talk_redact import FIXED_LINE, redact
from jarvis.telegram_client import Failed, Ok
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


def row(kind="plan", text="Haftalık plan", cid=CID, **over):
    """One card row as the card starts keep it: WorkStarts.card_rows()."""
    return {"kind": "approval_card", "card_id": cid, "state": "PENDING", "reply_to": "reply:r1", "secret": False,
            "text": f"{kind} S1\n{'a' * 64}\n\n{text}", **over}


class LiveStepTest(unittest.TestCase):
    """PHONETOGGLE1: the live send (talk_tg_out.step) with the cards port that service_host hands it."""

    def setUp(self):
        no_socket(self)

    def sent(self, rows, on=True, line=None, **port):
        """Every request of one step, with the port of these rows (or the given one)."""
        log, client, _ = ports()
        port = port or {"cards": wire.phone_cards(rows if callable(rows) else lambda: rows, on)}
        got = talk_tg_out.step([line or reply(1, "Cevap")], log, client, Clock(), S, redact=redact, **port)
        self.assertTrue(got.ok, got)
        return client.calls

    def plain(self, line=None):
        return self.sent([], line=line, cards=None)

    def after_the_reply(self, *args, **kwargs):
        """What a step sends after the reply itself; the reply must be the plain one."""
        calls, plain = self.sent(*args, **kwargs), self.plain(kwargs.get("line"))
        self.assertEqual(calls[:len(plain)], plain)
        return [body for _method, body in calls[len(plain):]]

    def test_toggle_off_sends_no_buttons(self):
        def boom():
            raise RuntimeError("x")
        for on in (False, None, 1, "True", lambda: False, lambda: 1, lambda: None, boom):
            with self.subTest(on=on):
                self.assertEqual(self.sent([row()], on), self.plain())

    def test_neg_off_path_requests_identical(self):
        asked = []

        def rows():
            asked.append(1)
            return [row()]
        for line in (reply(1, "Cevap"), reply(1, "uzun " * 3000), reply(1, "a", "note"), reply(1, "x " + SECRET)):
            with self.subTest(line=line["text"][:20]):
                self.assertEqual(self.sent(rows, False, line), self.plain(line))
        self.assertEqual(asked, [])  # off: the cards are not even read

    def test_command_card_has_no_phone_button(self):
        for kind in ("command", "action_approval", "job_gate", "promotion", "allowlist", "task"):
            with self.subTest(kind=kind):
                self.assertEqual(self.sent([row(kind)]), self.plain())

    def test_neg_card_source_error_sends_plain_text(self):
        def boom(*_a):
            raise RuntimeError("x")
        for rows in (boom, lambda: None, lambda: 5, lambda: [None, 3]):
            with self.subTest(rows=rows):
                self.assertEqual(self.sent(rows), self.plain())
        self.assertEqual(self.sent([], cards=boom), self.plain())  # the port itself raises

    def test_neg_a_port_answer_that_is_no_dict_sends_plain_text(self):
        for odd in ("x", 1, True, buttons(CID), (), ((CID, "Plan", buttons(CID)),), ["x"], [None], [()],
                    [(CID, "Plan")], [[CID, "Plan", buttons(CID)]], [(5, "Plan", buttons(CID))],
                    [(CID, None, buttons(CID))], [(CID, "Plan", [buttons(CID)])], [(CID, "Plan", None)]):
            with self.subTest(odd=odd):
                self.assertEqual(self.sent([], cards=lambda o=odd: o), self.plain())
        # an odd one does not take the good one with it
        got = self.after_the_reply([], cards=lambda: [None, (CID, "Plan", buttons(CID))])
        self.assertEqual([b["text"] for b in got], ["Plan"])

    def test_neg_secret_closed_doubled_or_foreign_card_has_no_button(self):
        for name, rows in (("secret", [row(secret=True)]), ("secret text", [row(text="anahtar " + SECRET)]),
                           ("secret below the title", [row(text="Plan\nİş boyu: " + SECRET)]),
                           ("link below the title", [row(text="Plan\nhttps://example.com/x")]),
                           ("approved", [row(state="APPROVED")]), ("closed later", [row(), row(state="REJECTED")]),
                           ("two texts of one id", [row(), row(text="Başka plan")]), ("bad id", [row(cid="card-1")])):
            with self.subTest(name=name):
                self.assertEqual(self.sent(rows), self.plain())

    def test_each_open_card_is_a_message_of_its_own_whatever_reply_it_opened_under(self):
        rows = [row(), row(cid=CID2, text="Başka plan", reply_to="reply:r7")]
        got = self.after_the_reply(rows)
        self.assertEqual([(b["text"], b["reply_markup"]) for b in got],
                         [("Haftalık plan", buttons(CID)), ("Başka plan", buttons(CID2))])

    def test_neg_the_requests_of_a_reply_never_carry_buttons(self):
        for line in (reply(1, "Cevap"), reply(1, "uzun " * 1500), reply(1, "anahtar " + SECRET),
                     reply(1, "Not", "note"), reply(1, "", "failed")):
            with self.subTest(kind=line["kind"], text=line["text"][:8]):
                got = self.after_the_reply([row()], line=line)  # compares the reply with the plain one
                self.assertEqual([b["reply_markup"] for b in got], [buttons(CID)])
                self.assertFalse([b for _m, b in self.plain(line) if "reply_markup" in b])

    def test_neg_a_card_text_the_copy_would_hold_or_split_sends_nothing(self):
        for name, text in (("secret", "anahtar " + SECRET), ("empty", ""), ("blank", "  \n"),
                           ("too long", "uzun " * 3000)):
            with self.subTest(name=name):
                port = [(CID, text, buttons(CID))]
                self.assertEqual(self.sent([], cards=lambda p=port: p), self.plain())

    def test_neg_a_title_that_shows_a_key_only_once_cleaned_has_no_button_and_no_title(self):
        text = "Plan Bearer\u200babcdefghijkl"  # the filter passes it; cleaned, it is a key
        self.assertIs(redact(text).flagged, False)
        for shown in (text, "Plan\n" + text):
            with self.subTest(shown=shown):
                rows = [row(text=shown)]
                self.assertEqual(self.sent(rows), self.plain())
                self.assertIsNone(wire.phone_title(lambda r=rows: r, CID))

    def test_plan_card_message_holds_its_title_its_size_and_the_buttons(self):
        body, = self.after_the_reply([row(text="Haftalık plan\nİş boyu: Orta")], lambda: True)
        self.assertEqual(body["text"], "Haftalık plan\nİş boyu: Orta")
        self.assertEqual(body["reply_markup"], buttons(CID))
        self.assertNotIn("a" * 64, body["text"])  # the technical head of the PC card stays on the PC

    def test_a_card_opened_after_its_reply_went_out_is_sent_once(self):
        log, client, _ = ports()
        lines, rows = [reply(1, "Cevap")], []

        def step(book):
            got = talk_tg_out.step(lines, book, client, Clock(), S, redact=redact,
                                   cards=wire.phone_cards(lambda: rows, True))
            self.assertTrue(got.ok, got)
            return got.outcomes
        self.assertEqual(step(log), (("reply:r1", "sent"),))
        rows.append(row())
        self.assertEqual(step(log), (("card:" + CID, "sent"),))
        again = type(log)()  # a restart: a new book over the same stored lines
        again.lines = json.loads(json.dumps(log.lines))
        for book in (log, log, again, again):
            self.assertEqual(step(book), ())
        self.assertEqual([b["text"] for b in sends(client)], ["Cevap", "Haftalık plan"])
        self.assertEqual(log.keys()[2:], ["attempt:card:" + CID, "sent:card:" + CID])
        self.assertNotIn("Haftalık", json.dumps(log.lines, ensure_ascii=False))  # no private text in the book

    def test_neg_no_attempt_record_no_card_message(self):
        for fault in ("raises", "failed", "unknown", "exists"):
            with self.subTest(fault=fault):
                log, client, _ = ports(fault=lambda key, f=fault: f if key == "attempt:card:" + CID else None)
                talk_tg_out.step([reply(1, "Cevap")], log, client, Clock(), S, redact=redact,
                                 cards=wire.phone_cards(lambda: [row()], True))
                self.assertEqual([b["text"] for b in sends(client)], ["Cevap"])

    def test_neg_a_failed_card_message_is_not_sent_again_and_a_resent_reply_has_no_buttons(self):
        results = iter([Failed("http_status"), Failed("timeout"), Ok({})])
        log, client, _ = ports(lambda: next(results))
        lines, port = [reply(1, "Cevap")], {"cards": wire.phone_cards(lambda: [row()], True)}
        talk_tg_out.step(lines, log, client, Clock(), S, redact=redact, **port)
        talk_tg_out.step(lines, log, client, Clock(), S, redact=redact, **port)
        talk_tg_out.resend("reply:r1", lines, log, client, Clock(), S, redact=redact)
        self.assertEqual([(b["text"], b.get("reply_markup")) for b in sends(client)],
                         [("Cevap", None), ("Haftalık plan", buttons(CID)), ("Cevap", None)])

    def test_neg_a_switch_off_before_the_first_send_sends_nothing(self):
        record = "attempt:card:" + CID
        for wait, later in (("rows 1", True), ("rows 2", True), ("rows 3", False), ("record", False)):
            with self.subTest(wait=wait):
                on, reads = [True], []

                def rows(on=on, reads=reads, wait=wait):
                    reads.append(1)
                    if wait == f"rows {len(reads)}":
                        on[0] = False
                    return [row()]

                def fault(key, on=on, wait=wait):
                    if wait == "record" and key == record:
                        on[0] = False
                log, client, _ = ports(fault=fault)

                def step(log=log, client=client, rows=rows, on=on):
                    talk_tg_out.step([reply(1, "Cevap")], log, client, Clock(), S, redact=redact,
                                     cards=wire.phone_cards(rows, lambda: on[0]))
                step()
                self.assertIs(on[0], False)  # the wait was reached
                self.assertEqual([b["text"] for b in sends(client)], ["Cevap"])
                self.assertEqual(record in log.keys(), not later)  # no record: it can still go out
                on[0] = True
                step()
                self.assertEqual([b["text"] for b in sends(client)], ["Cevap", *["Haftalık plan"] * later])

    def test_neg_a_card_text_the_copy_would_change_sends_nothing(self):
        """A line the copy replaces (TGLINKMARK1, a chart): he would approve what he cannot read."""
        for name, text in (("link line", "Plan\nhttps://example.com/x"), ("file name", "Plan\na.py düzelt"),
                           ("chart", "Plan\n```chart\n{}\n```")):
            with self.subTest(name=name):
                port = [(CID, text, buttons(CID))]
                self.assertEqual(self.sent([], cards=lambda p=port: p), self.plain())

    def test_the_card_lines_go_out_as_the_card_holds_them(self):
        """F7: blank lines, double spaces and tabs of the card are the phone's text too."""
        text = "Haftalık plan\nİş boyu: Orta\n\n1.  ilk  adım\n\n\tikinci adım"
        body, = self.after_the_reply([row(text=text)], lambda: True)
        self.assertEqual(body["text"], text)
        self.assertEqual(wire.card_text(text), text)

    def test_a_card_text_is_made_once_in_the_form_that_may_leave(self):
        """F7: a plan that names a.py gets its phone card, with the very text the card holds."""
        made = wire.card_text("Plan\n\na.py  düzelt")
        self.assertEqual(made, "Plan\n\na (.py)  düzelt")
        self.assertEqual(wire.card_text(made), made)
        body, = self.after_the_reply([row(text=made)], lambda: True)
        self.assertEqual((body["text"], body["reply_markup"]), (made, buttons(CID)))

    def test_neg_a_text_that_cannot_leave_whole_stays_as_it_is_and_has_no_phone_card(self):
        for name, text in (("link line", "Plan\nhttps://example.com/x"), ("secret", "anahtar " + SECRET),
                           ("too long", "uzun " * 3000), ("empty", "")):
            with self.subTest(name=name):
                self.assertEqual(wire.card_text(text), text)
                self.assertIsNone(talk_tg_out.card_text(text, redact))
                self.assertEqual(self.sent([row(text=text)]), self.plain())
        for odd in (None, 7, b"Plan", ["Plan"]):
            self.assertIs(wire.card_text(odd), odd)
            self.assertIsNone(talk_tg_out.card_text(odd, redact))

    def test_neg_a_switch_off_during_the_job_setup_stops_the_card_text(self):
        """F2: the real send job wrapper waits (sources lock) before the client; the switch is read after that wait."""
        class Sources:
            def __init__(self, on):
                self.on, self.ended = on, []

            def begin(self, kind, title, stoppable=False, **_shown):  # the wrapper may pass what the window shows
                return "job1"

            def sending(self, job_id):
                self.on[0] = False  # he turns the phone off while the job is set up
                return None

            def end(self, job_id, ok):
                self.ended.append(ok)

        for name, body, leaves in (("card", {"chat_id": 1, "text": "Plan", "reply_markup": buttons(CID)}, False),
                                   ("plain reply", {"chat_id": 1, "text": "Cevap"}, True)):
            with self.subTest(name=name):
                on = [True]
                _log, client, _ = ports()
                sources = Sources(on)
                got = job_sources.PhoneSends(wire.Switched(client, lambda: on[0]), sources).call("sendMessage", body)
                self.assertEqual(client.calls, [("sendMessage", body)] if leaves else [])
                self.assertEqual(sources.ended, [leaves])
                if not leaves:
                    self.assertEqual((type(got).__name__, got.reason), ("Refused", "phone_off"))
        for flag in (None, lambda: "yes", lambda: 1, lambda: 1 / 0):  # anything but a true True is off
            _log, client, _ = ports()
            got = wire.Switched(client, flag).call("sendMessage", {"reply_markup": {}})
            self.assertEqual((client.calls, got.reason), ([], "phone_off"))

    def test_neg_a_card_message_that_cannot_be_built_sends_nothing(self):
        with mock.patch.object(talk_tg_out, "plan_mirror", return_value=[]):
            self.assertEqual(self.sent([], cards=lambda: [(CID, "Haftalık plan", buttons(CID))]), [])

    def test_neg_a_card_already_tried_is_not_checked_again(self):
        log, client, _ = ports()
        reads = []

        def rows():
            reads.append(1)
            return [row()]
        for more in (3, 1):  # first look, before the send, after the record; then only the look
            reads.clear()
            talk_tg_out.step([], log, client, Clock(), S, redact=redact, cards=wire.phone_cards(rows, True))
            self.assertEqual(len(reads), more)
        self.assertEqual([b["text"] for b in sends(client)], ["Haftalık plan"])

    def test_neg_a_second_card_is_not_sent_once_the_switch_went_off_or_it_was_decided(self):
        for name in ("switch", "decided", "nothing changes"):
            with self.subTest(name=name):
                rows, on, done = [row(), row(cid=CID2, text="Başka plan")], [True], []

                def answer(on=on, rows=rows, done=done, name=name):
                    done.append(1)
                    if len(done) == 2:  # while the first card goes out
                        if name == "switch":
                            on[0] = False
                        if name == "decided":
                            rows.append(row(cid=CID2, text="Başka plan", state="REJECTED"))
                    return Ok({})
                log, client, _ = ports(answer)
                talk_tg_out.step([reply(1, "Cevap")], log, client, Clock(), S, redact=redact,
                                 cards=wire.phone_cards(lambda rows=rows: rows, lambda on=on: on[0]))
                more = ["Başka plan"] if name == "nothing changes" else []
                self.assertEqual([b["text"] for b in sends(client)], ["Cevap", "Haftalık plan", *more])
                self.assertEqual("attempt:card:" + CID2 in log.keys(), bool(more))

    def test_neg_a_row_whose_kind_or_id_is_no_plain_text_never_lends_its_text(self):
        word = type("Word", (str,), {})
        for odd in ({"kind": word("approval_card")}, {"card_id": word(CID)}):
            with self.subTest(odd=list(odd)):
                body, = self.after_the_reply([{**row(text="Başka plan"), **odd}, row()])
                self.assertEqual((body["text"], body["reply_markup"]), ("Haftalık plan", buttons(CID)))

    def test_title_only_of_the_very_card_that_has_buttons(self):
        self.assertEqual(wire.phone_title(lambda: [row()], CID), "Haftalık plan")

        def boom():
            raise RuntimeError("x")
        for name, rows in (("other card", lambda: [row(cid=CID2)]), ("command", lambda: [row("command")]),
                           ("secret", lambda: [row(secret=True)]), ("closed", lambda: [row(state="REJECTED")]),
                           ("none", lambda: []), ("no list", lambda: 5), ("odd row", lambda: [None]),
                           ("raises", boom)):
            with self.subTest(name=name):
                self.assertIsNone(wire.phone_title(rows, CID))
        # a closing row of this card leaves the other card open
        both = [row(), row(state="APPROVED"), row(cid=CID2)]
        self.assertIsNone(wire.phone_title(lambda: both, CID))
        self.assertEqual(wire.phone_title(lambda: both, CID2), "Haftalık plan")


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
