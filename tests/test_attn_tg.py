"""E3TG1: one alert by Telegram. Fake transport and store only; no network, file or clock."""
import ast
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import attn_events, attn_tiers
from jarvis import attn_tg as tg
from jarvis.attn_tg import Alert, Outcome, Refusal
from jarvis.telegram_client import Failed, Ok, Refused
from tests.adversarial import HOSTILE_JSON, HOSTILE_TEXT, each

CHAT = 4242
SECRET = "Acme teklifi 90 bin"


class Liar(str):
    def __eq__(self, other):
        return True

    __hash__ = str.__hash__


def clean(text):
    return SimpleNamespace(flagged=False, text=text)


class Store:
    """Atomic claims in memory; ``events`` is shared with the transport to show the order."""

    def __init__(self, events=None):
        self.held, self.events = set(), [] if events is None else events

    def claim(self, key):
        self.events.append(("claim", key))
        if key in self.held:
            return False
        self.held.add(key)
        return True

    def release(self, key):
        self.events.append(("release", key))
        self.held.remove(key)
        return True


class Phone:
    def __init__(self, answer=None, events=None):
        self.answer, self.sent = Ok({}) if answer is None else answer, []
        self.events = [] if events is None else events

    def __call__(self, method, body):
        self.events.append(("send", method))
        self.sent.append((method, dict(body)))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def alert(tier="A", text="Yedek alınamadı", dora=False, alert_id="a1", kind=None):
    if kind is None:
        kind = "decision_needed" if tier == "B" else "data_loss_risk"
    return Alert(alert_id, tier, text, dora, kind)


class LiveCase(unittest.TestCase):
    """Opens the mode that production cannot reach yet, for the fake transport only."""

    def setUp(self):
        patcher = mock.patch.object(tg, "MODES", ("shadow", "live"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store, self.phone = Store(), Phone()

    def go(self, item=None, **over):
        args = {"chat_id": CHAT, "redact": clean, "store": self.store, "send": self.phone,
                "mode": "live", "sound": True} | over
        return tg.send_alert(alert() if item is None else item, **args)

    def refused(self, reason, item=None, **over):
        got = self.go(item, **over)
        self.assertIsInstance(got, Refusal)
        self.assertEqual(got.reason, reason)
        self.assertEqual(self.phone.sent, [])
        return got


class TestNeverSends(LiveCase):
    def test_neg_no_redactor_means_no_send(self):
        for item in (alert(), alert(dora=True)):
            self.refused("no_redactor", item, redact=None)
        self.assertEqual(self.store.events, [])

    def test_neg_dora_alert_sends_only_the_fixed_text(self):
        seen = []

        def redact(text):
            seen.append(text)
            return clean(text)
        self.assertEqual(self.go(alert(text=SECRET, dora=True), redact=redact).state, "sent")
        self.assertEqual(self.phone.sent, [("sendMessage", {
            "chat_id": CHAT, "disable_notification": False,
            "text": "Dora'da acil bir durum var.",
            "link_preview_options": {"is_disabled": True}})])
        self.assertEqual(seen, ["Dora'da acil bir durum var."])

    def test_neg_dora_sentence_is_the_one_of_the_tier_table(self):
        for kind, row in attn_tiers.TABLE.items():
            if row.tier in tg.TIERS:
                with self.subTest(kind=kind):
                    self.store, self.phone = Store(), Phone()
                    self.go(alert(row.tier, SECRET, True, kind=kind))
                    self.assertEqual(self.phone.sent[0][1]["text"], row.dora_text)

    def test_neg_kind_that_is_unknown_or_of_another_tier_is_refused(self):
        each(self, ["", "nope", 1, ["money"], Liar("nope"), "decision_needed", "job_ended"],
             lambda v: self.refused("bad_kind", alert("A", kind=v)))
        self.refused("bad_kind", alert("B", kind="money"))
        self.assertEqual(self.store.events, [])

    def test_neg_step_without_sound_is_silent(self):
        self.assertEqual(self.go(sound=False), Outcome("sent", True, claimed=True))
        self.assertIs(self.phone.sent[0][1]["disable_notification"], True)

    def test_neg_sound_that_is_not_a_bool_is_refused(self):
        each(self, [None, 0, 1, "", "true", [True]], lambda v: self.refused("bad_sound", sound=v))
        self.assertEqual(self.store.events, [])

    def test_neg_unknown_send_result_is_not_resent_blindly(self):
        answers = [Failed(kind) for kind in ("timeout", "bad_response", "too_large", "network")]
        answers += [Failed("http_status", 500), Failed("http_status", 302), Failed("http_status"),
                    Failed("timeout", 400), Failed("http_status", 400.0), OSError(SECRET), "odd",
                    SimpleNamespace(kind="x"), Failed("http_status", 429, retry_after=5)]
        answers += [Failed("http_status", status) for status in range(400, 500)
                    if status not in (400, 401, 403, 404)]  # 408 and 499 prove nothing
        for answer in answers:
            with self.subTest(answer=repr(answer)[:60]):
                self.store, self.phone = Store(), Phone(answer)
                self.assertEqual(self.go(), Outcome("unknown", False, claimed=True))
                self.assertEqual(self.go(), Refusal("already_claimed"))
                self.assertEqual(len(self.phone.sent), 1)

    def test_neg_b_is_silent(self):
        self.assertEqual(self.go(alert("B")), Outcome("sent", True, claimed=True))
        self.assertIs(self.phone.sent[0][1]["disable_notification"], True)

    def test_neg_text_that_is_not_clean_is_not_sent(self):
        def broken(text):
            raise ValueError(text)
        answers = (lambda t: SimpleNamespace(flagged=True, text=t),
                   lambda t: SimpleNamespace(flagged=0, text=t),
                   lambda t: SimpleNamespace(flagged=False, text="masked"),
                   lambda t: SimpleNamespace(flagged=False, text=mock.ANY),
                   lambda t: SimpleNamespace(text=t), lambda t: None, broken)
        for redact in answers:
            got = self.refused("not_clean", alert(text=SECRET), redact=redact)
            self.assertNotIn(SECRET, repr(got) + got.message)
        self.assertEqual(self.store.events, [])

    def test_neg_redactor_sees_the_text_that_goes_out(self):
        seen = []

        def redact(text):
            seen.append(text)
            return clean(text)
        self.go(alert(text="pa\u200bss"), redact=redact)
        self.assertEqual(seen, [self.phone.sent[0][1]["text"]])
        self.assertEqual(seen, ["pass"])

    def test_neg_unbuildable_message_is_refused_with_the_builder_code(self):
        self.assertEqual(self.refused("not_buildable", alert(text="  ")).detail, "empty_text")
        link = self.refused("not_buildable", alert(text="bak evil.com"))
        self.assertEqual(link.detail, "token_or_url_in_output")
        for chat in ("4242", True, None):
            self.assertEqual(self.refused("not_buildable", chat_id=chat).detail,
                             "bad_configured_chat_id")
        self.assertEqual(self.store.events, [])

    def test_neg_store_without_claim_or_release_is_refused(self):
        for store in (None, SimpleNamespace(claim=self.store.claim),
                      SimpleNamespace(release=self.store.release)):
            self.refused("no_store", store=store)
        self.assertEqual(self.store.events, [])

    def test_neg_missing_transport_is_refused_before_the_claim(self):
        self.refused("no_transport", send=None)
        self.assertEqual(self.store.events, [])

    def test_neg_only_a_true_claim_lets_the_send_happen(self):
        for answer in (None, 1, "ok"):
            store = SimpleNamespace(claim=lambda *_, a=answer: a, release=self.store.release)
            self.refused("claim_failed", store=store)
        self.assertEqual(self.store.events, [])

    def test_neg_store_that_raises_after_recording_keeps_the_claim(self):
        real = self.store

        def claim(*key):
            real.claim(*key)
            raise OSError(SECRET)
        self.refused("claim_failed", store=SimpleNamespace(claim=claim, release=real.release))
        self.assertEqual(real.held, {"a1"})
        self.refused("already_claimed")

    def test_neg_bad_alert_fields_are_refused(self):
        class Sub(Alert):
            pass
        each(self, [None, {}, ("a1", "A", "x", False, "money"),
                    Sub("a1", "A", "x", False, "money")],
             lambda v: self.assertEqual(
                 tg.send_alert(v, CHAT, clean, self.store, self.phone, "live", sound=True),
                 Refusal("bad_alert")))
        each(self, [None, 1, "", "a b", "a\n", "ş", "x" * 129],
             lambda v: self.refused("bad_id", alert(alert_id=v)))
        each(self, [None, "", "a", "C", "D", "AB", ["A"]],
             lambda v: self.refused("bad_tier", alert(v)))
        each(self, [None, 0, 1, "", "false"], lambda v: self.refused("bad_dora", alert(dora=v)))
        self.assertEqual(self.store.events, [])

    def test_neg_text_that_claims_to_equal_everything_is_refused(self):
        self.refused("bad_mode", mode=Liar("x"))
        self.refused("bad_tier", alert(Liar("C")))
        self.refused("bad_id", alert(alert_id=Liar("a1")))
        self.assertEqual(self.store.events, [])

    def test_neg_hostile_input_never_raises(self):
        class Trap:
            def __getattr__(self, name):
                raise RuntimeError(SECRET)
        self.refused("internal", store=Trap())
        for value in [*HOSTILE_JSON, *HOSTILE_TEXT, Trap()]:
            with self.subTest(value=repr(value)[:60]):
                for item in (value, alert(value), alert(text=value), alert(dora=value),
                             alert(alert_id=value), alert(kind=value)):
                    self.assertIn(type(self.go(item, store=Store())), (Refusal, Outcome))
                for name in ("chat_id", "redact", "store", "send", "mode", "sound"):
                    self.assertIn(type(self.go(**{name: value})), (Refusal, Outcome))


class TestShadow(unittest.TestCase):
    def test_neg_shadow_is_the_default_and_touches_nothing(self):
        store, phone = Store(), Phone()
        got = tg.send_alert(alert("B"), CHAT, clean, store, phone, sound=False)
        self.assertEqual(got, Outcome("shadow", True, claimed=False))
        self.assertEqual((store.events, phone.sent), ([], []))

    def test_neg_no_other_mode_is_reachable(self):
        self.assertEqual(tg.MODES, ("shadow", "live"))
        store, phone = Store(), Phone()
        for mode in ("LIVE", "live ", "SHADOW", "", None, True, ["shadow"], ["live"]):
            self.assertEqual(tg.send_alert(alert(), CHAT, clean, store, phone, mode, sound=True),
                             Refusal("bad_mode"))
        self.assertEqual((store.events, phone.sent), ([], []))

    def test_neg_shadow_makes_the_same_checks(self):
        self.assertEqual(tg.send_alert(alert(), CHAT, None, None, None, sound=True),
                         Refusal("no_redactor"))
        self.assertEqual(tg.send_alert(alert("C"), CHAT, clean, None, None, sound=True),
                         Refusal("bad_tier"))


class TestSends(LiveCase):
    def test_a_is_audible(self):
        self.assertEqual(self.go(), Outcome("sent", False, claimed=True))
        self.assertIs(self.phone.sent[0][1]["disable_notification"], False)
        self.assertEqual(self.phone.sent[0][1]["text"], "Yedek alınamadı")

    def test_attempt_is_recorded_before_the_send(self):
        events = []
        self.go(store=Store(events), send=Phone(events=events))
        self.assertEqual(events, [("claim", "a1"), ("send", "sendMessage")])

    def test_event_and_telegram_step_share_one_store(self):
        event = attn_events.Event("run_decision:r1:1", "run_decision", "B", 1)
        self.assertEqual(attn_events.raise_once(event, self.store, lambda _: True), event)
        self.assertEqual(self.go(alert("B", alert_id="b1")).state, "sent")
        self.assertEqual(self.store.held, {event.id, "b1"})

    def test_second_caller_between_check_and_send_does_not_send(self):
        inner = []

        def redact(text):  # another caller wins after our check, before our claim
            if not inner:
                inner.append(None)
                inner.append(self.go())
            return clean(text)
        self.assertEqual(self.go(redact=redact), Refusal("already_claimed"))
        self.assertEqual(inner[1].state, "sent")
        self.assertEqual(len(self.phone.sent), 1)

    def test_second_caller_during_the_send_does_not_send(self):
        inner = []

        def send(method, body):
            inner.append(self.go())
            return Ok({})
        self.assertEqual(self.go(send=send).state, "sent")
        self.assertEqual(inner, [Refusal("already_claimed")])
        self.assertEqual(self.phone.sent, [])

    def test_sure_failure_releases_the_claim_and_may_be_tried_again(self):
        for answer in (Refused("bad_token"), Failed("http_status", 400),
                       Failed("http_status", 401), Failed("http_status", 403),
                       Failed("http_status", 404)):
            with self.subTest(answer=answer):
                self.store = Store()
                self.assertEqual(self.go(send=Phone(answer)),
                                 Outcome("not_sent", False, claimed=False))
                self.assertEqual(self.go().state, "sent")

    def test_release_that_fails_leaves_the_claim_standing(self):
        def broken(*_):
            raise OSError(SECRET)
        for release in (broken, lambda *_: None, lambda *_: 1):
            store = SimpleNamespace(claim=Store().claim, release=release)
            self.assertEqual(self.go(store=store, send=Phone(Refused("x"))),
                             Outcome("not_sent", False, claimed=True))
            self.assertEqual(self.go(store=store), Refusal("already_claimed"))
        self.assertEqual(self.phone.sent, [])

    def test_interrupt_during_the_send_keeps_the_claim(self):
        with self.assertRaises(KeyboardInterrupt):
            self.go(send=Phone(KeyboardInterrupt()))
        self.assertEqual(self.go(), Refusal("already_claimed"))

    def test_other_alert_is_not_blocked(self):
        self.go()
        self.assertEqual(self.go(alert("B", alert_id="b1")).state, "sent")
        self.assertEqual(len(self.phone.sent), 2)


class TestModule(unittest.TestCase):
    def test_every_reason_has_a_fixed_ascii_message(self):
        for reason, text in tg.REASONS.items():
            self.assertTrue(text.isascii())
            self.assertEqual(Refusal(reason).message, text)
        self.assertEqual(Refusal("new").message, tg.REASONS["internal"])

    def test_module_imports_only_the_builder(self):
        tree = ast.parse(Path(tg.__file__).read_text(encoding="utf-8"))
        found = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
                 for alias in node.names}
        found |= {f"{node.module}.{alias.name}" for node in ast.walk(tree)
                  if isinstance(node, ast.ImportFrom) for alias in node.names}
        self.assertEqual(found, {
            "re", "__future__.annotations", "collections.abc.Callable", "dataclasses.dataclass",
            "typing.Any", "typing.cast", "jarvis.attn_tiers", "jarvis.telegram_out"})

    def test_body_is_plain_json(self):
        phone = Phone()
        with mock.patch.object(tg, "MODES", ("shadow", "live")):
            tg.send_alert(alert(), CHAT, clean, Store(), phone, "live", sound=True)
        self.assertEqual(json.loads(json.dumps(phone.sent[0][1])), phone.sent[0][1])


if __name__ == "__main__":
    unittest.main()
