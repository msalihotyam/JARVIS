"""AC8ACCEPT1, AC8ACCEPT3: AC8 of V2 end to end with a fake Telegram.

Every part runs on the service service_host.build builds, the plan and command cards too. The Telegram client is the real
one, so each call passes its ALLOWED_METHODS. Fakes are the HTTPS transport, the secret reader, the brain, the speech
engine (dictation and read-aloud are off), the key store and the server of the paired windows, the child processes and
the clocks; no output folder is given."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import card_command, job_sources, phone_card_source, talk_redact, talk_tg_in, talk_tg_wire, telegram_client
from jarvis.face import port, service_config, service_host
from tests import test_shell_card
from tests.test_dora_screen import SYNTH, write_list
from tests.test_face_service_host import (HASH, START_NOW, Brain, IntakeLaunch, WorkLaunch, _no_home_dictation,
                                          _no_tts, known_usage, put_brief, room, start_parts, until)
from tests.test_first_use_tgmed import CHAT, Engine, Phone, Reply
from tests.test_job_sources import deny_list
from tests.test_talk_tg_card_in import press
from tests.test_talk_tg_in import text
from tests.test_talk_tg_wire import Reader, no_socket

FOREIGN = 999
VOICE = "yarın saat üçte ara"
TITLE = "Tarif defteri"
PLAN = "Plan hazır: Tarif defterini üç adımda kur\n1. Tarifleri topla\n2. Sayfaları düzenle\n3. Defteri kaydet"
CARD = TITLE + "\nİş boyu: küçük\n\n" + PLAN
EVENING = START_NOW + 37_800  # 21:30 local
# Written out by hand, never taken from the service. The day holds the two seeded jobs first, then what the
# journey itself did (all at START_NOW, so by title): the voice file and the two questions. The two "pong" sends are talk: jobs of STATUS, no lines of the day.
STATUS = ("Şu an çalışan iş yok.\nSon işler (5):\n- yanıt: 2 bitti\n- telefondan gelen dosya: 1 bitti\n"
          "- telefona gönderim: 2 bitti")
SUMMARY = ("Bugün 5 iş: 4 bitti, 1 olmadı\n• Tarif listesini gönder — bitti\n• Fatura özetini gönder — olmadı\n"
           "• Telefon sesi — bitti\n• merhaba jarvis — bitti\n"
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
        if method == "answerCallbackQuery":  # Telegram answers True; the words show on the button, they are no message
            return Reply(json.dumps({"ok": True, "result": True}).encode())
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


class BuiltHost:
    """What service_host.build builds, over the fake phone, and the presses of Salih at the PC and on the phone."""

    def make_root(self):
        no_socket(self)
        known_usage(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.state = self.root / "talk" / "state"
        self.state.mkdir(parents=True)
        (self.state / "remaining.json").write_text(json.dumps(
            {"v": 1, "title": "Kalanlar", "updated": START_NOW, "rows": [
                {"part": "Beyin", "work": TITLE, "status": "sürüyor", "tone": "normal"}]}), encoding="utf-8")
        self.phone, self.intake, self.launch = Wire(), IntakeLaunch(), WorkLaunch()
        self.intake.contract = PLAN

    def start_service(self, **more):
        """One start over what is on disk: a second call is the restart, only the phone and the children's records stay."""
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
        self.host = service_host.build(
            self.root, service_config.ServiceConfig(telegram_live=True, telegram_chat=CHAT),
            {"store": lambda: store, "brain": lambda: self.brain, "clock": clock, "wall": lambda: self.wall[0],
             "secret_reader": Reader(), "serve": serve, "out_root": lambda *_a: None, "phone_interval": 0.01,
             "dictation": _no_home_dictation, "voice": lambda *_a: self.engine, "tts": _no_tts,
             **start_parts(self.intake, self.launch), **more})
        # the job records read time.time: on a real date near or after START_NOW they would change the seeded day
        self.enterContext(mock.patch.object(job_sources.make, "__defaults__",
                                           (lambda: self.wall[0], *job_sources.make.__defaults__[1:])))
        self.assertIsNone(self.host.start(lambda _line: None))
        self.addCleanup(self.host.stop, 5.0)
        return self.host

    def on_transport(self, module):
        """The service's own client, only its HTTPS transport is the fake phone."""
        patch = mock.patch.object(module, "TelegramClient",
                                  lambda *args, **more: REAL_CLIENT(*args, **{**more, "transport": self.phone}))
        patch.start()
        self.addCleanup(patch.stop)

    # -- at the PC's own window

    def view(self):
        return self.host._service.view(port.LOCAL_DEVICE)

    def inner(self):
        """The LocalService that holds the cards, inside the wrapped one the window talks to."""
        return self.host._starts._ui[1].__self__

    def at_pc(self, name, **fields):
        return self.host._service.send({"name": name, **fields}, port.LOCAL_DEVICE)

    def press_start(self):
        """Başlat on the one Kalanlar row."""
        self.assertTrue(until(lambda: getattr(self.view(), "remaining_ids", ())), "no Kalanlar row")
        self.item_id = self.view().remaining_ids[0]
        put_brief(self.root, self.item_id)
        self.assertNotIsInstance(self.at_pc("remaining_start", item_id=self.item_id), port.Refusal)

    def open_card(self):
        """The id of the plan card that is shown now; self.shown: the run and the plan hash its row names."""
        self.press_start()
        self.assertTrue(until(lambda: self.view().open_cards), "no plan card")
        card, = self.view().open_cards
        # the window shows the card a moment before the service keeps the row the phone reads
        self.assertTrue(until(lambda: card in [row["card_id"] for row in self.host._card_rows()]), "no row for the phone")
        shown, = [row["text"] for row in self.host._card_rows() if row["card_id"] == card]
        head = shown.split("\n", 2)  # "plan <run>", the plan hash, then the text
        self.shown = (head[0].removeprefix("plan "), head[1])
        self.assertEqual(self.shown, ("item-" + self.item_id, HASH))
        return card

    # -- on the phone

    def steps(self, more=5):
        """Waits until the phone loop has made this many further whole steps."""
        end = self.host._counts["phone_steps"] + more
        self.assertTrue(until(lambda: self.host._counts["phone_steps"] >= end), "the phone loop stands still")

    def offers(self):
        return [body for body in self.phone.bodies("sendMessage") if "reply_markup" in body]

    def button(self, choice, nth=0):
        """What this button of the nth card message on the phone carries."""
        self.assertTrue(until(lambda: len(self.offers()) > nth), "no message with buttons left")
        row, = self.offers()[nth]["reply_markup"]["inline_keyboard"]
        return next(button["callback_data"] for button in row if button["callback_data"].endswith(":" + choice))

    def tap(self, uid, data, chat=CHAT):
        return press(uid, data, "cbq-%d" % uid, chat, sender={"id": chat, "is_bot": False})

    def answers(self, uid):
        return [body["text"] for body in self.phone.bodies("answerCallbackQuery")
                if body["callback_query_id"] == "cbq-%d" % uid]

    def tapped(self, uid, data):
        """Salih presses; the word the press was answered with."""
        self.phone.updates.append(self.tap(uid, data))
        self.assertTrue(until(lambda: self.answers(uid)), "press %d was never answered" % uid)
        word, = self.answers(uid)
        return word

    def confirmations(self):
        return [line for line in self.phone.lines if "(telefondan)" in line]

    def wait_told(self):
        """The one message that says what the phone decided."""
        self.assertTrue(until(self.confirmations), "the decision was never told")
        self.assertEqual(self.confirmations(), ["Onaylandı (telefondan): " + TITLE])

    # -- what was started

    def modes(self, mode):
        return [args for args in self.intake.calls if args["--mode"] == mode]

    def runs(self):
        """The run of each work child started; the sweep of a start is none."""
        return [argv[argv.index("--run") + 1] for argv in self.launch.calls if argv[argv.index("--mode") + 1] == "run"]

    def assert_nothing_done(self):
        self.assertEqual((self.modes("approve"), self.modes("reject"), self.runs(), self.confirmations()), ([], [], [], []))

    def assert_shown_plan_ran_once(self):
        """One yes and one work child, both for the card that was shown, and one message about it, some steps later too."""
        self.steps()
        self.assertEqual([(args["--run"], args["--plan-hash"]) for args in self.modes("approve")], [self.shown])
        self.assertEqual((self.modes("reject"), self.runs()), ([], [self.shown[0]]))
        self.wait_told()


class Ac8AcceptanceTest(BuiltHost, unittest.TestCase):
    def setUp(self):
        self.make_root()

    # -- the plan card

    def card_on_phone(self):
        """A plan card is opened at the PC, the switch goes on, and the card is on the phone; its id."""
        card, before = self.open_card(), len(self.offers())
        self.assertIsInstance(self.at_pc("phone_approve_on"), port.Command)
        self.assertEqual(self.button("a", before), card + ":a")
        return card

    def wait_run(self):
        self.assertTrue(until(self.runs), "the approved plan never started")

    def test_neg_no_button_while_the_switch_is_off(self):
        self.start_service()
        card = self.open_card()
        self.steps()
        self.assertEqual(self.offers(), [])
        word = self.tapped(1, card + ":a")
        self.assertEqual(word, talk_tg_in.STALE)
        self.assert_nothing_done()
        self.assertEqual(self.view().open_cards, {card})  # the refused press spent nothing: the card still waits
        self.assertIsInstance(self.at_pc("phone_approve_on"), port.Command)
        self.button("a")
        self.assertIsInstance(self.at_pc("phone_approve_off"), port.Command)
        self.assertEqual(self.tapped(2, self.button("a")), talk_tg_in.STALE)  # the button is there, the switch is off again
        self.assert_nothing_done()
        self.assertEqual(self.view().open_cards, {card})

    def test_neg_old_card_after_restart_refused(self):
        """The card was never answered: the restart alone ends it, and it turns the switch off."""
        self.start_service()
        old = self.card_on_phone()
        self.assertEqual(self.host.stop(5.0), "stopped")
        self.start_service()
        self.assertEqual(self.tapped(1, old + ":a"), talk_tg_in.STALE)
        new = self.open_card()
        self.steps()
        self.assertEqual(len(self.offers()), 1)  # only the old one: the switch did not stay on
        self.assertIsInstance(self.at_pc("phone_approve_on"), port.Command)
        self.assertEqual(self.button("a", 1), new + ":a")
        self.assertEqual(self.tapped(2, old + ":a"), talk_tg_in.STALE)  # so the card refuses, not the switch
        self.assert_nothing_done()
        self.assertEqual(self.view().open_cards, {new})

    def test_neg_an_old_press_after_a_restart_is_refused_with_a_word(self):
        """The card was answered before the restart: its button is still in the chat and approves nothing again."""
        self.start_service()
        old = self.card_on_phone()
        self.assertEqual(self.tapped(1, old + ":a"), "Onaylandı")
        self.wait_run()
        self.wait_told()
        self.assertEqual(self.host.stop(5.0), "stopped")
        self.start_service()
        self.assertIsInstance(self.at_pc("phone_approve_on"), port.Command)  # so the card refuses, not the switch
        self.assertEqual([self.tapped(2, old + ":a"), self.tapped(3, old + ":r")], [talk_tg_in.STALE] * 2)
        self.assert_shown_plan_ran_once()

    def test_neg_double_press_acts_once(self):
        self.start_service()
        data = self.card_on_phone() + ":a"
        self.phone.updates += [self.tap(1, data), self.tap(1, data), self.tap(2, data)]  # all in one answer of Telegram
        self.assertTrue(until(lambda: self.answers(1) and self.answers(2)), "a press was never answered")
        self.wait_run()
        self.assert_shown_plan_ran_once()
        self.assertEqual((self.answers(1), self.answers(2)), (["Onaylandı"], [talk_tg_in.STALE]))

    def test_neg_foreign_chat_ignored(self):
        self.start_service()
        data = self.card_on_phone() + ":a"
        before = len(self.phone.sent)
        self.phone.updates += [text(1, "durum", chat=FOREIGN), self.tap(2, data, chat=FOREIGN)]
        self.steps(20)
        self.assertEqual(self.phone.sent[before:], [])
        self.assert_nothing_done()
        self.phone.updates.append(text(3, "selam", chat=CHAT))  # the same intake still serves Salih
        self.assertTrue(until(lambda: "pong" in self.phone.lines), "Salih got no answer")
        self.assertEqual((self.asked("selam"), self.asked("durum"), self.answers(2)), (1, 0, []))
        self.assertEqual(self.tapped(4, data), "Onaylandı")
        self.wait_run()
        self.assert_shown_plan_ran_once()

    def test_neg_a_card_marked_secret_gets_no_button(self):
        self.start_service()
        card = self.open_card()
        row = self.host._starts._rows[card]
        self.assertIs(row["secret"], False)
        row["secret"] = True  # the switch is still off: no offer can be under way
        self.assertIsInstance(self.at_pc("phone_approve_on"), port.Command)
        self.steps()
        self.assertEqual(self.phone.lines, [])  # no message at all, so the card's words did not go out without buttons
        self.assertEqual(self.tapped(1, card + ":a"), talk_tg_in.STALE)
        self.assert_nothing_done()
        self.steps()
        self.assertEqual(self.phone.lines, [])
        row["secret"] = False
        self.assertEqual(self.button("a"), card + ":a")  # only the mark held it back

    def test_neg_a_card_without_reply_to_gets_no_button(self):
        """The record refuses the card's line, so there is nothing the card could stand under. A row that is shown always
        gets its reply_to from talk_tg_wire; the gate for a row without one is tested in tests.test_phone_card_source."""
        self.start_service()
        self.assertIsInstance(self.at_pc("phone_approve_on"), port.Command)
        record, refused = self.inner()._record, []
        real = record.append

        def append(key, row):
            if key.startswith("card-line:"):
                refused.append(key)
                return "failed"
            return real(key, row)
        with mock.patch.object(record, "append", append):
            self.press_start()
            self.assertTrue(until(lambda: refused), "no card was made")
            self.steps()
            self.assertEqual((self.view().open_cards, self.offers()), (frozenset(), []))
            self.assertEqual(self.tapped(1, refused[0].partition(":")[2] + ":a"), talk_tg_in.STALE)
            self.assert_nothing_done()

    def test_a_plan_is_approved_from_the_phone_once(self):
        self.start_service()
        card = self.card_on_phone()
        body, = self.offers()
        self.assertEqual((body["chat_id"], body["text"]), (CHAT, CARD))  # the plan whole, under its title
        (yes, no), = body["reply_markup"]["inline_keyboard"]
        self.assertEqual([(yes["text"], yes["callback_data"]), (no["text"], no["callback_data"])],
                         [("Onayla", card + ":a"), ("Reddet", card + ":r")])
        # the window's copy of the row carries both fields phone_card_source needs; the row the phone reads carries
        # only secret, and talk_tg_wire adds its own reply_to
        row, = [dict(r) for r in self.inner()._cards if r["card_id"] == card]
        self.assertEqual((row["reply_to"], row["secret"]), ("card-line:" + card, False))
        self.assertEqual(phone_card_source.card_for_reply([row], row["reply_to"], talk_redact.redact),
                         phone_card_source.PhoneCard(card, "plan", TITLE, False))
        self.assertEqual(self.tapped(1, card + ":a"), "Onaylandı")
        self.wait_run()
        self.wait_told()
        self.assertEqual([self.tapped(2, card + ":a"), self.tapped(3, card + ":r")], [talk_tg_in.STALE] * 2)
        self.assert_shown_plan_ran_once()
        self.assertEqual((self.view().open_cards, len(self.offers())), (frozenset(), 1))

    # -- the day

    def seed_day(self):
        """Jobs an earlier process ended: one the day before and two today; the day journal is all that is left."""
        deny_list(self, self.root)
        for back, title, ok in ((86_400, "Dünkü iş", True), (7200, "Tarif listesini gönder", True),
                                (3600, "Fatura özetini gönder", False)):
            old = job_sources.make(self.state, clock=lambda back=back: START_NOW - back)
            self.assertIsInstance(old, job_sources.Sources)
            self.assertIsNone(old.end(old.begin("send_to_phone", title, stoppable=True), ok))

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

        self.card_on_phone()  # the same running service, late in the evening
        self.assertEqual(self.tapped(4, self.button("a")), "Onaylandı")
        self.wait_run()
        self.assert_shown_plan_ran_once()
        self.assertEqual(self.view().open_cards, frozenset())
        self.assertEqual(host.stop(5.0), "stopped")
        self.assertEqual({body["chat_id"] for body in self.phone.bodies("sendMessage")}, {CHAT})


class Ac8CommandCardTest(BuiltHost, test_shell_card.Base):
    """The same service with the broker it makes itself; the command's own process is a fake that is never started."""

    def setUp(self):
        super().setUp()
        self.make_root()
        self.spawn = test_shell_card.EnvSpawn()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, name, value in ((service_host.cmd_run, "_spawn_owned", lambda *a, **kw: self.spawn(*a, **kw)),
                                    (service_host.dora_screen, "DENY_PATH", write_list(Path(tmp.name), SYNTH))):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def ask(self):
        """The brain tool's side on a thread; its answer lands in the list that comes back."""
        got, stop = [], threading.Event()
        client = card_command.make_client(str(self.state / "command_box"), clock=lambda: 999.0 if stop.is_set() else 0.0,
                                          sleep=lambda _s: stop.wait(0.01))
        asker = threading.Thread(target=lambda: got.append(client("Write-Output ok", "powershell", self.wd)))
        asker.start()
        self.addCleanup(asker.join, 10.0)
        self.addCleanup(stop.set)
        return got

    def test_neg_a_command_card_never_has_a_button(self):
        self.start_service(starts=lambda *args: service_host._work_starts(
            *args, spawn=self.intake, sense=room, every=0.01, command_every=0.01))
        self.assertIsInstance(self.at_pc("phone_approve_on"), port.Command)
        self.assertTrue(until(lambda: self.host._starts._commands._ready), "the broker never got ready")
        got = self.ask()
        self.assertTrue(until(lambda: self.view().open_cards), "no command card")
        card, = self.view().open_cards
        self.steps()
        self.assertEqual(self.offers(), [])
        self.assertEqual([self.tapped(1, card + ":a"), self.tapped(2, card + ":r")], [talk_tg_in.STALE] * 2)
        self.assertEqual((self.spawn.calls, got, self.view().open_cards), ([], [], {card}))
        self.press_start()  # a plan card beside it does reach the phone, and only that one
        plan = self.button("a").removesuffix(":a")
        self.steps()
        self.assertEqual((self.view().open_cards, len(self.offers())), ({card, plan}, 1))
        self.assertNotEqual(plan, card)
        self.assertIsInstance(self.at_pc("card_tap", card_id=card, choice="reject"), port.Command)
        self.assertTrue(until(lambda: got), "the PC could not answer the card")
        self.assertEqual((got, self.spawn.calls), ([card_command.Refused("rejected")], []))


if __name__ == "__main__":
    unittest.main()
