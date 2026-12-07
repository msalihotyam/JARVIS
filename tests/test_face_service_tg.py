"""TGWIRE1C: the service host turns Telegram on only through talk_tg_wire behind K24; fakes only, no socket."""
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import job_sources, talk_tg_wire
from jarvis.face import local_service, service_config, service_host
from tests.adversarial import each
from tests.test_face_service_host import Service, config, fakes
from tests.test_talk_tg_in import CHAT
from tests.test_talk_tg_wire import SECRET, FakeClient, Reader, no_socket, settle


class HostTgTest(unittest.TestCase):
    def setUp(self):
        no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.log, self.lines, self.seen, self.made, self.roots = Path(tmp.name), [], [], [], [], []
        self.stepped = threading.Event()
        (self.root / "talk" / "state").mkdir(parents=True)

    def client(self, getter, chat, broken=False):
        self.made.append(FakeClient(getter, chat, broken=broken))
        return self.made[-1]

    def start(self, cfg, reader, steps=None, block=None, **client_kw):
        def service(inbox, *_a, lock=None, **_k):
            self.seen.append(inbox)
            return Service(self.log, lock, "stopped")

        def phone_step(*args, **kw):
            (steps if steps is not None else []).append((args, kw))
            self.stepped.set()
            if block is not None:
                block.wait(10.0)
        parts, _ = fakes(self.log, service=service, secret_reader=reader, phone_step=phone_step, phone_interval=0.01)
        def make(getter, chat, store_root=None):
            self.roots.append(store_root)
            return self.client(getter, chat, **client_kw)
        with mock.patch("jarvis.talk_tg_wire.telegram_client.TelegramClient", make):
            host = service_host.build(self.root, cfg, parts)
            self.assertIsNone(host.start(say=self.lines.append))
        self.addCleanup(host.stop, 1.0)
        return host

    def test_off_keeps_todays_inbox_and_never_reads_the_store(self):
        for cfg, word in ((config(), "off"), (config(telegram_live=True), "chat"),
                          (config(telegram_live=True, telegram_chat=CHAT, telegram_enabled=True), "missing")):
            with self.subTest(word=word):
                self.seen.clear(), self.lines.clear()
                reader, steps, made = Reader(None if word == "missing" else SECRET), [], []
                real = local_service.Inbox

                def inbox():
                    made.append(real())
                    return made[-1]
                with mock.patch.object(local_service, "Inbox", inbox):
                    host = self.start(cfg, reader, steps)
                self.assertIs(type(self.seen[0]), local_service.Inbox)
                self.assertEqual(len(made), 1)
                self.assertIs(self.seen[0], made[0])
                self.assertIn("telegram: " + word, self.lines)
                self.assertEqual(reader.targets, ["telegram-bot"] if word == "missing" else [])
                status = host.status()
                self.assertEqual(status["telegram"], "off")
                self.assertEqual(status["counters"]["telegram_failed"], int(word != "off"))
                self.assertEqual(host.stop(1.0), "stopped")
                self.assertEqual(steps, [])
                self.assertFalse(self.stepped.is_set())
        self.assertEqual(self.made, [])

    def test_ignored_values_are_counted_and_the_service_still_starts(self):
        cfg = service_config.parse(b'{"telegram_live": "true", "telegram_chat": true}')
        host = self.start(cfg, Reader())
        counters = host.status()["counters"]
        self.assertEqual((counters["telegram_live_ignored"], counters["telegram_chat_ignored"]), (1, 1))
        self.assertIn("telegram: off", self.lines)

    def test_on_merges_the_inbox_and_starts_the_phone_copy(self):
        steps, reader = [], Reader()
        host = self.start(config(telegram_live=True, telegram_chat=CHAT), reader, steps)
        self.assertIs(type(self.seen[0]), service_host._Inbox)
        self.assertIn("telegram: on", self.lines)
        self.assertEqual((reader.targets, len(self.made)), (["telegram-bot"], 1))
        self.assertEqual(self.roots, [str(self.root / "data" / "talk_attachments")])  # upload stays inside the store
        self.assertEqual(host.status()["telegram"], "on")
        self.assertNotIn(SECRET, repr(self.lines) + repr(host.status()))
        self.assertTrue(self.stepped.wait(5.0))
        self.assertEqual(host.stop(1.0), "stopped")
        args, kw = steps[0]
        self.assertIs(type(args[2]), talk_tg_wire.Gate)
        self.assertIs(type(args[2].inner), job_sources.PhoneSends)
        self.assertIs(args[2].inner._client, self.made[0])
        self.assertEqual((args[4]["chat_id"], args[4]["enabled"]), (CHAT, True))
        self.assertIn("redact", kw)

    def test_a_raising_client_never_stops_the_pc_side(self):
        host = self.start(config(telegram_live=True, telegram_chat=CHAT), Reader(), broken=True)
        inbox = self.seen[0]
        inbox.put({"id": "pc1", "kind": "text", "text": "selam"})
        for _ in range(3):
            self.assertEqual([i["id"] for i in inbox.take(4)], ["pc1"])
            settle(host._tg["tg_inbox"])
        inbox.ack("pc1")
        self.assertEqual(inbox.take(4), [])
        self.assertGreater(len(self.made[0].calls), 0)

    def test_a_hung_get_updates_never_delays_pc_items_or_stop(self):
        host = self.start(config(telegram_live=True, telegram_chat=CHAT), Reader())
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def hung(method, body):
            entered.set()
            release.wait(10.0)
            return FakeClient.call(self.made[0], method, body)
        self.made[0].call = hung
        inbox = self.seen[0]
        inbox.put({"id": "pc1", "kind": "text", "text": "selam"})
        self.assertEqual([i["id"] for i in inbox.take(4)], ["pc1"])
        self.assertTrue(entered.wait(5.0))
        self.assertEqual([i["id"] for i in inbox.take(4)], ["pc1"])  # the fetch is still hung
        self.assertEqual(host.stop(1.0), "stopped")
        self.assertFalse(release.is_set())

    def test_a_hung_send_keeps_the_lock_until_the_sender_exits(self):
        block = threading.Event()
        host = self.start(config(telegram_live=True, telegram_chat=CHAT), Reader(), block=block)
        self.addCleanup(block.set)
        self.assertTrue(self.stepped.wait(5.0))
        self.assertEqual(host.stop(0.2), "still_running")
        self.assertNotIn("stop service", self.log)
        block.set()
        self.assertEqual(host.stop(5.0), "stopped")
        self.assertEqual(self.log.count("stop service"), 1)


class ConfigTgTest(unittest.TestCase):
    def test_valid_fields_and_soft_matrix(self):
        got = service_config.parse(b'{"telegram_live": true, "telegram_chat": 4242}')
        self.assertEqual((got.telegram_live, got.telegram_chat, got.telegram_live_ignored, got.telegram_chat_ignored),
                         (True, 4242, False, False))
        self.assertEqual(service_config.parse(b'{"telegram_chat": 4503599627370496}').telegram_chat, 2**52)

        def live(raw):
            got = service_config.parse(b'{"telegram_live": ' + raw + b"}")
            self.assertEqual((got.telegram_live, got.telegram_live_ignored), (False, raw != b"false"))
        each(self, [b'"true"', b"1", b"null", b"0", b"-1", b"false", b"[]", b"{}"], live)

        def chat(raw):
            got = service_config.parse(b'{"telegram_chat": ' + raw + b"}")
            self.assertEqual((got.telegram_chat, got.telegram_chat_ignored), (0, True))
        each(self, [b'"4242"', b"true", b"null", b"0", b"-1", b"1.0", b"4503599627370497", b"1152921504606846976"],
             chat)

    def test_other_rules_unchanged(self):
        self.assertEqual(service_config.parse(b'{"telegram_other": 1}'),
                         service_config.Refusal("unknown_key", "telegram_other"))
        self.assertEqual(service_config.parse(b'{"telegram_bot_' + b"tok" + b'en": "x"}').reason, "secret_in_config")
        self.assertEqual(service_config.parse(b'{"net": {"port": 1}}'), service_config.Refusal("bad_value", "net.port"))
        default = service_config.parse(b"{}")
        self.assertEqual((default.telegram_live, default.telegram_chat), (False, 0))


if __name__ == "__main__":
    unittest.main()
