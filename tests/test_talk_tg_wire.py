"""TGWIRE1C: talk_tg_wire builds the phone pieces only behind K24; fake client and fake store reader only."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import talk_redact, talk_tg_in, talk_tg_out, talk_tg_wire, telegram_client, telegram_token
from jarvis.face import local_service
from tests.adversarial import each, narrow_stdout
from tests.test_talk_tg_in import CHAT, text
from tests.test_talk_tg_out import reply

SECRET = "123456789:AAH" + "s3cretVALUE_never-shown" * 2
NOW = NS(now=lambda: 1700000000)


def no_socket(case):
    """Any real socket use fails the test; the fake client never needs one."""
    trip = mock.Mock(side_effect=AssertionError("socket opened"))
    for target in ("socket.socket.connect", "socket.create_connection", "socket.getaddrinfo"):
        patcher = mock.patch(target, trip)
        patcher.start()
        case.addCleanup(patcher.stop)
    return trip


class Reader:
    def __init__(self, answer=SECRET):
        self.answer, self.targets = answer, []

    def __call__(self, target):
        self.targets.append(target)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


class FakeClient:
    """Stands in for TelegramClient(getter, chat): getUpdates answers from a list, sends are recorded."""

    def __init__(self, getter, chat, updates=(), send=None, broken=False):
        self.getter, self.chat, self.updates, self.calls = getter, chat, list(updates), []
        self.send, self.broken = send or (lambda: telegram_client.Ok({})), broken

    def call(self, method, body):
        self.calls.append((method, dict(body)))
        if self.broken:
            raise RuntimeError(SECRET)  # even a hostile error text must not leak
        if method == "getUpdates":
            return telegram_client.Ok([u for u in self.updates if u["update_id"] >= body["offset"]])
        return self.send()

    def sends(self):
        return [body for method, body in self.calls if method == "sendMessage"]


def cfg(live=True, chat=CHAT):
    return NS(telegram_live=live, telegram_chat=chat)


class Base(unittest.TestCase):
    def setUp(self):
        self.trip = no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "talk" / "state").mkdir(parents=True)

    def build(self, config=None, reader=None, **client_kw):
        made = []

        def client(getter, chat):
            made.append(FakeClient(getter, chat, **client_kw))
            return made[-1]
        got = talk_tg_wire.build(self.root, config or cfg(), reader or Reader(), keyed=local_service.KeyedFile,
                                 clock=NOW, client=client)
        return got, made


class BuildTest(Base):
    def test_matrix_is_off_except_the_one_valid_case(self):
        def live(value):
            reader = Reader()
            got, made = self.build(cfg(live=value), reader)
            self.assertEqual((got, reader.targets, made), (talk_tg_wire.Off("off"), [], []))
        each(self, ["true", 1, None, 0, -1, 2**60, False, 1.0, [], {}], live)

        def chat(value):
            reader = Reader()
            got, made = self.build(cfg(chat=value), reader)
            self.assertEqual((got, reader.targets, made), (talk_tg_wire.Off("chat"), [], []))
        each(self, ["true", None, 0, -1, 2**52 + 1, 2**60, True, False, 4242.0, "4242"], chat)

        reader = Reader(None)  # True with no secret in the store
        self.assertEqual(self.build(reader=reader), (talk_tg_wire.Off("missing"), []))
        self.assertEqual(reader.targets, ["telegram-bot"])

        reader = Reader()
        got, made = self.build(reader=reader)
        self.assertEqual(sorted(got), sorted(talk_tg_wire.KEYS))
        self.assertEqual((reader.targets, len(made), got["client"] is made[0]), (["telegram-bot"], 1, True))
        self.assertEqual((got["chat_id"], made[0].chat, made[0].getter()), (CHAT, CHAT, SECRET))
        self.assertIs(got["redact"], talk_redact.redact)
        self.assertIs(type(got["tg_inbox"]), talk_tg_in.TgInbox)
        self.assertIs(type(got["delivery_log"]), local_service.KeyedFile)
        self.assertEqual(self.build(cfg(chat=2**52))[0]["chat_id"], 2**52)

    def test_store_refusals_name_the_reason_only(self):
        cases = [(RuntimeError(SECRET), "read_error"), (None, "missing"), ("short", "malformed"), (b"x", "malformed")]
        for answer, reason in cases:
            with self.subTest(reason=reason):
                got, made = self.build(reader=Reader(answer))
                self.assertEqual((got, made), (talk_tg_wire.Off(reason), []))
                self.assertNotIn(SECRET, repr(got))

    def test_missing_pieces_and_hostile_input_never_raise(self):
        reader = Reader()
        for keyed, clock in ((None, NOW), (local_service.KeyedFile, None), (local_service.KeyedFile, object())):
            got = talk_tg_wire.build(self.root, cfg(), reader, keyed=keyed, clock=clock, client=FakeClient)
            self.assertEqual(got, talk_tg_wire.Off("failed"))
        self.assertEqual(reader.targets, [])

        class Hostile:
            def __getattr__(self, _name):
                raise RuntimeError(SECRET)
        each(self, [None, object(), 5, "x"],
             lambda c: self.assertEqual(talk_tg_wire.build(self.root, c, Reader()), talk_tg_wire.Off("off")))
        self.assertEqual(talk_tg_wire.build(self.root, Hostile(), reader), talk_tg_wire.Off("failed"))
        self.assertEqual(reader.targets, [])

        def boom(*_a):
            raise RuntimeError(SECRET)
        for client in (boom, lambda *_a: None):
            got = talk_tg_wire.build(self.root, cfg(), Reader(), keyed=local_service.KeyedFile, clock=NOW, client=client)
            self.assertEqual(got, talk_tg_wire.Off("failed"))
        got = talk_tg_wire.build(self.root, cfg(), Reader(), keyed=boom, clock=NOW, client=FakeClient)
        self.assertEqual(got, talk_tg_wire.Off("failed"))

    def test_default_client_is_built_without_any_network(self):
        got = talk_tg_wire.build(self.root, cfg(), Reader(), keyed=local_service.KeyedFile, clock=NOW)
        self.assertIs(type(got["client"]), telegram_client.TelegramClient)
        self.trip.assert_not_called()

    def test_secret_never_in_repr_or_output(self):
        with narrow_stdout() as out:
            got, made = self.build()
            shown = repr(got) + str(got) + repr(made[0].getter) + repr(vars(got["tg_inbox"]))
        out.flush()
        self.assertNotIn(SECRET, shown + out.buffer.getvalue().decode("cp1252"))
        self.assertTrue(telegram_token.well_formed(SECRET))


class OffsetFileTest(Base):
    def test_load_save_and_missing_folder(self):
        store = talk_tg_wire.OffsetFile(self.root / "talk" / "state" / "o.txt")
        self.assertIsNone(store.load())
        self.assertTrue(store.save("7"))
        self.assertEqual(store.load(), "7")
        self.assertFalse(talk_tg_wire.OffsetFile(self.root / "nope" / "o.txt").save("7"))


class FlowTest(Base):
    def test_one_text_is_one_item_and_the_same_update_never_comes_twice(self):
        got, made = self.build(updates=[text(5, "merhaba")])
        pc = local_service.Inbox()
        merged = talk_tg_in.MergedInbox(pc, got["tg_inbox"])
        items = merged.take(4)
        self.assertEqual([(i["id"], i["text"]) for i in items], [("tg.5", "merhaba")])
        self.assertTrue(merged.ack(items[0]["id"]))
        self.assertEqual(merged.take(4), [])  # the client still offers update 5: below the stored offset
        again, _ = self.build(updates=[text(5, "merhaba")])  # a restart reads the stored offset
        self.assertEqual(again["tg_inbox"].take(4), [])

    def test_a_reply_is_sent_once_and_a_failed_send_is_not_retried(self):
        settings = {"enabled": True, "chat_id": CHAT}
        for send, name in ((lambda: telegram_client.Ok({}), "ok"),
                           (lambda: telegram_client.Failed("network"), "failed")):
            with self.subTest(send=name):
                for path in (self.root / "talk" / "state").glob("telegram_delivery*"):
                    path.unlink()
                got, made = self.build(send=send)
                for _ in range(3):
                    talk_tg_out.step([reply(1)], got["delivery_log"], got["client"], NOW, settings,
                                     redact=got["redact"])
                self.assertEqual([b["text"] for b in made[0].sends()], ["cevap"])

    def test_the_copy_passes_redaction(self):
        got, made = self.build()
        talk_tg_out.step([reply(1, "anahtar " + SECRET)], got["delivery_log"], got["client"], NOW,
                         {"enabled": True, "chat_id": CHAT}, redact=got["redact"])
        self.assertNotIn(SECRET, repr(made[0].calls))

    def test_a_client_that_always_raises_leaves_the_pc_side_working(self):
        got, made = self.build(broken=True)
        pc = local_service.Inbox()
        merged = talk_tg_in.MergedInbox(pc, got["tg_inbox"])
        pc.put({"id": "pc1", "kind": "text", "text": "selam"})
        for _ in range(3):
            items = merged.take(4)
            self.assertEqual([i["id"] for i in items], ["pc1"])
        self.assertIsNone(merged.ack(items[0]["id"]))  # Inbox.ack answers None; the item is gone
        self.assertEqual(merged.take(4), [])
        self.assertGreaterEqual(got["tg_inbox"].counts["client_raised"], 3)
        self.assertNotIn(SECRET, repr(got["tg_inbox"].counts))


if __name__ == "__main__":
    unittest.main()
