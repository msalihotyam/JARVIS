"""AC8ACCEPT1: AC8 of V2 end to end with a fake Telegram.

The text, voice, status and evening parts run on the service service_host.build builds. The plan card runs on the real
card flow, card store, phone card source, talk_tg_wire.step and TgInbox, joined here: the service does not join them yet.
Only the HTTPS transport, the brain, the speech engine, the child processes and the clocks are fakes."""
import itertools
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import card_flow, job_sources, phone_card_source, talk_card, talk_card_source, talk_card_store, talk_redact
from jarvis import talk_tg_in, talk_tg_wire, telegram_client, telegram_out
from jarvis.face import local_service, port, service_config, service_host
from tests.test_face_service_host import (START_NOW, Brain, IntakeLaunch, WorkLaunch, _no_home_dictation, _no_tts,
                                          start_parts, until)
from tests.test_first_use_tgmed import CHAT, Engine, Phone
from tests.test_job_sources import deny_list
from tests.test_talk_tg_card_in import press
from tests.test_talk_tg_in import text
from tests.test_talk_tg_wire import Reader, no_socket

FOREIGN = 999
NOW = NS(now=lambda: 1700000005)
VOICE = "yarın saat üçte ara"
TITLE = "Tarif defterini üç adımda kur"
PLAN = "Plan hazır: " + TITLE + "\n1. Tarifleri topla\n2. Sayfaları düzenle\n3. Defteri kaydet"
EVENING = START_NOW + 37_800  # 21:30 local
# Written out by hand, never taken from the service. The day holds the two seeded jobs first, then what the
# journey itself did (all at START_NOW, so by title): the voice file, the two questions and the two "pong" sends.
STATUS = ("Şu an çalışan iş yok.\nSon işler (5):\n- yanıt: 2 bitti\n- telefondan gelen dosya: 1 bitti\n"
          "- telefona gönderim: 2 bitti")
SUMMARY = ("Bugün 7 iş: 6 bitti, 1 olmadı\n• Tarif listesini gönder — bitti\n• Fatura özetini gönder — olmadı\n"
           "• Telefon sesi — bitti\n• merhaba jarvis — bitti\n• sendMessage — bitti\n• sendMessage — bitti\n"
           "• sesli not: yarın saat üçte ara — bitti")
REAL_CLIENT = telegram_client.TelegramClient


class Wire(Phone):
    """The fake api.telegram.org; it also keeps every outgoing call as (method, body)."""

    def __init__(self):
        super().__init__()
        self.sent = []

    def __call__(self, request, timeout):
        method = request.full_url.split("/")[-1]
        if method in ("sendMessage", "answerCallbackQuery"):
            self.sent.append((method, json.loads(request.data)))
        return super().__call__(request, timeout)

    def bodies(self, method):
        return [body for name, body in self.sent if name == method]


class Echo(Brain):
    """The brain: keeps what it was asked."""

    def __init__(self):
        self.asked = []

    def ask(self, *args, **more):
        self.asked.append(str(args))
        return super().ask(*args, **more)


class Ac8AcceptanceTest(unittest.TestCase):
    def setUp(self):
        no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.state = self.root / "talk" / "state"
        self.state.mkdir(parents=True)
        self.phone, self.rows, self.started, self.verdicts = Wire(), [], [], []
        self.ids, self.taps = itertools.count(1), itertools.count(1)

    # -- the plan card, joined from the real pieces

    def start_cards(self):
        """One start over what is on disk: the card flow, the client and the intake are new, the files stay."""
        self.flow = card_flow.CardFlow(
            store=talk_card_store.open_store(self.state / "plan_cards.jsonl"), card_api=talk_card,
            check_tap=talk_card_source.check_tap, write_row=self.write_row, actions={"plan": self.start_job},
            clock=lambda: 1000.0, random_bytes=lambda n: next(self.ids).to_bytes(n, "big"), ttl=600.0)
        self.client = REAL_CLIENT(lambda: "123456:" + "A" * 35, CHAT, transport=self.phone)
        self.inbox = talk_tg_in.TgInbox(
            self.client, talk_tg_wire.OffsetFile(self.state / "card_offset"), CHAT, NOW, enabled=True,
            results=(telegram_client.Ok, telegram_client.Refused, telegram_client.Failed),
            decide=self.decide, out=telegram_out.build_request, redact=talk_redact.redact)

    def write_row(self, row):
        self.rows.append({**row, "reply_to": "reply:plan", "secret": False})
        return True

    def start_job(self, ref, _ref_hash):
        self.started.append(ref)
        return True

    def decide(self, entry):
        got = self.flow.tap({"card_id": entry["card_id"], "choice": entry["choice"], "source": entry["origin"].replace(
            "phone", "telegram"), "sequence": next(self.taps)})
        self.verdicts.append((got.verdict, got.reason))
        return got.verdict, TITLE, False

    def card_on_phone(self):
        """A plan card is made and its reply is sent; what the "Onayla" button on the phone carries."""
        self.assertEqual(self.flow.create("plan", TITLE, "job-1", "a" * 64).verdict, card_flow.CREATED)

        def cards(key):
            card = phone_card_source.card_for_reply(self.rows, key, talk_redact.redact)
            return [] if card is None else [vars(card)]
        before = len(self.phone.bodies("sendMessage"))
        talk_tg_wire.step([{"key": "reply:plan", "kind": "reply", "text": PLAN, "time": 1}],
                          local_service.KeyedFile(self.state / "card_delivery.jsonl"), self.client, NOW,
                          {"enabled": True, "chat_id": CHAT}, redact=talk_redact.redact, cards=cards,
                          phone_approve_on=True)
        sent = self.phone.bodies("sendMessage")[before:]
        # the product sends no card title with the buttons, so the reply's own text must name the plan, whole
        self.assertEqual([(body["chat_id"], body["text"]) for body in sent], [(CHAT, PLAN)])
        yes, no = sent[0]["reply_markup"]["inline_keyboard"][0]
        self.assertEqual((yes["text"], no["text"]), ("Onayla", "Reddet"))
        return yes["callback_data"]

    def tapped(self, uid, data, chat=CHAT):
        return press(uid, data, "cbq-%d" % uid, chat, sender={"id": chat, "is_bot": False})

    def confirmations(self):
        return [line for line in self.phone.lines if "(telefondan)" in line]

    def test_neg_old_card_after_restart_refused(self):
        self.start_cards()
        data = self.card_on_phone()
        self.start_cards()
        self.phone.updates.append(self.tapped(1, data))
        self.assertEqual(self.inbox.take(10), [])
        self.assertEqual((self.started, self.verdicts), ([], [(card_flow.REFUSED, "unknown card")]))
        self.assertEqual(self.confirmations(), [])

    def test_neg_double_press_acts_once(self):
        self.start_cards()
        data = self.card_on_phone()
        self.phone.updates += [self.tapped(1, data), self.tapped(1, data), self.tapped(2, data)]
        for _ in range(2):
            self.assertEqual(self.inbox.take(10), [])
        self.assertEqual(self.started, ["job-1"])
        self.assertEqual(self.verdicts, [(card_flow.APPROVED, ""), (card_flow.REFUSED, "already resolved")])
        self.assertEqual(self.confirmations(), ["Onaylandı (telefondan): " + TITLE])

    def test_neg_foreign_chat_ignored(self):
        self.start_cards()
        data = self.card_on_phone()
        before = len(self.phone.sent)
        self.phone.updates += [text(1, "durum", chat=FOREIGN), self.tapped(2, data, chat=FOREIGN)]
        self.assertEqual(self.inbox.take(10), [])
        self.assertEqual((self.started, self.phone.sent[before:]), ([], []))
        self.phone.updates += [text(3, "selam", chat=CHAT), self.tapped(4, data)]  # the same intake still serves Salih
        self.assertEqual([item["text"] for item in self.inbox.take(10)], ["selam"])
        self.assertEqual(self.started, ["job-1"])

    # -- the service

    def seed_day(self):
        """Jobs an earlier process ended: one the day before and two today; the day journal is all that is left."""
        deny_list(self, self.root)
        for back, title, ok in ((86_400, "Dünkü iş", True), (7200, "Tarif listesini gönder", True),
                                (3600, "Fatura özetini gönder", False)):
            old = job_sources.make(self.state, clock=lambda back=back: START_NOW - back)
            self.assertIsInstance(old, job_sources.Sources)
            self.assertIsNone(old.end(old.begin("send_to_phone", title, stoppable=True), ok))

    def start_service(self):
        lock, ticks = threading.Lock(), [1000.0]

        def clock():
            with lock:
                ticks[0] += 0.01
                return ticks[0]

        def serve(*_a, **_k):
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")
        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        self.brain, self.wall, self.engine = Echo(), [START_NOW], Engine(NS(now=0), VOICE)
        self.on_transport(talk_tg_wire.telegram_client)
        host = service_host.build(
            self.root, service_config.ServiceConfig(telegram_live=True, telegram_chat=CHAT),
            {"store": lambda: store, "brain": lambda: self.brain, "clock": clock, "wall": lambda: self.wall[0],
             "secret_reader": Reader(), "serve": serve, "out_root": lambda *_a: None, "phone_interval": 0.01,
             "dictation": _no_home_dictation, "voice": lambda *_a: self.engine, "tts": _no_tts,
             **start_parts(IntakeLaunch(), WorkLaunch())})
        # the job records read time.time: on a real date near or after START_NOW they would change the seeded day
        self.enterContext(mock.patch.object(job_sources.make, "__defaults__",
                                           (lambda: self.wall[0], *job_sources.make.__defaults__[1:])))
        self.assertIsNone(host.start(lambda _line: None))
        self.addCleanup(host.stop, 5.0)
        return host

    def on_transport(self, module):
        """The service's own client, only its HTTPS transport is the fake phone."""
        patch = mock.patch.object(module, "TelegramClient",
                                  lambda *args, **more: REAL_CLIENT(*args, **{**more, "transport": self.phone}))
        patch.start()
        self.addCleanup(patch.stop)

    def asked(self, words):
        return sum(words in packet for packet in self.brain.asked)

    def wait_lines(self, *lines):
        """The phone got exactly these messages, in this order, each one whole."""
        until(lambda: len(self.phone.lines) >= len(lines))
        self.assertEqual(self.phone.lines, list(lines))

    def wait_ended(self, host):
        """Every job so far has ended: a send's job ends only after the phone already has the message."""
        until(lambda: all(job.ended is not None for job in host._jobs.jobs()))

    def test_text_voice_status_plan_card_and_evening_summary(self):
        self.seed_day()
        host = self.start_service()
        self.phone.updates.append(text(1, "merhaba jarvis", chat=CHAT))
        self.wait_lines("pong")
        self.assertEqual(self.asked("merhaba jarvis"), 1)

        self.phone.files["f2"] = b"OggS-voice"
        voice = text(2, chat=CHAT, voice={"file_id": "f2", "file_unique_id": "u", "duration": 3,
                                          "mime_type": "audio/ogg", "file_size": 10})
        del voice["message"]["text"]
        self.phone.updates.append(voice)
        self.wait_lines("pong", "pong")
        self.assertEqual((self.phone.fetched, self.asked(VOICE)), (["f2"], 1))

        self.wait_ended(host)
        asked = len(self.brain.asked)
        self.phone.updates.append(text(3, "durum", chat=CHAT))
        self.wait_lines("pong", "pong", STATUS)
        self.assertEqual(len(self.brain.asked), asked)  # a status answer costs no model call

        self.wait_ended(host)
        self.wall[0] = EVENING
        self.wait_lines("pong", "pong", STATUS, SUMMARY)
        self.assertEqual(host.stop(5.0), "stopped")
        self.assertEqual({body["chat_id"] for body in self.phone.bodies("sendMessage")}, {CHAT})

        self.start_cards()
        self.phone.updates[:] = [self.tapped(4, self.card_on_phone())]
        self.assertEqual(self.inbox.take(10), [])
        self.assertEqual(self.started, ["job-1"])
        self.assertEqual(self.confirmations(), ["Onaylandı (telefondan): " + TITLE])


if __name__ == "__main__":
    unittest.main()
