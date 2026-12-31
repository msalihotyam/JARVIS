"""TGCARDIN1: a phone button press decides one plan-class card, answered on the phone."""

import threading
import unittest
from unittest import mock

from jarvis import talk_card, talk_card_source, talk_redact, telegram_out
from jarvis import talk_tg_in as tti
from jarvis import talk_tg_wire
from jarvis import telegram_client as tg
from jarvis.face import local_service
from tests.adversarial import HOSTILE_TEXT
from tests.test_talk_core import FakeLog
from tests.test_talk_tg_in import CHAT, RESULTS, Clock, Store, text
from tests.test_talk_tg_wire import Base, FakeClient, NOW, Reader, cfg, settle

T0 = 1700000000.0
OK_WORDS = {"Onaylandı", "Reddedildi", tti.STALE}


class Core:
    """Reference decider: keyed log (EXISTS), source check, then one resolve under one lock."""

    def __init__(self, time=T0 + 10):
        self.cards, self.records, self.log = {}, {}, FakeLog()
        self.lock, self.seq, self.time = threading.Lock(), 0, time
        self.calls, self.decisions = [], 0

    def card(self, title="Plan: iki lane", cls="plan", k=1):
        out = talk_card.create(title, cls, [], now=T0, ttl=3600,
                               random_bytes=lambda n: bytes([k]) * n, cards=self.cards)
        assert out.verdict == talk_card.CREATED, out.reason
        self.cards = out.cards
        cid = out.card.card_id
        self.records[cid] = {"card_id": cid, "card_class": cls, "title": title}
        return cid

    def decide(self, req):
        with self.lock:
            self.calls.append(dict(req))
            if self.log.append(req["id"], {"key": req["id"]}) == "exists":
                return ("exists",)
            return self._tap(req["card_id"], req["choice"], "telegram")

    def pc_tap(self, card_id, choice="approve"):
        with self.lock:
            return self._tap(card_id, choice, "pc")

    def _tap(self, card_id, choice, source):
        rec = self.records.get(card_id, {"card_id": card_id})
        if not talk_card_source.check_tap(rec, {"card_id": card_id, "source": source}).allowed:
            return ("refused", "source")
        self.seq += 1
        out = talk_card.resolve(self.cards, talk_card.Tap(card_id, choice, source, self.seq, self.time))
        if out.cards is not None:  # a refusal carries no new state
            self.cards = out.cards
        if out.verdict in (talk_card.APPROVED, talk_card.REJECTED):
            self.decisions += 1
            return (out.verdict.lower(), rec["title"], False)  # card modules store no secret
        return ("refused", out.reason)

    def status(self, card_id):
        return self.cards[card_id].status


class Client:
    def __init__(self, *batches, answer=None, message=None):
        self.batches, self.calls = list(batches), []
        self.replies = {"answerCallbackQuery": answer, "sendMessage": message}

    def call(self, method, body):
        if method not in tg.ALLOWED_METHODS:  # as the real client: nothing leaves
            return tg.Refused("method_not_allowed")
        self.calls.append((method, body))
        if method == "getUpdates":
            return tg.Ok(self.batches.pop(0) if self.batches else [])
        reply = self.replies.get(method)
        if isinstance(reply, Exception):
            raise reply
        return tg.Ok(True) if reply is None else reply

    def sent(self, method):
        return [body for name, body in self.calls if name == method]


def press(uid, data, cid="cbq-1", chat=CHAT, ctype="private", sender=None):
    return {"update_id": uid, "callback_query": {
        "id": cid, "data": data, "from": sender or {"id": CHAT, "is_bot": False},
        "message": {"message_id": 1, "date": 1700000000, "chat": {"id": chat, "type": ctype}}}}


def box(client, core, store=None, **ports):
    kw = {"decide": core.decide, "out": telegram_out.build_request, "redact": talk_redact.redact}
    kw.update(ports)
    return tti.TgInbox(client, store or Store(), CHAT, Clock(), enabled=True, results=RESULTS, **kw)


class PressTest(unittest.TestCase):
    def run_one(self, data, core, **kw):
        client = Client([press(7, data)], **kw)
        inbox = box(client, core)
        self.assertEqual(inbox.take(10), [])
        return client, inbox

    def check_answer(self, client, word):
        answers = client.sent("answerCallbackQuery")
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0], {"callback_query_id": "cbq-1", "show_alert": False, "text": word})
        self.assertLessEqual({m for m, _ in client.calls},
                             {"getUpdates", "answerCallbackQuery", "sendMessage"})

    def test_approve_and_reject_plan_card(self):
        for letter, choice, word, status in (("a", "approve", "Onaylandı", talk_card.APPROVED),
                                             ("r", "reject", "Reddedildi", talk_card.REJECTED)):
            with self.subTest(letter=letter):
                core = Core()
                cid = core.card()
                client, inbox = self.run_one(cid + ":" + letter, core)
                self.assertEqual(core.calls, [{"id": "tg.7", "card_id": cid, "choice": choice,
                                               "origin": "phone"}])
                self.assertEqual(core.decisions, 1)
                self.assertEqual(core.status(cid), status)
                self.check_answer(client, word)
                messages = client.sent("sendMessage")
                self.assertEqual(len(messages), 1)
                self.assertEqual(messages[0]["text"], word + " (telefondan): Plan: iki lane")
                self.assertEqual(messages[0]["chat_id"], CHAT)
                self.assertEqual(inbox.counts.get("button_" + status.lower()), 1)

    def test_security_card_never_decided_from_phone(self):
        core = Core()
        cid = core.card(cls="allowlist")
        client, inbox = self.run_one(cid + ":a", core)
        self.assertEqual(core.decisions, 0)
        self.assertEqual(core.status(cid), talk_card.PENDING)
        self.check_answer(client, tti.STALE)
        self.assertEqual(client.sent("sendMessage"), [])
        self.assertEqual(core.pc_tap(cid)[0], "approved")  # the pc rule is unchanged

    def test_same_update_twice_decides_once(self):
        core = Core()
        cid = core.card()
        update = press(7, cid + ":a")
        client = Client([update], [update])
        store = Store(fail=True)  # offset never stored: the same update comes again
        inbox = box(client, core, store=store)
        inbox.take(10)
        inbox.take(10)
        self.assertEqual(core.decisions, 1)
        self.assertEqual([c["id"] for c in core.calls], ["tg.7"])
        self.assertEqual(len(client.sent("sendMessage")), 1)
        self.assertEqual([a["text"] for a in client.sent("answerCallbackQuery")], ["Onaylandı"])
        self.assertEqual(inbox.counts.get("button_repeat"), 1)
        # a restarted inbox with the same update: still one decision (the keyed log)
        again = Client([update])
        box(again, core).take(10)
        self.assertEqual(core.decisions, 1)
        self.assertEqual(again.sent("sendMessage"), [])

    def test_held_offset_refetch_handles_each_press_once(self):
        def boom(req):
            raise RuntimeError("core down")
        plan, sec = Core(), Core()
        ok, locked = plan.card(), sec.card(cls="allowlist")
        variants = (("decided", plan, ok + ":a", {}, "Onaylandı", 1),
                    ("stale", sec, locked + ":a", {}, tti.STALE, 0),
                    ("malformed", plan, "nocolon", {}, tti.STALE, 0),
                    ("raising", plan, "card-1:a", {"decide": boom}, tti.STALE, 0),
                    ("answer_failed", Core(), None, {}, "Onaylandı", 1))
        for name, core, data, ports, word, messages in variants:
            with self.subTest(name=name):
                if data is None:
                    data = core.card() + ":a"
                batch = [text(5), press(6, data)]
                client = Client(batch, batch, batch,
                                answer=tg.Failed("network") if name == "answer_failed" else None)
                store = Store()
                inbox = box(client, core, store=store, **ports)
                before = len(core.calls)
                items = inbox.take(10)
                self.assertEqual(inbox.take(10)[0]["id"], "tg.5")  # the unacked text holds the offset
                self.assertLessEqual(store.offset, 5)
                self.assertLessEqual(len(core.calls) - before, 1)
                self.assertEqual([a["text"] for a in client.sent("answerCallbackQuery")], [word])
                self.assertEqual(len(client.sent("sendMessage")), messages)
                self.assertEqual(inbox.counts.get("button_repeat"), 1)
                self.assertTrue(inbox.ack(items[0]["handle"]))
                self.assertEqual(store.offset, 7)
                inbox.take(10)
                self.assertEqual(inbox._pressed, set())  # ids below the offset are dropped

    def test_same_press_twice_in_one_batch_handled_once(self):
        core = Core()
        update = press(7, core.card() + ":a")
        client = Client([update, update])
        box(client, core).take(10)
        self.assertLessEqual(len(core.calls), 1)
        self.assertEqual(len(client.sent("answerCallbackQuery")), 1)
        self.assertEqual(len(client.sent("sendMessage")), 1)

    def test_secret_flag_decides_what_title_is_shown(self):
        for reply, shown in ((("approved", "Plan", False), "Plan"), (("approved", "Plan"), tti.HELD),
                             (("approved", "Plan", True), tti.HELD)):
            with self.subTest(reply=reply):
                client = Client([press(7, "card-1:a")])
                box(client, Core(), decide=lambda req, r=reply: r).take(10)
                self.assertEqual([m["text"] for m in client.sent("sendMessage")],
                                 ["Onaylandı (telefondan): " + shown])

    def test_link_like_callback_id_never_decided(self):
        for cid in ("http://x", "t.me/abc", "www.evil.com", "1.2.3.4", "evil.example/x"):
            with self.subTest(cid=cid):
                core = Core()
                client = Client([press(7, core.card() + ":a", cid=cid)])
                inbox = box(client, core)
                inbox.take(10)
                self.assertEqual(inbox.counts.get("button_bad_id"), 1)
                self.assertEqual(core.calls, [])
                self.assertEqual(client.calls, [("getUpdates", client.calls[0][1])])

    def test_offset_passes_presses_and_stops_at_unacked_text(self):
        core = Core()
        cid = core.card()
        store = Store()
        inbox = box(Client([press(5, cid + ":a"), text(6)]), core, store=store)
        items = inbox.take(10)
        self.assertEqual([i["id"] for i in items], ["tg.6"])
        self.assertEqual(store.offset, 6)
        self.assertTrue(inbox.ack(items[0]["handle"]))
        self.assertEqual(store.offset, 7)

    def test_text_that_looks_like_a_press_never_decides(self):
        core = Core()
        cid = core.card()
        client = Client([text(5, cid + ":a")])
        items = box(client, core).take(10)
        self.assertEqual(len(items), 1)
        self.assertEqual(core.calls, [])
        self.assertEqual(client.sent("answerCallbackQuery"), [])

    def test_other_chat_group_bot_sender_ignored(self):
        cases = (
            (press(7, "x:a", chat=999), "chat_not_allowed"),
            (press(7, "x:a", ctype="group"), "button_group"),
            (press(7, "x:a", sender={"id": CHAT, "is_bot": True}), "button_bot"),
            (press(7, "x:a", sender={"id": 99, "is_bot": False}), "button_sender"),
            (press(7, "x:a", cid="a b"), "button_bad_id"),
            (press(7, "x:a", cid="c" * 65), "button_bad_id"),
            (press(7, ""), "invalid_update"),
        )
        for update, kind in cases:
            with self.subTest(kind=kind):
                core = Core()
                client = Client([update])
                inbox = box(client, core)
                self.assertEqual(inbox.take(10), [])
                self.assertEqual(inbox.counts.get(kind), 1)
                self.assertEqual(core.calls, [])
                self.assertEqual(client.sent("answerCallbackQuery"), [])

    def test_malformed_data_gets_stale_answer(self):
        core = Core()
        cid = core.card()
        for data in ("nocolon", cid + ":z", cid + ":", cid + ":a:r", ":a", "kärt:a", "card x:a",
                     "c" * 63 + ":a", cid + ":A", cid + ": a"):
            with self.subTest(data=data):
                client, inbox = self.run_one(data, core)
                self.check_answer(client, tti.STALE)
                self.assertEqual(client.sent("sendMessage"), [])
                self.assertEqual(inbox.counts.get("button_bad_data"), 1)
        self.assertEqual(core.calls, [])
        self.assertEqual(core.status(cid), talk_card.PENDING)

    def test_resolved_expired_unknown_get_stale_answer(self):
        core = Core()
        done = core.card(k=1)
        core.pc_tap(done)
        late = Core(time=T0 + 3600)
        expired = late.card(k=2)
        for owner, cid in ((core, done), (late, expired), (core, "card-" + "ff" * 16)):
            with self.subTest(cid=cid):
                before = owner.decisions
                client, inbox = self.run_one(cid + ":a", owner)
                self.check_answer(client, tti.STALE)
                self.assertEqual(client.sent("sendMessage"), [])
                self.assertEqual(owner.decisions, before)
                self.assertEqual(inbox.counts.get("button_stale"), 1)
        self.assertEqual(late.status(expired), talk_card.EXPIRED)

    def test_answer_send_failure_changes_nothing_and_is_not_retried(self):
        for answer in (tg.Failed("network"), RuntimeError("boom"), tg.Refused("x")):
            with self.subTest(answer=answer):
                core = Core()
                cid = core.card()
                client, inbox = self.run_one(cid + ":a", core, answer=answer)
                self.assertEqual(core.decisions, 1)
                self.assertEqual(core.status(cid), talk_card.APPROVED)
                self.assertEqual(len(client.sent("answerCallbackQuery")), 1)
                self.assertEqual(len(client.sent("sendMessage")), 1)
                self.assertEqual(inbox.counts.get("answer_failed"), 1)

    def test_message_send_failure_not_retried(self):
        core = Core()
        cid = core.card()
        client, inbox = self.run_one(cid + ":a", core, message=tg.Failed("timeout"))
        self.assertEqual(core.decisions, 1)
        self.assertEqual(len(client.sent("sendMessage")), 1)
        self.assertEqual(inbox.counts.get("message_failed"), 1)

    def test_secret_or_link_title_is_held(self):
        flagged = lambda t: talk_redact.RedactResult(t, True, ("secret",))  # noqa: E731
        for title, redact in (("bak https://evil.example/x", talk_redact.redact),
                              ("Plan: iki lane", flagged)):
            with self.subTest(title=title):
                core = Core()
                cid = core.card(title=title)
                client = Client([press(7, cid + ":a")])
                box(client, core, redact=redact).take(10)
                self.assertEqual([m["text"] for m in client.sent("sendMessage")],
                                 ["Onaylandı (telefondan): " + tti.HELD])

    def test_decide_raising_or_odd_replies_are_stale(self):
        def boom(req):
            raise RuntimeError("core down")
        replies = (None, ("approved",), ("approved", 5), ["approved", "t"], ("maybe", "t"),
                   ("exists",), ("refused", "x"), "approved", ("approved", "t", "x"),
                   ("approved", "t", 1), ("approved", "t", None), ("approved", "t", False, 1))
        decides = [boom] + [lambda req, r=r: r for r in replies]
        for decide in decides:
            with self.subTest(decide=decide):
                client = Client([press(7, "card-1:a")])
                inbox = box(client, Core(), decide=decide)
                self.assertEqual(inbox.take(10), [])
                self.assertEqual([a["text"] for a in client.sent("answerCallbackQuery")], [tti.STALE])
                self.assertEqual(client.sent("sendMessage"), [])

    def test_without_ports_a_press_is_only_counted(self):
        client = Client([press(7, "card-1:a")])
        inbox = tti.TgInbox(client, Store(), CHAT, Clock(), enabled=True, results=RESULTS)
        inbox.take(10)
        self.assertEqual(inbox.counts.get("button"), 1)
        self.assertEqual(client.sent("answerCallbackQuery"), [])

    def test_hostile_text_never_raises(self):
        core = Core()
        cid = core.card()
        for value in HOSTILE_TEXT:
            for update, decide in ((press(7, value), core.decide),
                                   (press(7, cid + ":a", cid=value), core.decide),
                                   (press(7, "card-1:a"), lambda req, v=value: ("approved", v))):
                with self.subTest(value=repr(value)[:40]):
                    client = Client([update])
                    box(client, core, decide=decide).take(10)
                    for body in client.sent("answerCallbackQuery"):
                        self.assertIn(body["text"], OK_WORDS)
                        self.assertIs(body["show_alert"], False)
                    for body in client.sent("sendMessage"):
                        self.assertLessEqual(len(body["text"]), 300)
                        self.assertTrue(body["text"].startswith("Onaylandı (telefondan): "))
        self.assertLessEqual(core.decisions, 1)  # a plain printable callback id may decide once


class RaceTest(unittest.TestCase):
    """Phone and PC tap the same card: exactly one decision, the other side sees it is gone."""

    def test_pc_first_then_phone(self):
        core = Core()
        cid = core.card()
        self.assertEqual(core.pc_tap(cid)[0], "approved")
        client = Client([press(7, cid + ":r")])
        box(client, core).take(10)
        self.assertEqual(core.decisions, 1)
        self.assertEqual(core.status(cid), talk_card.APPROVED)
        self.assertEqual([a["text"] for a in client.sent("answerCallbackQuery")], [tti.STALE])
        self.assertEqual(client.sent("sendMessage"), [])

    def test_phone_first_then_pc(self):
        core = Core()
        cid = core.card()
        client = Client([press(7, cid + ":a")])
        box(client, core).take(10)
        self.assertEqual(core.pc_tap(cid, "reject"), ("refused", "already resolved"))
        self.assertEqual(core.decisions, 1)
        self.assertEqual(core.status(cid), talk_card.APPROVED)

    def test_same_moment_threads(self):
        for _ in range(20):
            core = Core()
            cid = core.card()
            client = Client([press(7, cid + ":a")])
            inbox = box(client, core)
            gate, pc = threading.Barrier(2), []

            def phone():
                gate.wait()
                inbox.take(10)

            def desk():
                gate.wait()
                pc.append(core.pc_tap(cid, "reject"))

            threads = [threading.Thread(target=phone), threading.Thread(target=desk)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertEqual(core.decisions, 1)
            answer = [a["text"] for a in client.sent("answerCallbackQuery")]
            if pc[0][0] == "rejected":
                self.assertEqual(answer, [tti.STALE])
                self.assertEqual(client.sent("sendMessage"), [])
            else:
                self.assertEqual(pc[0], ("refused", "already resolved"))
                self.assertEqual(answer, ["Onaylandı"])
                self.assertEqual(len(client.sent("sendMessage")), 1)


class WiredPressTest(Base):
    """PHONETOGGLE1: a press on the inbox that talk_tg_wire.build makes; the switch is read at each press."""

    def built(self, on, decide, updates):
        """build() with this switch and decider; the clients it made after one full intake round."""
        made = []

        def client(getter, chat):
            made.append(FakeClient(getter, chat, updates=updates))
            return made[-1]
        got = talk_tg_wire.build(self.root, cfg(), Reader(), keyed=local_service.KeyedFile, clock=NOW, client=client,
                                 phone_approve_on=on, decide=decide)
        self.assertIs(type(got), dict, got)
        self.addCleanup(got["tg_inbox"].close)
        got["tg_inbox"].take(4)
        settle(got["tg_inbox"])
        return made

    def texts(self, made):
        return [body["text"] for one in made for method, body in one.calls if method == "sendMessage"]

    def test_neg_a_press_with_the_switch_off_never_reaches_the_decider(self):
        def boom():
            raise RuntimeError("x")
        for n, on in enumerate((False, None, 1, "True", lambda: False, lambda: 1, boom)):
            with self.subTest(on=on):
                calls = []
                made = self.built(on, lambda req: calls.append(req) or ("approved", "Plan", False),
                                  [press(7 + n, "card-1:a")])
                self.assertEqual((calls, self.texts(made)), ([], []))

    def test_neg_no_decider_means_no_press(self):
        made = self.built(True, None, [press(7, "card-1:a")])
        self.assertEqual({method for one in made for method, _body in one.calls} - {"getUpdates"}, set())

    def test_neg_a_decider_that_refuses_or_raises_sends_no_decision(self):
        def boom(_req):
            raise RuntimeError("private")
        for n, decide in enumerate((lambda _req: None, boom)):
            with self.subTest(decide=n):
                self.assertEqual(self.texts(self.built(True, decide, [press(7 + n, "card-1:a")])), [])

    def test_press_with_the_switch_on_is_decided_once_and_told(self):
        calls = []
        update = press(7, "card-1:a")
        made = self.built(lambda: True, lambda req: calls.append(req) or ("approved", "Plan", False), [update, update])
        self.assertEqual(calls, [{"id": "tg.7", "card_id": "card-1", "choice": "approve", "origin": "phone"}])
        self.assertEqual(self.texts(made), ["Onaylandı (telefondan): Plan"])

    def later(self, updates):
        """The inbox after a press its decider took for later: (inbox, clients, the answer functions, the requests)."""
        begun, calls, made = [], [], []

        def client(getter, chat):
            made.append(FakeClient(getter, chat, updates=updates))
            return made[-1]
        got = talk_tg_wire.build(self.root, cfg(), Reader(), keyed=local_service.KeyedFile, clock=NOW, client=client,
                                 phone_approve_on=True, decide=lambda req: calls.append(req) or begun.append)
        self.addCleanup(got["tg_inbox"].close)
        self.taken = got["tg_inbox"].take(4)
        settle(got["tg_inbox"])
        self.taken += got["tg_inbox"].take(4)
        return got["tg_inbox"], made, begun, calls

    def told(self, made):
        return [(method, body.get("text")) for one in made for method, body in one.calls if method != "getUpdates"]

    def test_a_decision_made_later_is_told_when_it_is_known_and_the_next_update_is_read_first(self):
        update = press(7, "card-1:a")
        inbox, made, begun, calls = self.later([update, text(8, "selam"), update])
        self.assertEqual(calls, [{"id": "tg.7", "card_id": "card-1", "choice": "approve", "origin": "phone"}])
        self.assertIn("selam", str(self.taken))  # read while the decision is still open
        self.assertEqual((self.told(made), len(begun)), ([], 1))
        begun[0](("approved", "Plan", False))
        self.assertEqual(self.told(made), [("answerCallbackQuery", "Onaylandı"),
                                           ("sendMessage", "Onaylandı (telefondan): Plan")])
        self.assertEqual({k: v for k, v in inbox.counts.items() if k in ("button_taken", "button_approved")},
                         {"button_taken": 1, "button_approved": 1})

    def test_neg_a_later_answer_that_is_no_decision_is_stale_and_sends_no_message(self):
        for n, odd in enumerate((None, True, ("approved",), ("done", "Plan", False), ("approved", 7, False),
                                 ("approved", "Plan", 0), ["approved", "Plan", False], lambda: None)):
            with self.subTest(odd=str(odd)[:40]):
                _inbox, made, begun, _calls = self.later([press(20 + n, "card-1:a")])
                begun[0](odd)
                self.assertEqual(self.told(made), [("answerCallbackQuery", tti.STALE)])

    def test_neg_a_later_answer_that_breaks_is_counted_and_never_raises(self):
        inbox, made, begun, _calls = self.later([press(7, "card-1:a")])
        with mock.patch.object(tti.TgInbox, "_press", side_effect=RuntimeError("private")):
            begun[0](("approved", "Plan", False))
        self.assertEqual((self.told(made), inbox.counts.get("button_internal")), ([], 1))

    def test_neg_a_later_title_that_is_secret_or_odd_is_held(self):
        for n, got in enumerate((("approved", "Plan", True), ("approved", "Plan"))):
            with self.subTest(n=n):
                _inbox, made, begun, _calls = self.later([press(40 + n, "card-1:a")])
                begun[0](got)
                self.assertEqual(self.told(made)[1], ("sendMessage", "Onaylandı (telefondan): " + tti.HELD))


if __name__ == "__main__":
    unittest.main()
