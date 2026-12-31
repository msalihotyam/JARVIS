"""TGWIRE1C: talk_tg_wire builds the phone pieces only behind K24; fake client and fake store reader only."""
import base64
import dataclasses
import io
import json
import os
import random
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import contracts, conv_job_source, job_sources, job_stop, talk_attach_index, talk_redact, talk_tg_in
from jarvis import talk_tg_out, talk_tg_wire
from jarvis import studio_deps, studio_xlsx, telegram_client, telegram_offset, telegram_out, telegram_token, tg_status
from jarvis.face import local_service, md_blocks, tg_render
from tests.adversarial import each, narrow_stdout
from tests.test_talk_tg_in import CHAT, text
from tests.test_talk_tg_out import BIG, CHART, PNG, Log, reply

SECRET = "123456789:AAH" + "s3cretVALUE_never-shown" * 2
NOW = NS(now=lambda: 1700000000)


class SpeechRedactorTest(unittest.TestCase):
    def test_the_accessor_is_the_phone_redactor(self):  # SPEAKPORT1U K41-d
        self.assertIs(talk_tg_wire.speech_redactor(), talk_redact.redact)


def no_socket(case):
    """Any real socket use fails the test; the fake client never needs one."""
    trip = mock.Mock(side_effect=AssertionError("socket opened"))
    for target in ("socket.socket.connect", "socket.create_connection", "socket.getaddrinfo"):
        patcher = mock.patch(target, trip)
        patcher.start()
        case.addCleanup(patcher.stop)
    case.addCleanup(trip.assert_not_called)  # runs after the patches are gone: no socket in the whole test
    return trip


def settle(inbox):
    """Waits for one full intake round started after this call (TGINTAKE1); a closed inbox: joins its thread."""
    thread = getattr(inbox, "_thread", None)
    if thread is None:
        return
    if getattr(inbox, "_closed", False):
        thread.join(5.0)
        return
    start = inbox.rounds
    for _ in range(500):
        if inbox.rounds >= start + 2 or not thread.is_alive():
            return
        inbox._wake.set()
        threading.Event().wait(0.01)


def drain(inbox):
    inbox.take(4)
    settle(inbox)
    return inbox.take(4)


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
        if method not in telegram_client.ALLOWED_METHODS:  # as the real client: nothing leaves
            return telegram_client.Refused("method_not_allowed")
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
        if type(got) is dict:  # TGWIREFLAKE1: close before tmp.cleanup (LIFO); a GC finalizer is too late on Windows
            self.addCleanup(got["tg_inbox"].close)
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
        self.assertIs(type(got["tg_inbox"]), talk_tg_wire.Background)
        self.assertIs(type(got["tg_inbox"].inner), talk_tg_in.TgInbox)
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
            shown = repr(got) + str(got) + repr(made[0].getter) + repr(vars(got["tg_inbox"])) + repr(vars(got["tg_inbox"].inner))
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
        store.close()
        self.assertFalse(store.save("8"))
        self.assertEqual(store.load(), "7")

    def leftovers(self):
        return sorted(p.name for p in (self.root / "talk" / "state").iterdir() if p.name.endswith(".tmp"))

    def test_save_never_follows_or_leaves_a_temp_file(self):
        state = self.root / "talk" / "state"
        (state / "o.txt.tmp").write_text("keep", encoding="utf-8")  # the old fixed temp name
        store = talk_tg_wire.OffsetFile(state / "o.txt")
        self.assertTrue(store.save("9"))
        self.assertEqual(((state / "o.txt.tmp").read_text(encoding="utf-8"), store.load()), ("keep", "9"))
        self.assertEqual(self.leftovers(), ["o.txt.tmp"])
        (state / "d").mkdir()
        self.assertFalse(talk_tg_wire.OffsetFile(state / "d").save("9"))  # replace onto a folder fails
        self.assertEqual(self.leftovers(), ["o.txt.tmp"])
        target = state / "big.txt"
        target.write_text("x" * 1000, encoding="utf-8")
        try:
            os.symlink(target, state / "link.txt")
        except (OSError, NotImplementedError):
            self.skipTest("no symlink right on this machine; the folder cases above still ran")
        self.assertRaises(OSError, talk_tg_wire.OffsetFile(state / "link.txt").load)
        self.assertTrue(talk_tg_wire.OffsetFile(state / "link.txt").save("3"))  # replaces the link itself
        self.assertEqual((target.read_text(encoding="utf-8"), os.path.islink(state / "link.txt")), ("x" * 1000, False))

    def test_load_needs_a_small_regular_file(self):
        state = self.root / "talk" / "state"
        (state / "d").mkdir()
        self.assertRaises(OSError, talk_tg_wire.OffsetFile(state / "d").load)
        limit = telegram_offset.MAX_STATE_CHARS
        self.assertEqual(limit, 64)
        (state / "o.txt").write_text("7" * limit, encoding="utf-8")
        self.assertEqual(talk_tg_wire.OffsetFile(state / "o.txt").load(), "7" * limit)
        (state / "o.txt").write_text("7" * (limit + 1), encoding="utf-8")
        self.assertRaises(ValueError, talk_tg_wire.OffsetFile(state / "o.txt").load)


class FlowTest(Base):
    def test_one_text_is_one_item_and_the_same_update_never_comes_twice(self):
        got, made = self.build(updates=[text(5, "merhaba")])
        pc = local_service.Inbox()
        merged = talk_tg_in.MergedInbox(pc, got["tg_inbox"])
        self.assertEqual(merged.take(4), [])  # the fetch runs off this thread
        settle(got["tg_inbox"])
        items = merged.take(4)
        self.assertEqual([(i["id"], i["text"]) for i in items], [("tg.5", "merhaba")])
        self.assertTrue(merged.ack(items[0]["id"]))
        settle(got["tg_inbox"])  # TGINTAKE1: the intake round saves the offset after the worker ack
        self.assertEqual(drain(merged), [])  # the client still offers update 5: below the stored offset
        tg = got["tg_inbox"]
        with tg._round_lock:  # no round in flight: one fetch per finished round (talk_tg_wire.py:242, :293)
            self.assertEqual(len([c for c in made[0].calls if c[0] == "getUpdates"]), tg.rounds)  # TGINTAKE1: rounds poll
            self.assertGreaterEqual(tg.rounds, 2)
        again, made = self.build(updates=[text(5, "merhaba")])  # a restart reads the stored offset
        self.assertEqual(drain(again["tg_inbox"]), [])
        self.assertEqual(made[0].calls[0][1]["offset"], 6)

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
        self.assertEqual([b["text"] for b in made[0].sends()], [talk_tg_out.HELD_LINE])
        self.assertNotIn(SECRET, repr(made[0].calls))

    def test_a_client_that_always_raises_leaves_the_pc_side_working(self):
        got, made = self.build(broken=True)
        pc = local_service.Inbox()
        merged = talk_tg_in.MergedInbox(pc, got["tg_inbox"])
        pc.put({"id": "pc1", "kind": "text", "text": "selam"})
        for _ in range(3):
            items = merged.take(4)
            self.assertEqual([i["id"] for i in items], ["pc1"])
            settle(got["tg_inbox"])
        self.assertIsNone(merged.ack(items[0]["id"]))  # Inbox.ack answers None; the item is gone
        self.assertEqual(merged.take(4), [])
        self.assertGreaterEqual(got["tg_inbox"].counts["client_raised"], 3)
        self.assertNotIn(SECRET, repr(got["tg_inbox"].counts))

    def test_a_hung_fetch_never_blocks_take_and_nothing_comes_after_close(self):
        got, made = self.build(updates=[text(5, "merhaba", chat=CHAT + 1)])  # skipped update: would save offset 6
        entered, release, real = threading.Event(), threading.Event(), made[0].call
        self.addCleanup(release.set)

        def hung(method, body):
            entered.set()
            release.wait(10.0)
            return real(method, body)
        made[0].call = hung
        inbox = got["tg_inbox"]
        self.assertEqual(inbox.take(4), [])
        self.assertTrue(entered.wait(5.0))
        self.assertEqual((inbox.take(4), inbox.take(4)), ([], []))  # no second fetch while one hangs
        self.assertEqual(len(made[0].calls), 0)
        inbox.close()
        release.set()
        settle(inbox)
        self.assertEqual((inbox.take(4), inbox.ack("tg.5")), ([], False))
        self.assertEqual(len(made[0].calls), 1)
        self.assertFalse((self.root / "talk" / "state" / talk_tg_wire.OFFSET_NAME).exists())

    def test_gate_refuses_every_call_after_halt(self):
        got, made = self.build()
        halt = threading.Event()
        gate = talk_tg_wire.Gate(got["client"], halt)
        self.assertEqual(gate.call("sendMessage", {"text": "a"}), telegram_client.Ok({}))
        halt.set()
        self.assertEqual(gate.call("sendMessage", {"text": "b"}), telegram_client.Refused("stopped"))
        self.assertEqual([b["text"] for b in made[0].sends()], ["a"])

    def test_a_halted_log_leaves_queued_replies_unsent_for_the_next_start(self):
        got, made = self.build()
        halt = threading.Event()
        settings = {"enabled": True, "chat_id": CHAT}
        halt.set()
        talk_tg_out.step([reply(1), reply(2)], talk_tg_wire.Gate(got["delivery_log"], halt),
                         talk_tg_wire.Gate(got["client"], halt), NOW, settings, redact=got["redact"])
        self.assertEqual((made[0].sends(), got["delivery_log"].read()), ([], []))
        talk_tg_out.step([reply(1), reply(2)], got["delivery_log"], got["client"], NOW, settings,
                         redact=got["redact"])  # the next start sends both
        self.assertEqual([b["text"] for b in made[0].sends()], ["cevap", "cevap"])


class StatusTest(Base):
    """TGSTATUSWIRE1 on the real TgInbox, offset file and intake file: rounds are driven by hand, no thread."""

    BRAIN = "phone item that must reach the brain"
    ANSWER = "Şu an açık iş: 1\n- yanıt: 1 sürüyor"

    def wire(self, updates, jobs="real", halt=None, send=None, root=None):
        """(slot, client) as the service builds them; jobs: its one Sources with a running brain turn."""
        if jobs == "real":
            marks = NS(append=lambda root_id: None, load=set)
            jobs = job_sources.Sources(job_stop.make_engine(marks, 5.0, clock=lambda: 1.0), lambda: 1700000000)
            self.assertIs(type(jobs.begin("brain_turn", "gizli başlık", stoppable=False)), str)
        made = []

        def client(getter, chat):
            made.append(FakeClient(getter, chat, updates=updates, send=send))
            return made[-1]
        got = talk_tg_wire.build(root or self.root, cfg(), Reader(), keyed=local_service.KeyedFile, clock=NOW,
                                 client=client, jobs=jobs, halt=halt)
        self.assertIs(type(got), dict)
        self.addCleanup(got["tg_inbox"].close)
        return got["tg_inbox"], made[0]

    def offset(self):
        path = self.root / "talk" / "state" / talk_tg_wire.OFFSET_NAME
        return telegram_offset.load_state(path.read_text(encoding="utf-8")) if path.exists() else 0

    def said(self, client):
        return [body["text"] for body in client.sends()]

    def test_neg_other_chat_gets_no_status(self):
        bot = {"from": {"id": CHAT, "is_bot": True}}
        slot, client = self.wire([text(5, "durum", chat=CHAT + 1), text(6, "durum", ctype="group"),
                                  text(7, "durum", **bot)])
        slot._round()
        slot._round()
        self.assertEqual((self.said(client), slot._admitted), ([], {}))

    def test_neg_replayed_update_answers_once(self):
        updates = [text(4, self.BRAIN), text(5, "durum")]  # 4 stays unanswered: the offset cannot pass 5
        slot, client = self.wire(updates)
        for _ in range(3):
            slot._round()
        self.assertEqual(self.said(client), [self.ANSWER])
        slot.close()
        again, client = self.wire(updates)  # a restart: Telegram delivers both again
        again._round()
        again._round()
        self.assertEqual((self.said(client), list(again._admitted)), ([], [4]))

    def test_neg_two_rounds_at_once_answer_once(self):
        entered, release, sent = threading.Event(), threading.Event(), []

        def slow():
            sent.append(1)
            entered.set()
            release.wait(10.0)
            return telegram_client.Ok({})
        self.addCleanup(release.set)
        slot, client = self.wire([text(5, "durum")], send=slow)
        threads = [threading.Thread(target=slot._round) for _ in range(2)]
        threads[0].start()
        self.assertTrue(entered.wait(10.0))
        threads[1].start()  # the second caller arrives between the claim and the end of the send
        release.set()
        for thread in threads:
            thread.join(10.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual((len(sent), self.said(client)), (1, [self.ANSWER]))

    def test_neg_failed_send_is_not_retried(self):
        def boom():
            raise OSError("down")
        for uid, send in ((5, boom), (15, lambda: telegram_client.Failed("network")),
                          (25, lambda: telegram_client.Refused("http"))):
            with self.subTest(uid):
                slot, client = self.wire([text(uid, "durum")], send=send)
                for _ in range(3):
                    slot._round()
                self.assertEqual(self.said(client), [self.ANSWER])
                self.assertEqual((self.offset(), slot._admitted), (uid + 1, {}))
                slot.close()

    def test_neg_ack_that_raises_after_the_send_gives_no_second_answer(self):
        slot, client = self.wire([text(5, "durum")])
        with mock.patch.object(slot.inner, "ack", side_effect=OSError("disk")):
            slot._round()
            slot._round()
        self.assertEqual((self.said(client), self.offset()), ([self.ANSWER], 0))
        slot._round()
        self.assertEqual((self.said(client), self.offset()), ([self.ANSWER], 6))

    def test_neg_nothing_is_sent_before_the_claim_is_saved(self):
        slot, client = self.wire([text(5, "durum")])
        for keep in (mock.Mock(return_value=False), mock.Mock(side_effect=OSError("disk"))):
            with mock.patch.object(slot._intake, "keep", keep):
                slot._round()
            self.assertEqual((self.said(client), self.offset()), ([], 0))
        slot._round()
        self.assertEqual((self.said(client), self.offset()), ([self.ANSWER], 6))

    def test_neg_status_text_never_reaches_brain(self):
        asks = ["durum", "/durum", "Durum?", "Ne yapıyorsun?"]
        slot, client = self.wire([text(uid, body) for uid, body in enumerate(asks, 5)])
        slot._round()
        self.assertEqual((slot._admitted, self.offset()), ({}, 9))
        slot._round()
        self.assertEqual(slot._admitted, {})
        self.assertEqual(self.said(client), [self.ANSWER] * 4)

    def test_neg_stopped_service_sends_nothing(self):
        halt = threading.Event()
        slot, client = self.wire([text(5, "durum")], halt=halt)
        halt.set()
        slot._round()
        self.assertEqual((self.said(client), slot._admitted), ([], {}))
        slot.close()
        slot, client = self.wire([text(9, "durum")], halt=threading.Event())
        slot.close()  # closed before the round: not even decided
        slot._round()
        self.assertEqual(self.said(client), [])

    def test_neg_no_job_title_and_no_failure_text_leaves(self):
        slot, client = self.wire([text(5, "durum")])
        slot._round()
        self.assertEqual(self.said(client), [self.ANSWER])  # the running job is titled "gizli başlık"
        slot.close()
        slot, client = self.wire([text(15, "durum")], jobs=None)
        slot._round()
        self.assertEqual(self.said(client), [tg_status.UNKNOWN])
        slot.close()
        slot, client = self.wire([text(25, "durum")])
        with mock.patch.object(job_sources.Sources, "jobs", side_effect=RuntimeError(SECRET)):
            slot._round()
        self.assertEqual(self.said(client), [tg_status.UNKNOWN])

    def test_neg_a_raising_answer_does_not_stop_the_round(self):
        inner = NS(take=lambda limit: [{"id": "tg.5", "kind": "text", "text": "durum", "handle": 5},
                                       {"id": "tg.6", "kind": "text", "text": "selam", "handle": 6}], ack=mock.Mock())
        slot = talk_tg_wire.Background(inner, NS(close=lambda: None), busy=mock.Mock(),
                                       status=mock.Mock(side_effect=RuntimeError(SECRET)))
        slot._round()
        self.assertEqual((list(slot._admitted), inner.ack.mock_calls), ([6], [mock.call(5)]))

    def test_plain_text_still_reaches_brain(self):
        bodies = ["selam", "projenin durumu nedir", "durum raporu yaz", "/durumlar"]
        slot, client = self.wire([text(uid, body) for uid, body in enumerate(bodies, 5)])
        slot._round()
        self.assertEqual([it["text"] for it in slot._admitted.values()], bodies)
        self.assertEqual((self.said(client), self.offset()), ([], 0))

    def test_without_a_status_source_the_text_is_held(self):
        inner = NS(take=lambda limit: [{"id": "tg.5", "kind": "text", "text": "durum", "handle": 5}], ack=mock.Mock())
        slot = talk_tg_wire.Background(inner, NS(close=lambda: None), busy=mock.Mock())
        slot._round()
        self.assertEqual((list(slot._admitted), slot._busy.called, inner.ack.called), ([5], False, False))

    def test_status_answered_while_brain_is_busy(self):
        full = [text(uid, self.BRAIN) for uid in range(1, talk_tg_wire.INTAKE_BOUND + 1)]
        slot, client = self.wire(full + [text(8, "durum"), text(9, "bir soru daha")])
        slot._round()
        self.assertEqual(list(slot._admitted), [1, 2, 3, 4])  # the brain has acked none of them
        self.assertEqual(sorted(self.said(client)), sorted([talk_tg_wire.BUSY, self.ANSWER]))
        self.assertEqual(self.offset(), 0)  # still waits for the held ones
        for uid in range(1, 5):
            self.assertIs(slot.ack(uid), True)
        slot._round()
        self.assertEqual((self.offset(), len(self.said(client))), (10, 2))

    def test_the_intake_thread_answers_by_itself(self):
        slot, client = self.wire([text(5, "durum")])
        self.assertEqual(drain(slot), [])
        self.assertEqual((self.said(client), self.offset()), ([self.ANSWER], 6))


class WireStoppedTest(unittest.TestCase):
    """JOBSRC2B F1: the wire hands the worker's stop record to the inbox source, once."""

    def test_wire_passes_the_worker_stop_check(self):
        source = Path(talk_tg_wire.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count("stopped=worker.stopped"), 1)
        self.assertEqual(source.count("work.MediaSource("), 1)


class Uploads:
    """A client whose upload is recorded with the file's bytes at that moment."""

    def __init__(self, result=lambda: telegram_client.Ok({})):
        self.result, self.got, self.calls = result, [], []

    def upload(self, method, chat_id, path, name):
        self.got.append((method, chat_id, Path(path).read_bytes(), name, Path(path).parent))
        return self.result()

    def call(self, method, body):
        if method not in telegram_client.ALLOWED_METHODS:  # as the real client: nothing leaves
            return telegram_client.Refused("method_not_allowed")
        self.calls.append(body["text"])
        return telegram_client.Ok({})


def gate(shown):
    """The answer of the outbound text gate to one string."""
    return telegram_out.build_request({"chat_id": CHAT, "kind": "text", "text": shown}, CHAT)


class PicturesTest(unittest.TestCase):
    """TGPHOTO1: the pictures port over tg_render and sendPhoto; every doubt is None or False."""

    def setUp(self):
        self.trip = no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.halt, self.client, self.blocks = threading.Event(), Uploads(), []

    def pics(self, render=None, client=None, **kw):
        def fake(block):
            self.blocks.append(block)
            return PNG
        return talk_tg_wire.Pictures(client or self.client, talk_redact.redact, lambda: self.folder, self.halt,
                                     parse=md_blocks.parse, render=render or fake, **kw)

    def test_neg_photo_over_10_mib_not_sent(self):
        self.assertEqual(telegram_client.UPLOAD_CAPS["sendPhoto"], 10 * 1024 * 1024)
        with mock.patch.dict(telegram_client.UPLOAD_CAPS, {"sendPhoto": len(PNG)}):
            self.assertEqual(self.pics().draw(CHART), PNG)
            over = self.pics(render=lambda _b: PNG + b"x")
            self.assertIsNone(over.draw(CHART))
            log = Log()
            talk_tg_out.step([reply(1, CHART)], log, self.client, NOW, {"enabled": True, "chat_id": CHAT},
                             redact=talk_redact.redact, pictures=over)
        self.assertEqual((self.client.got, self.client.calls), ([], [talk_tg_out.CHART_LINE]))

    def test_neg_a_refusing_raising_or_odd_renderer_gives_none(self):
        def boom(_block):
            raise RuntimeError(CHART)
        for render in (lambda _b: tg_render.Refused("timeout"), boom, lambda _b: None, lambda _b: "png",
                       lambda _b: bytearray(PNG)):
            self.assertIsNone(self.pics(render=render).draw(CHART))

    def test_neg_only_one_whole_chart_or_table_is_drawn(self):
        wide = "| " + " | ".join("abcdefghijklmnopqrstuvwxyz") + " |\n" + "| --- " * 26 + "|\n"
        many = BIG + "\n" + "\n".join(f"| k{n} | 1 | x |" for n in range(5000))
        for source in ("düz metin", "```py\nx\n```", CHART + "\n" + CHART, CHART + "\nson", "", None, 7, b"x",
                       "```chart\n{}\n```", CHART[:-4], many, wide + "| 1 |\n" * 5000):
            self.assertIsNone(self.pics().draw(source), str(source)[:80])
        self.assertEqual(self.blocks, [])
        doc = md_blocks.parse(CHART)
        for change in ({"truncated": True}, {"refused": "internal"}):
            with mock.patch.object(md_blocks, "parse", return_value=dataclasses.replace(doc, **change)):
                self.assertIsNone(self.pics().draw(CHART))
        self.assertEqual(self.blocks, [])

    def test_neg_a_secret_only_the_picture_would_show_is_not_drawn(self):
        key = "sk-ant-api03-" + "A" * 40
        split = key[:4] + "**" + key[4:9] + "**" + key[9:]
        escaped = "".join(f"\\u{ord(c):04x}" for c in key)
        sources = [BIG.replace("Kalem 7", split), BIG.replace("| Ad |", f"| {split} |"),
                   BIG.replace("Kalem 7", "pass`word`: hunter2xyz"),  # short enough for a picture
                   CHART.replace("Ciro", escaped), CHART.replace('"a"', f'"{escaped}"'),
                   CHART.replace('"s"', f'"{escaped}"'),
                   CHART.replace('"title"', f'"range_label":"{escaped[:240]}","title"')]
        for source in sources:
            self.assertIs(talk_redact.redact(source).flagged, False, source[:80])  # the source alone looks clean
            self.assertIsNone(self.pics().draw(source), source[:80])
        self.assertEqual(self.blocks, [])
        self.assertEqual([self.pics().draw(source) for source in (CHART, BIG)], [PNG, PNG])

    def answer_with(self, title):
        """The text and picture traffic of one reply whose chart has this title (JSON source form)."""
        client = Uploads()
        log = Log()
        talk_tg_out.step([reply(1, CHART.replace("Ciro", title))], log, client, NOW, {"enabled": True, "chat_id": CHAT},
                         redact=talk_redact.redact, pictures=self.pics(client=client))
        return len(client.got), client.calls

    def test_neg_link_text_the_text_gate_refuses_is_not_drawn(self):
        forms = ["a.md", "evil.com/x", "https://evil.com/x", "www.evil.com", "10.0.0.1", "api.telegram.org",  # CDX F1
                 "12345678:" + "A" * 35,
                 "mailto:x", "host:8080", "evil\u3002com", "evil.\\u200bcom", "ev\u0131l.\\u0063om", "bak evil.com iyi"]

        def check(title):
            shown = md_blocks.parse(CHART.replace("Ciro", title)).blocks[0].title
            self.assertIs(type(gate(shown)), telegram_out.Refusal)
            self.assertIsNone(self.pics().draw(CHART.replace("Ciro", title)))
            got, calls = self.answer_with(title)
            self.assertEqual((got, calls), (0, [talk_tg_out.LINK_MARK]))
        each(self, forms, check)
        self.assertEqual(self.blocks, [])

    def test_neg_a_link_in_any_drawn_string_stops_the_picture(self):
        for source in (CHART.replace('"a"', '"evil.com"'), CHART.replace('"s"', '"evil.com"'),
                       CHART.replace('"title"', '"range_label":"evil.com","title"'),
                       BIG.replace("Kalem 7", "evil.com"), BIG.replace("| Ad |", "| evil.com |"),
                       BIG.replace("Kalem 7", "evil**.com**")):
            self.assertNotIn(source, (CHART, BIG))
            self.assertIsNone(self.pics().draw(source), source[:80])
        self.assertEqual(self.blocks, [])

    def test_text_the_gate_lets_through_is_still_drawn(self):
        for title in ("Dora Holding", "Toplam: 5", "Saat 15:00", "Ciro 1.250,50 TL", "3.5 puan"):  # gate has no name rule
            self.assertIs(type(gate(title)), telegram_out.Request, title)
            self.assertEqual(self.pics().draw(CHART.replace("Ciro", title)), PNG, title)
            self.assertEqual(self.answer_with(title)[0], 1, title)
        self.assertEqual(self.pics().draw(CHART.replace('"title"', '"headline":1234567890,"title"')), PNG)

    def test_neg_text_the_gate_would_clean_is_not_drawn(self):
        # the gate judges a text without its invisible characters; the picture would show it with them, turned round
        key = ("sk-ant-api03-" + "A" * 40)[::-1]
        for word in ("\u202e9cba/em.t", "\u202emoc.1a", "\u2067\u202emoc.1a\u2069", "Ciro \u202e" + key, "Ci\u200bro",
                     "Ci\u00adro", "\u200fCiro"):
            self.assertIs(type(gate(word)), telegram_out.Request, ascii(word))
            for old in ('"Ciro"', '"a"', '"s"'):
                source = CHART.replace(old, json.dumps(word))
                self.assertNotEqual(source, CHART)
                self.assertIsNone(self.pics().draw(source), ascii((old, word)))
            ranged = CHART.replace('"title"', '"range_label":' + json.dumps(word) + ',"title"')
            self.assertIsNone(self.pics().draw(ranged), ascii(word))
        self.assertEqual(self.blocks, [])

    def test_neg_key_shaped_text_is_not_drawn(self):
        self.assertIsNone(self.pics().draw(CHART.replace("Ciro", "\\u0073k-ant-api03-" + "A" * 40)))
        self.assertEqual(self.blocks, [])

    def test_neg_the_folder_is_asked_before_every_write(self):
        with tempfile.TemporaryDirectory() as other, tempfile.TemporaryDirectory() as temp:
            now = [self.folder]
            pics = talk_tg_wire.Pictures(self.client, talk_redact.redact, lambda: now[0], self.halt,
                                         parse=md_blocks.parse, render=lambda _block: PNG)
            self.assertIs(pics.send(PNG, CHAT), True)
            now[0] = None  # no checked folder: mkstemp(dir=None) would write into TEMP
            with mock.patch.object(tempfile, "tempdir", temp), \
                    mock.patch("jarvis.talk_tg_wire.tempfile.mkstemp", side_effect=AssertionError("written")) as made:
                self.assertIs(pics.send(PNG, CHAT), False)
            self.assertFalse(made.called)
            now[0] = Path(other)
            self.assertIs(pics.send(PNG, CHAT), True)
            self.assertEqual([got[-1] for got in self.client.got], [self.folder, Path(other)])

    def test_neg_after_halt_nothing_is_drawn_or_sent(self):
        self.halt.set()
        self.assertIsNone(self.pics().draw(CHART))
        self.assertIs(self.pics().send(PNG, CHAT), False)
        self.assertEqual((self.blocks, self.client.got), ([], []))

    def test_neg_only_ok_is_sent_and_no_file_stays(self):
        def boom():
            raise OSError("x")
        for result, want in ((lambda: telegram_client.Ok({}), True), (lambda: None, False), (lambda: True, False),
                             (lambda: telegram_client.Refused("timeout"), False), (boom, False)):
            client = Uploads(result)
            self.assertIs(self.pics(client=client).send(PNG, CHAT), want)
            self.assertEqual(client.got, [("sendPhoto", CHAT, PNG, "resim.png", self.folder)])  # one try
            self.assertEqual(list(self.folder.iterdir()), [])
        self.assertIs(self.pics().send("text", CHAT), False)
        self.assertEqual((self.client.got, list(self.folder.iterdir())), ([], []))

    def test_neg_a_missing_folder_is_false_and_a_held_file_keeps_the_answer(self):
        with mock.patch.object(os, "unlink", side_effect=PermissionError("x")):
            self.assertIs(self.pics().send(PNG, CHAT), True)
        lost = talk_tg_wire.Pictures(self.client, talk_redact.redact, lambda: self.folder / "yok", self.halt,
                                     parse=md_blocks.parse, render=tg_render.render)
        self.assertIs(lost.send(PNG, CHAT), False)
        self.assertEqual(len(self.client.got), 1)

    def test_the_upload_goes_through_the_job_gate(self):
        seen = []

        def gate(text, send):
            seen.append(text)
            return send(text)
        self.assertIs(self.pics(jobs=NS(send_to_phone=gate)).send(PNG, CHAT), True)
        self.assertEqual((seen, len(self.client.got)), (["resim"], 1))
        shut = NS(send_to_phone=lambda _text, _send: job_sources.Refused("busy"))
        self.assertIs(self.pics(jobs=shut).send(PNG, CHAT), False)
        self.assertEqual(len(self.client.got), 1)

    def test_a_real_chart_and_table_reach_the_client_as_png(self):
        pics = self.pics(render=lambda block: tg_render.render(block, timeout_s=60.0))
        got = talk_tg_out.step([reply(1, "Rapor\n\n" + BIG + "\n\n" + CHART)], Log(), self.client, NOW,
                               {"enabled": True, "chat_id": CHAT}, redact=talk_redact.redact, pictures=pics)
        self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
        self.assertEqual([one[2][:8] for one in self.client.got], [b"\x89PNG\r\n\x1a\n"] * 2)
        self.assertEqual(self.client.calls, ["Rapor\n\n[tablo: yukarıda, 2. resim]\n\n[grafik: yukarıda, 1. resim]"])
        self.assertEqual(list(self.folder.iterdir()), [])
        self.trip.assert_not_called()

    def told(self, answer):
        """What the phone gets for answer through step and the real renderer: (sent texts, number of pictures)."""
        client = Uploads()
        pics = self.pics(client=client, render=lambda block: tg_render.render(block, timeout_s=60.0))
        got = talk_tg_out.step([reply(1, answer)], Log(), client, NOW, {"enabled": True, "chat_id": CHAT},
                               redact=talk_redact.redact, pictures=pics)
        self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
        return client.calls, len(client.got)

    def test_neg_a_table_over_the_caps_is_as_before(self):
        def grid(cols, rows):
            line = "| **a** " + "| b " * (cols - 1) + "|"
            return "\n".join([line, "| --- " * cols + "|"] + [line] * rows)
        for cols, rows, photos in ((8, 2, 1), (9, 2, 0), (2, 40, 1), (2, 41, 0)):
            texts, got = self.told(grid(cols, rows))
            self.assertEqual(got, photos, (cols, rows))
            self.assertEqual("".join(texts), "[tablo: yukarıda, 1. resim]" if photos else grid(cols, rows))

    def test_a_bold_cell_table_is_drawn(self):
        for cell, seen in (("**Toplam**:", "Toplam:"), ("**1.250** TL", "1.250 TL"), ("(**x**)", "(x)"),
                           ("`2*3*4`", "2*3*4"), ("echo `date`", "echo date"), ("**a** ve `b`", "a ve b"),
                           ("✅ **ödendi**", "✓ ödendi"), ("✅\ufe0f", "✓")):
            for old in ("Kalem 7 ", "Durum"):
                self.blocks.clear()
                self.assertEqual(self.pics().draw(BIG.replace(old, cell + " ")), PNG, (old, cell))
                block = self.blocks[0]
                self.assertIn(seen, ["".join(i.text for i in c) for row in (block.header, *block.rows) for c in row])
        texts, photos = self.told(BIG.replace("Kalem 7 ", "**Kalem** `7` ✅ "))  # the real renderer
        self.assertEqual((texts, photos), (["[tablo: yukarıda, 1. resim]"], 1))

    def test_neg_stars_that_may_be_no_mark_keep_the_text(self):
        for cell in ("2**3**4", "x **2**3", "x**2** y", "**.py,**.md", "**/a/**", "**/*.py, src/**", "**C:\\a\\**", "***x***"):
            self.assertIsNone(self.pics().draw(BIG.replace("Kalem 7 ", cell + " ")), cell)
        self.assertEqual(self.blocks, [])

    def test_a_long_cell_is_elided_not_refused(self):
        cells = ("Ödeme 14 Ocak 2027 tarihine kadar bekliyor", "Bankadan IBAN'ı sor, tutar 12.450 TL, sonra 3. şubeyi ara")
        body = "| İş | Not |\n| --- | --- |\n| " + " | ".join(cells) + " |"
        head = BIG.replace("| Tutar |", "| Tutar (KDV ve kargo dahil) |")
        for table in (body, head):
            texts, photos = self.told("Özet:\n\n" + table)
            self.assertEqual((photos, "".join(texts)), (1, "Özet:\n\n[tablo: yukarıda, 1. resim]"))
        for cell in ("x" * 25, "a" * 20 + " `" + "b" * 5 + "`", "ş" * 25, "kısa\u2028" + "x" * 25,
                     "x" * 25 + "\u2029kısa", "x" * 22 + "->" + "y", "x" * 23 + "🔴🔴"):  # what is cut off is not drawn
            for old in ("Kalem 7 ", "Durum"):
                self.assertEqual(self.pics().draw(BIG.replace(old, cell + " ")), PNG, (old, cell))
        for cell in ("x" * 21 + "->" + "yy", "🔴" + "x" * 30):  # what is left still has to be drawable
            self.assertIsNone(self.pics().draw(BIG.replace("Kalem 7 ", cell + " ")), cell)

    def test_a_long_line_is_counted_as_it_is_elided(self):
        for cell in ("W" * 25, "W" * 200, "bir iki üç dört beş altı yedi"):
            block = md_blocks.parse("\n".join(["| a " * 8 + "|", "| --- " * 8 + "|"] + [f"| {cell} " * 8 + "|"] * 9)).blocks[0]
            height = int.from_bytes(tg_render.render(block, timeout_s=60.0)[20:24], "big")
            self.assertIs(talk_tg_wire._whole(block), True, cell)
            with mock.patch.object(talk_tg_wire, "PIC_HEIGHT", height - 1):
                self.assertIs(talk_tg_wire._whole(block), False, cell)

    def test_neg_a_table_its_picture_would_not_hold_whole_is_not_drawn(self):
        link = "[fatura](https://ornek.test/f/12)"
        for cell in ("x" * 24 + "**y**", "a b\t" * 6 + "z", "🟢" * 25, link, "![plan](https://ornek.test/p.png)"):
            for old in ("Kalem 7 ", "Durum"):
                self.assertIsNone(self.pics().draw(BIG.replace(old, cell + " ")), (old, cell))
        self.assertEqual(self.blocks, [])

    def test_a_table_its_picture_holds_whole_is_drawn(self):
        for cell in ("x" * 24, "x" * 24 + "\u2028" + "y" * 24, "₺ → ✓ Şğıİ €", "",
                     "x" * 24 + "\ufdd0" + "y" * 24):
            self.assertEqual(self.pics().draw(BIG.replace("Kalem 7 ", cell + " ")), PNG, cell)

    def test_neg_a_table_with_a_character_the_font_lacks_is_not_drawn(self):
        for cell in ("❌ iptal", "🔴", "日本", "█", "⚠️", "\u200b", "\xad", "\ufdfd"):
            self.assertIsNone(self.pics().draw(BIG.replace("Kalem 7 ", cell + " ")), ascii(cell))
        texts, photos = self.told(BIG.replace("Kalem 7 ", "❌ "))
        self.assertEqual((photos, "".join(texts).count("❌")), (0, 1))
        body = "| İş | Not |\n| --- | --- |\n| ❌ | Bankadan IBAN'ı sor, tutar 12.450 TL, sonra 3. şubeyi ara |"
        texts, photos = self.told(body + "\n\nara\n\n" + BIG + "\n\n" + CHART)  # the others stay pictures, well numbered
        self.assertEqual(photos, 2)
        self.assertEqual("".join(texts), body + "\n\nara\n\n[tablo: yukarıda, 2. resim]\n\n[grafik: yukarıda, 1. resim]")

    def test_neg_a_table_with_characters_the_font_joins_to_an_arrow_is_not_drawn(self):
        for cell in ("A->B", "a <- b", "a=>b", "-->", "<--", "<->", "<==", "<=>", "==>", "x\x9cy"):
            self.assertIsNone(self.pics().draw(BIG.replace("Kalem 7 ", cell + " ")), ascii(cell))
        self.assertIsNone(self.pics().draw(BIG.replace("| Durum |", "| A->B |")))
        for cell in ("a - b", "<= 5", ">= 5", "!=", "==", "2x3", "A→B"):
            self.assertIsNotNone(self.pics().draw(BIG.replace("Kalem 7 ", cell + " ")), ascii(cell))

    def test_every_character_the_check_lets_through_has_a_glyph_no_wider_than_counted(self):
        code = (
            "import sys; from pathlib import Path; sys.path.insert(0, '.')\n"
            "from PySide6.QtGui import QFont, QFontDatabase, QFontMetricsF, QGuiApplication\n"
            "from jarvis import talk_tg_wire as w; from jarvis.face import tg_render\n"
            "app = QGuiApplication([]); fonts = Path(tg_render.__file__).with_name('fonts')\n"
            "for n in ('Inter-Regular.ttf', 'Inter-SemiBold.ttf'): QFontDatabase.addApplicationFont(str(fonts / n))\n"
            "for weight in ('Normal', 'Medium', 'DemiBold'):\n"
            "    font = QFont('Inter'); font.setPixelSize(24); font.setWeight(getattr(QFont.Weight, weight))\n"
            "    have = QFontMetricsF(font)\n"
            "    for c in map(chr, range(32, 0x3000)):\n"
            "        if w._PIC_CHARS.fullmatch(c) and not (\n"
            "                have.inFontUcs4(ord(c)) and have.horizontalAdvance(c) <= w._advance(c)):\n"
            "            print(weight, hex(ord(c)))\n"
            "print('done')\n")
        got = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                             cwd=Path(talk_tg_wire.__file__).parents[1], env={**os.environ, "QT_QPA_PLATFORM": "offscreen"})
        self.assertEqual(got.stdout.split(), ["done"], got.stderr[-500:])

    def test_neg_a_table_with_a_cell_the_markup_changes_is_not_drawn(self):
        for cell in ("2*3*4=24", "5*x + 3*y", "(a)*(b)*(c)", "*.py,*.md", "__init__.py", "__init__", "\\\\srv\\dosya", "C:\\*.txt",
                     "`f **b** c` 2**3**4", "2*3*4 [ *y* ](bad)", "ls *log*", "*not*",
                     "a\\|b", "C:\\dir", "__Toplam__:", "``a``", "~~eski~~ *yeni*", "`a` ve \\`b\\`", "\\*x\\*"):
            self.assertIsNone(self.pics().draw(BIG.replace("Kalem 7 ", cell + " ")), cell)
        for cell in ("a_b_c", "5 * 3 * 2", "~~eski~~", "***", "\"a\", b"):
            self.assertEqual(self.pics().draw(BIG.replace("Kalem 7 ", cell + " ")), PNG, cell)

    def test_a_header_is_drawn_as_written(self):
        def table(*head):
            return "| " + " | ".join(head) + " |\n| --- | --- |\n| 1 | 2 |"
        for head in (("mW", "MW"), ("MW", "mW"), ("ı", "I"), ("İ", "i"), ("SIFIR", "sıfır"), ("ß", "SS"),
                     ("Ay", "Satış"), ("I", "İ"), ("MW", "KW"), ("", "2026")):
            self.blocks.clear()
            self.assertEqual(self.pics().draw(table(*head)), PNG, head)
            self.assertEqual(tuple("".join(part.text for part in cell) for cell in self.blocks[0].header), head)
        for head in ("| mW | MW |", "| Ay | Satış |"):
            texts, photos = self.told(BIG.replace("| Ad | Tutar |", head))
            self.assertEqual((texts, photos), (["[tablo: yukarıda, 1. resim]"], 1))

    def test_neg_a_header_the_markup_changes_keeps_the_text(self):
        for head in ("*A*", "a\\|b", "2**3**4", "__init__"):
            big = BIG.replace("| Ad |", f"| {head} |")
            self.assertIsNone(self.pics().draw(big), head)
        texts, photos = self.told(big)
        self.assertEqual(("".join(texts), photos), (big, 0))

    def test_neg_a_cell_is_compared_in_its_own_place(self):
        rows = "| A | B |\n| --- | --- |\n| {} | {} |\n| 1 | 2 |"
        doc = md_blocks.parse(rows.format("x", "y"))
        for source in (rows.format("y", "x"), rows.format("x", "z"), rows.format("x", "y") + "\n| 3 | 4 |"):
            self.assertIs(talk_tg_wire._written(source, doc.blocks[0]), False)  # the first has the same totals
        self.assertIs(talk_tg_wire._written(rows.format("x", "y"), doc.blocks[0]), True)

    def test_neg_a_csv_row_unlike_its_header_is_not_drawn(self):
        for name, mark in (("csv", ","), ("TSV", "\t")):
            for row in ("1,2,LOST", "1", "1,2,", '"1,5",2', '"1",2'):
                self.assertIsNone(self.pics().draw(f"```{name}\nA,B\n1,2\n{row}\n```".replace(",", mark)), (name, row))
            self.assertEqual(self.pics().draw(f"```{name}\nA,B\n1,2\n\n3,4\n```".replace(",", mark)), PNG)

    def test_neg_halt_while_the_job_gate_waits_uploads_nothing(self):
        def gate(text, send):
            self.halt.set()
            return send(text)
        self.assertIs(self.pics(jobs=NS(send_to_phone=gate)).send(PNG, CHAT), False)
        self.assertEqual((self.client.got, list(self.folder.iterdir())), ([], []))

    def test_a_picture_file_left_behind_goes_at_the_next_start(self):
        with mock.patch.object(os, "unlink", side_effect=PermissionError("x")):
            self.pics().send(PNG, CHAT)
        others = {"tgphoto-notlar.png", "tgphoto-abcdefgh.txt", "resim.png"}
        for name in others:
            (self.folder / name).write_bytes(b"x")
        self.assertEqual(len(list(self.folder.iterdir())), 4)
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("x")):
            talk_tg_wire.sweep_pictures(self.folder)  # still held: no error
        talk_tg_wire.sweep_pictures(self.folder)
        self.assertEqual({one.name for one in self.folder.iterdir()}, others)

    def test_neg_a_repeated_sweep_removes_nothing_more(self):
        pics = self.pics()
        with mock.patch.object(os, "unlink", side_effect=PermissionError("x")):
            pics.send(PNG, CHAT)
        [left] = self.folder.iterdir()
        pics.sweep()
        self.assertFalse(left.exists())
        left.write_bytes(b"x")  # the same name again, from another host
        pics.sweep()
        self.assertTrue(left.exists())

    def test_neg_a_second_start_during_a_send_ends_as_not_sent(self):
        def gate(text, send):
            talk_tg_wire.sweep_pictures(self.folder)  # takes the waiting file: the reply keeps its text
            return send(text)
        self.assertIs(self.pics(jobs=NS(send_to_phone=gate)).send(PNG, CHAT), False)
        self.assertEqual((self.client.got, list(self.folder.iterdir())), ([], []))

    def test_an_ordinary_table_of_40_rows_stays_a_picture(self):
        rows = ["| Tarih | Açıklama | Tutar |", "| --- | --- | --- |"]
        rows += [f"| {n % 28 + 1:02}.03.2026 | elektrik faturası | 1.250,00 TL |" for n in range(40)]
        texts, photos = self.told("\n".join(rows))
        self.assertEqual((photos, texts), (1, ["[tablo: yukarıda, 1. resim]"]))

    def test_neg_a_table_too_tall_for_the_picture_is_not_drawn(self):
        def grid(cols, rows, cell):
            line = "| " + " | ".join([cell] * cols) + " |"
            return "\n".join(["| " + " | ".join(["a"] * cols) + " |", "| --- " * cols + "|"] + [line] * rows)
        self.assertEqual(self.pics().draw(grid(3, 40, "x" * 12)), PNG)  # 40 rows of one line each
        self.assertEqual(self.pics().draw(grid(8, 11, "W" * 24)), PNG)  # 112 + 11 * (52 + 5 * 30)
        self.blocks.clear()
        for cols, rows, cell in ((8, 12, "W" * 24), (8, 40, "bir iki üç dört beş altı"), (3, 40, "x\u2028y"),
                                 (2, 40, "\ufdd1".join("abc")), (1, 5, "\r".join("x" * 80))):
            self.assertIsNone(self.pics().draw(grid(cols, rows, cell)), (cols, rows))
        self.assertEqual(self.blocks, [])
        self.assertGreaterEqual(talk_tg_wire._pieces("abc", 0), 3)  # a very narrow column: the count still ends

    def test_the_picture_is_never_taller_than_the_check_counts(self):
        words = "| WWWWWWWW WWWWWWWW WWWWW | @%@%@%@%@%@%@%@%@%@%@%@% | ŞĞÜÖİÇŞĞÜÖİÇ |" + " bir iki üç dört |" * 5
        table = "\n".join([words, "| --- " * 8 + "|"] + [words] * 9)
        block = md_blocks.parse(table).blocks[0]
        with mock.patch.object(talk_tg_wire, "PIC_HEIGHT", 0):
            self.assertIs(talk_tg_wire._whole(block), False)
        png = tg_render.render(block, timeout_s=60.0)
        height = int.from_bytes(png[20:24], "big")
        self.assertIs(talk_tg_wire._whole(block), True)
        with mock.patch.object(talk_tg_wire, "PIC_HEIGHT", height - 1):
            self.assertIs(talk_tg_wire._whole(block), False)

    def test_the_table_numbers_are_the_renderers(self):
        wire = talk_tg_wire
        self.assertEqual((wire.PIC_LINE_CHARS, wire.PIC_WIDTH, wire.PIC_HEIGHT, wire.PIC_HEAD, wire.PIC_ROW, wire.PIC_LINE),
                         (tg_render.ELIDE, tg_render.WIDTH, tg_render.MAX_HEIGHT, tg_render.HEAD, tg_render.ROW,
                          tg_render.LINE))
        for cell in ("a\r\nb", "a\rb", "a\nb", "a\u2028b", "a\u2029b", "a\ufdd0b", "a\ufdd1b", "a\x0bb", "a\x85b"):
            self.assertEqual(wire._PIC_BREAK.split(cell), tg_render._lines(cell), ascii(cell))
        one = tg_render.render(md_blocks.parse("| a |\n| --- |\n| b |").blocks[0], timeout_s=60.0)
        self.assertEqual(int.from_bytes(one[20:24], "big"), wire.PIC_PAD * 2 + wire.PIC_HEAD + wire.PIC_ROW)


KEY = "sk-ant-api03-" + "A" * 40
FONT = "\uff2d\uff33 \uff30\u30b4\u30b7\u30c3\u30af"


def pack(parts):
    """A .docx or .xlsx container of these parts."""
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as file:
        for name, body in parts.items():
            file.writestr(name, body)
    return raw.getvalue()


def docx(body="<w:p><w:r><w:t>Aylık ra</w:t></w:r><w:r><w:t>por</w:t></w:r></w:p>", **more):
    """The parts Word files have, by hand: python-docx is not installed where the suite runs."""
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    office = "http://schemas.openxmlformats.org/"
    parts = {
        "[Content_Types].xml": f'{head}<Types xmlns="{office}package/2006/content-types"/>',
        "_rels/.rels": f'{head}<Relationships><Relationship Id="rId1" Type="{office}x" Target="word/document.xml"/>'
                       "</Relationships>",
        "word/document.xml": f'{head}<w:document xmlns:w="{office}wordprocessingml/2006/main"><w:body>{body}</w:body>'
                             "</w:document>",
        "word/_rels/document.xml.rels": f'{head}<Relationships><Relationship Id="rId9" TargetMode="External" '
                                        'Target="https://example.com/satis?id=7"/></Relationships>',
        "word/theme/theme1.xml": f'{head}<a:theme><a:font script="Jpan" typeface="{FONT}"/></a:theme>',
        "docProps/core.xml": f"{head}<cp:coreProperties><dc:title>Rapor</dc:title></cp:coreProperties>",
        "docProps/thumbnail.jpeg": b"\xff\xd8\xff\xe0 picture"}
    return pack({**parts, **more})


WEB = "application/vnd.openxmlformats-officedocument.wordprocessingml.webSettings+xml"


def _python_docx():
    """[Content_Types].xml as python-docx 1.2.0 saves a new document (its default template's parts)."""
    office = "application/vnd.openxmlformats-officedocument."
    kinds = [("customXml/itemProps1", office + "customXmlProperties+xml"),
             ("docProps/app", office + "extended-properties+xml"),
             ("docProps/core", "application/vnd.openxmlformats-package.core-properties+xml"),
             ("word/document", office + "wordprocessingml.document.main+xml"),
             *((f"word/{part}", f"{office}wordprocessingml.{part}+xml")
               for part in ("fontTable", "numbering", "settings", "styles")),
             ("word/stylesWithEffects", "application/vnd.ms-word.stylesWithEffects+xml"),
             ("word/theme/theme1", office + "theme+xml"), ("word/webSettings", WEB)]
    return ("<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\n"
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="jpeg" ContentType="image/jpeg"/>'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            + "".join(f'<Override PartName="/{part}.xml" ContentType="{kind}"/>' for part, kind in kinds) + "</Types>")


PYTHON_DOCX = _python_docx()


def reform(raw, note=b"", more=b"", front=b"", gap=b"", behind=b""):
    """The same container with a member's note, a member's extra field, or bytes before, between or behind; every
    offset is right, so an ordinary reader opens it."""
    with zipfile.ZipFile(io.BytesIO(raw)) as file:
        infos = file.infolist()
        bodies = [file.read(info) for info in infos]
    new = io.BytesIO(front)
    new.seek(0, 2)
    with zipfile.ZipFile(new, "a", zipfile.ZIP_DEFLATED) as file:
        for info, body in zip(infos, bodies):
            info.comment, info.extra = note, more
            file.writestr(info, body)
            if gap:
                file.fp.write(gap)
                file.start_dir = file.fp.tell()
    return new.getvalue() + behind


class DocumentsTest(unittest.TestCase):
    """TGDOC1: the documents port over the output folder and sendDocument; every doubt is False and no upload."""

    def setUp(self):
        no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.out, self.store = Path(tmp.name), Path(tmp.name) / "out", Path(tmp.name) / "store"
        self.out.mkdir()
        self.store.mkdir()
        self.halt, self.client = threading.Event(), Uploads()

    def docs(self, client=None, redact=talk_redact.redact, **kw):
        return talk_tg_wire.Documents(client or self.client, redact, self.out, self.store, self.halt, **kw)

    def sent(self, name, raw, **kw):
        (self.out / name).write_bytes(raw)
        got = self.docs(**kw).send(name, CHAT)
        self.assertEqual(list(self.store.iterdir()), [])
        return got

    def reply(self, *names, docs=None):
        """One reply that names these files goes through the real send path; the texts and uploads it made."""
        talk_tg_out.step([reply(1)], Log(), self.client, NOW, {"enabled": True, "chat_id": CHAT},
                         redact=talk_redact.redact, names=lambda _key: names, documents=docs or self.docs())
        return self.client.calls, [(got[0], got[3]) for got in self.client.got]

    def test_neg_path_outside_output_folder_refused(self):
        (self.root / "gizli.md").write_bytes(b"x")
        (self.out / "alt").mkdir()
        (self.out / "alt" / "a.md").write_bytes(b"x")
        outside = str(self.root / "gizli.md")
        for name in ("../gizli.md", "..\\gizli.md", outside, outside.replace("\\", "/"), "alt/a.md", "alt\\a.md",
                     "/gizli.md", "\\\\127.0.0.1\\c$\\a.md", "//?/" + outside, "C:gizli.md", "a.md:b.md"):
            with mock.patch.object(os, "lstat", side_effect=AssertionError("path touched")) as look:
                self.assertIs(self.docs().send(name, CHAT), False, name)
            look.assert_not_called()  # refused by the name alone
        self.assertEqual(self.client.got, [])

    def test_neg_missing_file_sends_names_only(self):
        self.assertEqual(self.reply("yok.md"), (["cevap\nDosya: yok[.]md"], []))

    def test_neg_file_over_20_mib_not_sent(self):
        self.assertEqual(telegram_client.UPLOAD_CAPS["sendDocument"], 20 * 1024 * 1024)
        with open(self.out / "big.md", "wb") as file:
            os.truncate(file.fileno(), 20 * 1024 * 1024 + 1)
        with mock.patch.object(talk_tg_wire, "_doc_text", side_effect=AssertionError("read whole")) as look:
            self.assertIs(self.docs().send("big.md", CHAT), False)
        look.assert_not_called()
        with mock.patch.dict(telegram_client.UPLOAD_CAPS, {"sendDocument": 4}):
            self.assertEqual((self.sent("a.md", b"12345"), self.sent("a.md", b"1234")), (False, True))

    def test_neg_an_odd_name_is_refused(self):
        class Text(str):
            pass
        (self.out / "a.md").write_bytes(b"x")
        for name in (Text("a.md"), None, 7, b"a.md", ["a.md"], "", "a", ".md", "a.MD", "a.exe", "a.md.exe", "a.md ",
                     "a.md\n", "a\n.md", "a\x00.md", "a*.md", "CON", "x" * 96 + ".md"):
            self.assertIs(self.docs().send(name, CHAT), False, repr(name)[:80])
        self.assertEqual(self.client.got, [])
        self.assertIs(self.docs().send("a.md", CHAT), True)

    def test_neg_a_link_or_a_swapped_file_is_refused(self):
        (self.out / "a.md").write_bytes(b"x")
        (self.out / "b.md").write_bytes(b"y")
        real, other = os.lstat(self.out / "a.md"), os.lstat(self.out / "b.md")
        link = NS(st_mode=stat.S_IFLNK | 0o777, st_ino=real.st_ino, st_dev=real.st_dev)
        self.assertTrue(os.path.samestat(link, real))  # only the kind of file differs
        for seen in (link, other):
            with mock.patch.object(os, "lstat", return_value=seen):
                self.assertIs(self.docs().send("a.md", CHAT), False)
        self.assertEqual(self.client.got, [])
        self.assertIs(self.docs().send("a.md", CHAT), True)

    def test_neg_an_empty_file_is_not_sent(self):
        self.assertIs(self.sent("a.md", b""), False)
        self.assertEqual(self.client.got, [])

    def test_neg_a_key_in_a_file_holds_it_back(self):
        code = "".join(f"&#{ord(c)};" for c in KEY)
        runs = f"<w:p><w:r><w:t>{KEY[:9]}</w:t></w:r><w:r><w:t>{KEY[9:]}</w:t></w:r></w:p>"
        files = [("a.csv", f"ad;{KEY}\n"), ("a.md", f"x\n{KEY}\n"), ("a.html", f"<p>{KEY}</p>"),
                 ("b.html", f"<p>{KEY[:9]}<b>{KEY[9:]}</b></p>"), ("c.html", f"<p>{code}</p>"),
                 ("d.html", f"<a title='{code}'>x</a>"), ("e.html", f"<p>x</p><!-- {KEY} -->"),
                 ("a.svg", f"<svg><text>{KEY}</text></svg>"), ("f.md", f"\ufeff{KEY}")]
        for name, body in files:
            self.assertIs(self.sent(name, body.encode()), False, name)
        for name, raw in (("a.docx", docx(runs)), ("b.docx", docx(f"<w:p><w:r><w:t>{code}</w:t></w:r></w:p>")),
                          ("c.docx", docx(**{"docProps/core.xml": f"<a><b>{KEY}</b></a>"})),
                          ("d.docx", docx(**{"word/_rels/document.xml.rels": f'<a Target="{KEY}"/>'})),
                          ("e.docx", docx(**{"docProps/app.xml": f"<a><x>ab1</x><y>{KEY}</y></a>"})),
                          ("a.xlsx", pack({"xl/worksheets/sheet1.xml": f"<c><v>{KEY}</v></c>"}))):
            self.assertIs(self.sent(name, raw), False, name)
        self.assertEqual(self.client.got, [])

    def test_neg_a_file_the_filter_cannot_read_is_held_back(self):
        one = "<a>x</a>"
        for name, raw in (("a.md", b"\xff\xfea\x00"), ("a.html", b"\xe7"), ("a.docx", b"not a zip"),
                          ("b.docx", docx(**{"word/vba.bin": b"x"})), ("c.docx", docx("<!-- x -->")),
                          ("d.docx", docx("<![CDATA[x]]>")), ("e.docx", docx(**{"word/styles.xml": b"\xe7"})),
                          ("f.docx", docx()[:-30])):
            self.assertIs(self.sent(name, raw), False, name)
        self.assertEqual(self.client.got, [])
        whole = {"xl/workbook.xml": one, "xl/styles.xml": one}
        with mock.patch.multiple(talk_tg_wire, DOC_PARTS=2, DOC_UNPACKED=16):
            self.assertIs(self.sent("a.xlsx", pack(whole)), True)
        for cap in ({"DOC_PARTS": 1}, {"DOC_UNPACKED": 15}):
            with mock.patch.multiple(talk_tg_wire, **cap):
                self.assertIs(self.sent("a.xlsx", pack(whole)), False, cap)
        with mock.patch.object(talk_tg_wire, "DOC_TEXT", 4):
            self.assertEqual((self.sent("a.md", b"12345"), self.sent("a.md", b"1234")), (False, True))
            self.assertIs(self.sent("a.docx", docx()), False)
            with mock.patch.object(talk_tg_wire, "_Page", side_effect=AssertionError("parsed")) as page:
                self.assertIs(self.sent("a.html", b"<b>12"), False)
            page.assert_not_called()  # refused before it is parsed
        self.assertEqual((talk_tg_wire.DOC_PARTS, talk_tg_wire.DOC_UNPACKED, talk_tg_wire.DOC_TEXT),
                         (1000, 32 * 2**20, 4 * 2**20))

    def test_neg_only_a_plain_clean_answer_of_the_filter_counts(self):
        def boom(_text):
            raise RuntimeError(KEY)
        for flt in (lambda _t: talk_redact.Refusal("too_long"), lambda _t: NS(flagged=0), lambda _t: NS(flagged=None),
                    lambda _t: None, boom):
            self.assertIs(self.sent("a.md", b"x", redact=flt), False)
        # a file that gives no text is held back whatever the filter says about nothing
        self.assertIs(self.sent("a.docx", docx(**{"word/x.bin": b"x"}), redact=lambda _t: NS(flagged=False)), False)
        self.assertEqual(self.client.got, [])

    def test_only_the_exact_theme_font_is_left_out_of_the_screened_text(self):
        for value, clean in ((FONT, True), (FONT + "x", False)):
            raw = docx(**{"word/theme/theme1.xml": f'<a:font typeface="{value}"/>'})
            self.assertIs(self.sent("a.docx", raw), clean, ascii(value))
        self.assertIs(self.sent("b.docx", docx(f"<w:p><w:r><w:t>{FONT}</w:t></w:r></w:p>")), False)  # as text it counts

    def types(self, xml, **more):
        """A Word file whose [Content_Types].xml is this text goes to the phone (True) or is held (False)."""
        return self.sent("a.docx", docx(**{"[Content_Types].xml": xml}, **more))

    def test_neg_a_key_in_the_content_types_part_is_still_held(self):
        good = f'<Override PartName="/word/webSettings.xml" ContentType="{WEB}"/>'
        self.assertIs(self.types(PYTHON_DOCX.replace(good, "")), True)  # control: only the entry below differs
        for value in (KEY, f"{WEB} {KEY}", f"{WEB};{KEY}", WEB + KEY, KEY + WEB, f"{WEB}+{WEB}", WEB + "x",
                      WEB.replace("webSettings", "webSettings2"), WEB + " ", " " + WEB, WEB.upper()):
            with self.subTest(value=value[-60:]):
                self.assertIs(self.types(PYTHON_DOCX.replace(good, good.replace(WEB, value))), False)
        for entry in (f'<Override PartName="/word/{KEY}.xml" ContentType="{WEB}"/>',  # as the part name
                      f'<Default Extension="{KEY}" ContentType="application/xml"/>',
                      f'<Override x{KEY}="{WEB}"/>', f"<Override>{WEB}</Override>",  # an attribute's name, plain text
                      f"<Override ContentType='{WEB}'/>",  # no producer writes single quotes
                      f'<Override a="{WEB}" b="{KEY}" c="{WEB}"/>'):
            with self.subTest(entry=entry[:60]):
                self.assertIs(self.types(PYTHON_DOCX.replace(good, entry)), False)
        self.assertEqual(len(self.client.got), 1)

    def test_neg_a_constant_in_another_part_is_still_looked_at(self):
        self.assertIs(self.types(PYTHON_DOCX), True)
        head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        for part in ("word/_rels/document.xml.rels", "docProps/core.xml", "_rels/.rels"):
            with self.subTest(part=part):
                xml = f'{head}<Relationships><Relationship Id="rId1" Type="{WEB}" Target="a.xml"/></Relationships>'
                self.assertIs(self.types(PYTHON_DOCX, **{part: xml}), False)
        self.assertIs(self.sent("a.md", f'x="{WEB}"'.encode()), False)
        self.assertEqual(len(self.client.got), 1)

    def test_the_content_types_of_a_python_docx_file_pass(self):
        self.assertIs(talk_redact.redact(PYTHON_DOCX).flagged, True)  # why the constants are left out at all
        raw = docx(**{"[Content_Types].xml": PYTHON_DOCX})
        self.assertIs(self.sent("rapor.docx", raw), True)
        self.assertEqual([(got[2], got[3]) for got in self.client.got], [(raw, "rapor.docx")])

    def test_every_constant_passes_as_a_whole_value(self):
        entries = "".join(f'<Default Extension="a" ContentType="{value}"/>' for value in sorted(talk_tg_wire._DOC_TYPES))
        self.assertIs(self.types(f"<Types>{entries}</Types>"), True)
        # a document that can run code is no file of these producers: its type is not one of the constants
        self.assertEqual([v for v in talk_tg_wire._DOC_TYPES if "macro" in v.lower() or "vba" in v.lower()], [])

    def test_neg_stop_sends_nothing(self):
        """The port the host makes, through the real step: a stop before or during the job gate, no upload."""
        (self.out / "a.md").write_bytes(b"x")
        tg = {"client": self.client, "redact": talk_redact.redact}
        jobs = job_sources.make(self.root / "state")
        self.assertIsInstance(jobs, job_sources.Sources)
        for early in (True, False):
            self.halt.clear()
            port = talk_tg_wire.documents_wiring(tg, lambda *_a: str(self.out), self.root, self.halt, jobs=jobs)
            self.assertIs(type(port), talk_tg_wire.Documents)
            real = job_sources.Sources.send_to_phone

            def gate(me, title, send):
                self.halt.set()  # the stop comes while the gate opens
                return real(me, title, send)
            if early:
                self.halt.set()
            with self.subTest(early=early), mock.patch.object(job_sources.Sources, "send_to_phone", gate):
                self.assertIs(port.send("a.md", CHAT), False)
        self.assertEqual(self.client.got, [])

    def test_neg_a_stopping_host_sends_nothing(self):
        self.halt.set()
        with mock.patch.object(os, "lstat", side_effect=AssertionError("path touched")) as look:
            self.assertIs(self.sent("a.md", b"x"), False)
        look.assert_not_called()
        self.halt.clear()

        def gate(_title, send):
            self.halt.set()  # the host stops while the job gate waits
            return send(None)
        self.assertIs(self.sent("a.md", b"x", jobs=NS(send_to_phone=gate)), False)
        self.assertEqual(self.client.got, [])

    def test_neg_only_telegrams_ok_is_true_and_there_is_one_try(self):
        def boom():
            raise RuntimeError("x")
        for answer, want in ((lambda: telegram_client.Ok({}), True), (lambda: None, False), (lambda: True, False),
                             (lambda: telegram_client.Refused("x"), False), (boom, False)):
            client = Uploads(answer)
            self.assertIs(self.sent("a.md", b"x", client=client), want)
            self.assertEqual(len(client.got), 1)

    def test_the_upload_goes_through_the_job_gate(self):
        titles = []

        def gate(title, send):
            titles.append(title)
            return send(title)
        self.assertIs(self.sent("a.md", b"x", jobs=NS(send_to_phone=gate)), True)
        self.assertEqual((titles, len(self.client.got)), (["dosya"], 1))
        shut = NS(send_to_phone=lambda _title, _send: job_sources.Refused("busy"))
        self.assertIs(self.sent("a.md", b"x", jobs=shut), False)
        self.assertEqual(len(self.client.got), 1)

    def test_neg_a_held_copy_changes_no_answer_and_the_next_start_removes_it(self):
        (self.out / "a.md").write_bytes(b"x")
        with mock.patch.object(os, "unlink", side_effect=PermissionError("x")):
            self.assertIs(self.docs().send("a.md", CHAT), True)
        left = list(self.store.iterdir())
        self.assertEqual(len(left), 1)
        mine = self.store / "tgdoc-notes.md"  # another name than mkstemp's: not ours
        mine.write_bytes(b"x")
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("x")):
            self.docs()  # still held: no exception
        self.assertEqual(len(list(self.store.iterdir())), 2)
        self.docs()
        self.assertEqual(list(self.store.iterdir()), [mine])

    def test_neg_a_missing_store_or_output_folder_is_false(self):
        for out, store in ((self.root / "yok", self.store), (self.out, self.root / "yok")):
            (self.out / "a.md").write_bytes(b"x")
            port = talk_tg_wire.Documents(self.client, talk_redact.redact, out, store, self.halt)
            self.assertIs(port.send("a.md", CHAT), False)
        self.assertEqual(self.client.got, [])

    def test_race_a_file_rewritten_during_the_send_goes_as_screened(self):  # CK10
        def gate(_title, send):
            (self.out / "a.md").write_bytes(KEY.encode())  # the brain writes the file again after the check
            return send(None)
        self.assertIs(self.sent("a.md", b"temiz", jobs=NS(send_to_phone=gate)), True)

        def screen(text):
            (self.out / "a.md").write_bytes(KEY.encode())  # or right after the filter has read it
            return talk_redact.redact(text)
        self.assertIs(self.sent("a.md", b"temiz", redact=screen), True)
        self.assertEqual([got[2] for got in self.client.got], [b"temiz"] * 2)

    def test_docx_sent_as_document(self):
        raw = docx()  # with a web address in it: no reason to hold it back
        (self.out / "Aylık rapor.docx").write_bytes(raw)
        texts, files = self.reply("Aylık rapor.docx")
        self.assertEqual((texts, files), (["cevap\nDosya: Aylık rapor[.]docx"], [("sendDocument", "Aylık rapor.docx")]))
        self.assertEqual((self.client.got[0][1], self.client.got[0][2]), (CHAT, raw))
        self.assertEqual(list(self.store.iterdir()), [])

    def test_a_real_spreadsheet_in_real_size_is_sent(self):
        rows = [["Şehir", "Tutar", "Kaynak"]] + [[f"Satır {n}", n, f"https://example.com/{n}"] for n in range(500)]
        raw = studio_xlsx.render_xlsx({"sheets": [{"name": "Satış", "header": True, "rows": rows}]})
        if type(raw) is bytes:
            self.assertIs(self.sent("satis.xlsx", raw), True)
            rows[250][0] = KEY
            raw = studio_xlsx.render_xlsx({"sheets": [{"name": "Satış", "header": True, "rows": rows}]})
            self.assertIs(self.sent("satis.xlsx", raw), False)
        else:  # no openpyxl on this machine
            self.assertEqual(raw, studio_deps.Refused(studio_deps.STUDIO_MISSING))

    def test_a_text_file_with_a_web_address_is_sent(self):
        for name in ("a.md", "a.csv", "a.html", "a.svg"):
            self.assertIs(self.sent(name, "<p>Kaynak: https://example.com/a?b=1 çğış</p>".encode()), True, name)

    def held(self, *files):
        for what, name, raw in files:
            self.assertIs(self.sent(name, raw), False, what)
        self.assertEqual(self.client.got, [])

    def test_neg_a_container_with_anything_besides_its_members_is_held_back(self):
        key, good, extra = KEY.encode(), docx(), struct.pack("<2H", 0x7075, len(KEY)) + KEY.encode()
        noted = io.BytesIO(good)
        with zipfile.ZipFile(noted, "a") as file:
            file.comment = key
        forms = {"comment": noted.getvalue(), "front, offsets off": key + good, "front": reform(good, front=key),
                 "between": reform(good, gap=key), "behind": good + key, "member note": reform(good, note=key),
                 "member extra": reform(good, more=extra)}
        for what, raw in forms.items():
            with self.subTest(what), zipfile.ZipFile(io.BytesIO(raw)) as file:
                self.assertIsNone(file.testzip())  # an ordinary reader opens it
        self.assertIs(self.sent("ok.docx", reform(good)), True)
        self.client.got.clear()
        self.held(*((what, "a.docx", raw) for what, raw in forms.items()))
        # the form decides, not the key: the same places with harmless bytes
        self.held(("front", "a.docx", reform(good, front=b"x")), ("between", "a.docx", reform(good, gap=b"x")),
                  ("behind", "a.docx", good + b"x"), ("note", "a.docx", reform(good, note=b"x")),
                  ("extra", "a.docx", reform(good, more=b"\x75\x70\1\0x")),
                  ("comment", "a.docx", good[:-2] + b"\1\0x"), ("comment cut", "a.docx", good[:-2] + b"\1\0"),
                  ("before the end", "a.docx", good[:-22] + b"x" + good[-22:]))

    def test_neg_a_member_that_is_not_in_the_closed_list_is_held_back(self):
        for name in (f"word/{KEY}.xml", "word/media/a.png", "word/media/image1.jpeg", "word/x.xml", "notes.txt",
                     "word/", "Word/styles.xml", "word/styles.xml ", "word/styles.xml\n", "../word/styles.xml",
                     "word/header123.xml", "word/header\u0661.xml", "xl/workbook.xml", "word/embeddings/a.xlsx"):
            self.held((ascii(name), "a.docx", docx(**{name: "<a>x</a>"})))
        sheet = {"xl/worksheets/sheet1.xml": "<c><v>1</v></c>"}
        self.held(("docx part", "a.xlsx", pack({**sheet, "word/document.xml": "<a>x</a>"})),
                  ("picture", "a.xlsx", pack({**sheet, "xl/media/image1.png": KEY})))

    def test_neg_two_members_of_one_name_are_held_back(self):
        raw = io.BytesIO(docx())
        with zipfile.ZipFile(raw, "a") as file, self.assertWarns(UserWarning):
            file.writestr("word/document.xml", "<a>x</a>")
        self.held(("twice", "a.docx", raw.getvalue()))

    def test_neg_a_member_that_is_not_what_the_directory_says_is_held_back(self):
        body = b"<a>x</a>"
        raw = pack({"xl/workbook.xml": body})
        packed = zlib.compressobj(9, zlib.DEFLATED, -15)
        packed = packed.compress(body) + packed.flush()
        head, name = struct.Struct("<4s5H3L2H"), b"xl/workbook.xml"

        def made(data=packed, full=len(body), crc=zlib.crc32(body), how=8, flags=0, local=name, count=1, where=0,
                 listed=0):
            one = head.pack(b"PK\3\4", 20, flags, how, 0, 33, crc, len(data), full, len(name), 0) + local + data
            two = struct.pack("<4s6H3L5H2L", b"PK\1\2", 20, 20, flags or listed, how, 0, 33, crc, len(data), full,
                              len(name), 0, 0, 0, 0, 0, where) + name
            return one + two + struct.pack("<4s4H2LH", b"PK\5\6", 0, 0, count, count, len(two), len(one), 0)
        for good in (raw, made(), made(data=body, how=0)):
            self.assertIs(self.sent("a.xlsx", good), True)
        self.client.got.clear()
        self.held(*(("%r" % kw, "a.xlsx", made(**kw)) for kw in (
            {"data": packed + KEY.encode()}, {"data": packed + b"x"}, {"where": 1},
            {"full": 7}, {"full": 9}, {"crc": 1}, {"how": 12}, {"flags": 1}, {"listed": 1},
            {"flags": 8}, {"flags": 0x800}, {"local": b"xl/" + b"A" * 12}, {"count": 0}, {"count": 2},
            {"data": packed[:-1]}, {"data": body + b"x", "how": 0})))

    def test_neg_a_picture_is_a_picture_and_is_looked_through(self):
        jpeg, code = b"\xff\xd8\xff\xe1", "".join(f"&#x{ord(c):x};" for c in KEY)
        for what, data in (("text", KEY.encode()), ("no signature", b"x"), ("png", b"\x89PNG\r\n\x1a\n"),
                           ("utf-8", jpeg + KEY.encode()), ("utf-16le", jpeg + KEY.encode("utf-16le")),
                           ("utf-16be", jpeg + KEY.encode("utf-16be")), ("references", jpeg + code.encode())):
            self.held((what, "a.docx", docx(**{"docProps/thumbnail.jpeg": data})))
        noise = jpeg + bytes(range(256)) * 200
        self.assertIs(self.sent("a.docx", docx(**{"docProps/thumbnail.jpeg": noise})), True)

    def test_neg_a_page_is_read_as_a_reader_sees_it(self):
        one, two = KEY[:9], KEY[9:]
        code = "".join(f"&#{ord(c)};" for c in KEY)
        for what, body in (("tag with >", f"<p>{one}<b title='>'>{two}</b></p>"),
                           ("comment with >", f"<p>{one}<!-- a > b -->{two}</p>"),
                           ("unquoted references", f"<a title={code}>x</a>"), ("wbr", f"<p>{one}<wbr>{two}</p>"),
                           ("references in a comment", f"<!-- {code} --><p>x</p>"),
                           ("a tag over lines", f"<p>{one}<b\n title='x'\n>{two}</b></p>"),
                           ("script", f"<script>var a = '{KEY}'</script>")):
            self.held((what, "a.html", body.encode()))
        self.held(("svg", "a.svg", f"<svg><text>{one}<tspan dx='1'>{two}</tspan></text></svg>".encode()),
                  ("svg cdata", "a.svg", f"<svg><text>{one}<![CDATA[{two}]]></text></svg>".encode()),
                  ("md references", "a.md", code.encode()), ("csv references", "a.csv", code.encode()))

    def test_neg_a_page_without_an_end_is_held_back(self):
        for body in ("<p>x</p><b title='", "<p>x</p><!-- a", "<p>x</p><b", "<p>x</p></b", "<p>x</p><![CDATA[ a"):
            self.held((body, "a.html", body.encode()), (body, "a.svg", body.encode()))

    def test_neg_an_office_text_is_read_as_a_reader_sees_it(self):
        one, two = KEY[:9], KEY[9:]
        run, code = "<w:r>\n  <w:t>%s</w:t>\n </w:r>", "".join(f"&#{ord(c)};" for c in KEY)
        self.held(("runs over lines", "a.docx", docx(f"<w:p>\n {run % one}\n {run % two}\n</w:p>")),
                  ("a tag with >", "a.docx", docx(f'<w:p>{run % one}<w:x w:a=">"/>{run % two}</w:p>')),
                  ("hyphen element", "a.docx", docx("<w:p><w:r><w:t>sk</w:t><w:noBreakHyphen/><w:t>%s</w:t></w:r></w:p>"
                                                    % KEY[3:])),
                  ("instruction", "a.docx", docx(f"<?x {KEY}?>")),
                  ("attribute references", "a.docx", docx(f'<w:p w:a="{code}"/>')),
                  ("not well formed", "a.docx", docx("<w:p>")))

    def test_neg_what_stands_before_a_key_in_two_runs_is_not_glued_to_it(self):
        def run(text):
            return f"<w:r><w:t>{text}</w:t></w:r>"
        runs = run(KEY[:7]) + run(KEY[7:])
        anchor = ('<w:r><w:drawing><wp:anchor xmlns:wp="u"><wp:positionV><wp:posOffset>0</wp:posOffset></wp:positionV>'
                  "</wp:anchor></w:drawing></w:r>")
        for what, body in (
                ("deleted", f"<w:del><w:r><w:delText>eski</w:delText></w:r></w:del><w:ins>{runs}</w:ins>"),
                ("field", f"<w:r><w:instrText>PAGE</w:instrText></w:r>{runs}"),
                ("drawing", anchor + runs), ("drawing after a word", run("Anahtar") + anchor + runs),
                ("tab", run("Anahtar") + "<w:r><w:ptab/></w:r>" + runs),
                ("symbol", run("Anahtar") + '<w:r><w:sym w:font="Wingdings" w:char="F0E0"/></w:r>' + runs),
                ("deleted in two", f"<w:del><w:r><w:delText>{KEY[:7]}</w:delText></w:r><w:r><w:delText>{KEY[7:]}"
                                   "</w:delText></w:r></w:del>"),
                ("a deleted word between", run("Anahtar") + "<w:r><w:delText>eski</w:delText></w:r>" + runs),
                ("a number before the deleted", anchor + f"<w:r><w:delText>{KEY[:7]}</w:delText></w:r><w:r>"
                                                         f"<w:delText>{KEY[7:]}</w:delText></w:r>"),
                ("drawing inside", run(KEY[:7]) + anchor + run(KEY[7:]))):
            self.held((what, "a.docx", docx(f"<w:p>{body}</w:p>")))

    def test_neg_what_stands_before_a_key_in_a_page_is_not_glued_to_it(self):
        spans = f"<span>{KEY[:7]}</span><span>{KEY[7:]}</span>"
        for one, two in (("dt", "dd"), ("figcaption", "pre"), ("section", "section"), ("header", "blockquote"),
                         ("caption", "article"), ("summary", "code"), ("option", "option"), ("button", "button"),
                         ("label", "label"), ("x-a", "x-b")):
            self.held((one, "a.html", f"<{one}>Anahtar</{one}><{two}>{spans}</{two}>".encode()))
        self.held(("hr", "a.html", f"Anahtar<hr>{spans}".encode()),
                  ("img", "a.html", f"<b>Anahtar</b><img src=a.png>{spans}".encode()),
                  ("img inside", "a.html", f"<p>{KEY[:7]}<img src=a.png>{KEY[7:]}</p>".encode()))
        letters = "".join(f"<tspan>{c}</tspan>" for c in KEY)
        for what, body in (("dy", f"<tspan x='0' dy='0'>Anahtar</tspan><tspan x='0' dy='14'>{KEY[:7]}</tspan>"
                                  f"<tspan>{KEY[7:]}</tspan>"),
                           ("y", f"<tspan x='0' y='0'>Anahtar</tspan><tspan x='0' y='14'>{KEY[:7]}</tspan>"
                                 f"<tspan>{KEY[7:]}</tspan>"),
                           ("x", f"<tspan x='0'>Anahtar</tspan><tspan x='90'>{KEY[:7]}</tspan><tspan>{KEY[7:]}</tspan>"),
                           ("dy alone", f"Anahtar<tspan dy='14'>{KEY[:7]}</tspan><tspan>{KEY[7:]}</tspan>"),
                           ("y alone", f"Anahtar<tspan y='14'>{KEY[:7]}</tspan><tspan>{KEY[7:]}</tspan>"),
                           ("letters", f"<tspan x='0'>Anahtar</tspan><tspan x='0' dy='1.2em'></tspan>{letters}")):
            self.held((what, "a.svg", f"<svg><text>{body}</text></svg>".encode()))

    def test_neg_a_key_behind_an_escape_or_in_an_inner_picture_is_seen(self):
        link, short = f"mailto:a@b.co?body=Anahtar%20{KEY}", "mailto:a@b.co?body=x%20AKIAIOSFODNN7EXAMPLE"
        inner = f"<svg><text>{KEY}</text></svg>"
        code = base64.b64encode("".join(f"&#{ord(c)};" for c in KEY).encode()).decode()
        whole, percent = base64.b64encode(inner.encode()).decode(), urllib.parse.quote(inner)
        rels = {"word/_rels/document.xml.rels": f'<a Target="{link}"/>'}
        self.held(("link", "a.html", f"<a href='{link}'>x</a>".encode()), ("md link", "a.md", f"[x]({link})".encode()),
                  ("short", "a.html", f"<a href='{short}'>x</a>".encode()), ("rels", "a.docx", docx(**rels)),
                  ("percent", "a.html", f"<img src='data:image/svg+xml,{percent}'>".encode()),
                  ("base64", "a.html", f"<img src='data:image/svg+xml;base64,{whole}'>".encode()),
                  ("base64 references", "a.html", f"<img src='data:image/svg+xml;base64,{code}'>".encode()),
                  ("base64 md", "a.md", f"![x](data:image/svg+xml;base64,{whole})".encode()))
        for mark in ("\\n", "\\t", "\\u003e", "\\x3e", '\\"'):
            self.held((mark, "a.html", ('<script>var d = {"n": "Anahtar%s%s"};</script>' % (mark, KEY)).encode()),
                      (mark, "b.html", ("<script>var d = 'x%sAKIAIOSFODNN7EXAMPLE';</script>" % mark).encode()))

    def test_neg_a_file_of_nothing_but_tags_is_given_up_early(self):
        for tags in ("<p>" * 60 + "</p>" * 60, "<a>" + "<p/>" * 60 + "</a>"):
            with mock.patch.object(talk_tg_wire, "DOC_TEXT", 100), self.assertRaisesRegex(ValueError, "too long"):
                talk_tg_wire._xml_read(tags)
        many = "<a>" + "".join(f"<b{n}/>" for n in range(60)) + "</a>"
        with mock.patch.object(talk_tg_wire, "DOC_TEXT", 100), \
                mock.patch.object(talk_tg_wire, "_decoded", side_effect=AssertionError("went on")) as later:
            self.assertIsNone(talk_tg_wire._doc_text("a.xlsx", pack({"xl/workbook.xml": many})))
        later.assert_not_called()
        # no part is over the cap, all of them together are
        parts = {f"xl/worksheets/sheet{n}.xml": f"<c><v>{'x' * 300}</v></c>" for n in (1, 2)}
        look = mock.Mock(return_value=NS(flagged=False))
        with mock.patch.object(talk_tg_wire, "DOC_TEXT", 500):
            self.assertIs(self.sent("a.xlsx", pack(parts), redact=look), False)
            del parts["xl/worksheets/sheet2.xml"]
            self.assertIs(self.sent("a.xlsx", pack(parts), redact=look), True)

    def test_a_key_across_the_border_of_two_pieces_is_seen(self):
        with mock.patch.multiple(talk_tg_wire, DOC_PIECE=200, DOC_KEY=80):
            for at in range(100, 260, 7):
                self.held((at, "a.html", (" " * at + f"<!--{KEY}-->" + " " * 300).encode()))
        self.assertGreater(talk_tg_wire.DOC_PIECE, 2 * talk_tg_wire.DOC_KEY)
        text = "".join(chr(97 + n % 26) for n in range(1000))
        with mock.patch.multiple(talk_tg_wire, DOC_PIECE=200, DOC_KEY=80):
            pieces = list(talk_tg_wire._doc_pieces(text))
        self.assertEqual(pieces[0] + "".join(piece[80:] for piece in pieces[1:]), text)

    def test_every_member_is_shown_to_the_filter_raw_decoded_and_as_read(self):
        seen = []

        def look(text):
            seen.append(text)
            return NS(flagged=False)
        raw = docx("<w:p><w:r><w:t>a&#98;</w:t></w:r><w:r><w:t>c</w:t></w:r></w:p>",
                   **{"docProps/app.xml": "<x y='q&#49;'/>", "docProps/thumbnail.jpeg": b"\xff\xd8\xff picture &#50;0"})
        self.assertIs(self.sent("a.docx", raw, redact=look), True)
        self.assertIn("\nabc\n", seen[0])
        for part in ("a&#98;", "ab", "x y='q&#49;'/", "x y='q1'/", " picture &#50;0", " picture 20", "docProps/thumbnail.jpeg"):
            self.assertTrue(any(part in text for text in seen[1:]), part)

    def test_clean_files_of_every_kind_are_sent(self):
        page = ("<!doctype html><html><head><meta charset='utf-8'><style>p > b {color: red}</style></head><body>"
                "<h1>Aylık rapor</h1><!-- giriş --><p>Token sayısı &amp; tutar<br>12 &lt; 15</p></body></html>\n")
        words = "<w:p><w:r><w:t>Satış &amp; gider arttı: 12 &lt; 15</w:t></w:r></w:p>"
        settings = '<w:settings><w:zoom w:percent="100"/></w:settings>'
        for name, raw in (("a.html", page.encode()), ("a.md", "# Başlık\n\n* a < b\n<!-- not\n".encode()),
                          ("a.svg", b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><text>a</text></svg>'),
                          ("a.docx", docx(words, **{"word/settings.xml": settings, "word/header1.xml": "<w:hdr/>"}))):
            self.assertIs(self.sent(name, raw), True, name)

    def test_clean_files_with_escapes_fields_and_pictures_are_sent(self):
        page = ("<p>Tutar %20 arttı</p><a href='https://example.com/a%20b?c=%C5%9F'>x</a><hr><dl><dt>Ad</dt><dd>Ali</dd></dl>"
                '<script>var d = {"n": "Sat\\u0131\\u015f\\n12", "e": "\\ud83d\\ude00", "p": "C:\\\\yol"};</script>')
        chart = ("<svg><text x='1' y='2'>Ocak</text><text><tspan x='0' dy='0'>bir</tspan><tspan x='0' dy='14'>iki</tspan>"
                 "</text></svg>")
        body = ("<w:p><w:r><w:t>Sayfa </w:t></w:r><w:r><w:instrText>PAGE</w:instrText></w:r><w:r><w:t>1</w:t></w:r><w:r>"
                "<w:ptab/><w:t>Ek</w:t></w:r><w:del><w:r><w:delText>eski</w:delText></w:r></w:del></w:p>")
        inner = f"<img src='data:image/svg+xml;base64,{base64.b64encode(chart.encode()).decode()}'>"
        self.held(("inner svg", "b.html", inner.encode()))  # TGDOC1FIX2: only a plain picture may be embedded
        for name, raw in (("a.html", page.encode()), ("a.svg", chart.encode()),
                          ("a.docx", docx(body)), ("a.md", "%100 arttı, C:\\yeni\\u12 \\ud83d".encode())):
            self.assertIs(self.sent(name, raw), True, name)

    def test_neg_a_key_in_a_sheets_header_or_footer_is_seen(self):
        sheet = "<worksheet><sheetData/><headerFooter><%s>%s</%s></headerFooter></worksheet>"
        keys = (KEY, "ghp_" + "a1B2" * 9, "AKIAIOSFODNN7EXAMPLE")
        for place in ("oddHeader", "oddFooter", "evenHeader", "evenFooter", "firstHeader", "firstFooter"):
            for code in ("&amp;L", "&amp;C", "&amp;R", "&amp;C&amp;12", "&amp;C&amp;KFF0000", "&amp;R&amp;B"):
                self.held(*((f"{place} {code} {key[:4]}", "a.xlsx",
                             pack({"xl/worksheets/sheet1.xml": sheet % (place, code + key, place)})) for key in keys))
        clean = sheet % ("oddHeader", "&amp;CSayfa &amp;P / &amp;N", "oddHeader")
        self.assertIs(self.sent("a.xlsx", pack({"xl/worksheets/sheet1.xml": clean})), True)

    def test_neg_a_key_glued_to_a_letter_a_digit_or_a_code_is_seen_in_every_kind_of_file(self):
        keys = (KEY, "ghp_" + "a1B2" * 9, "github_pat_" + "a1B2" * 9, "AKIAIOSFODNN7EXAMPLE", "ABIAIOSFODNN7EXAMPLE",
                "AIza" + "a1B2C" * 7, "ya29." + "a1B2" * 9, "1//0" + "a1B2" * 9, "Bearer " + "a1B2" * 9,
                "eyJhbGciOi.eyJzdWIiOi.a1B2a1B2", "1234567890:" + "a1B2C" * 7, "-----BEGIN PRIVATE KEY-----")
        for key in keys:
            for front in ("x", "7", "_", "&C", "\\n"):
                self.assertTrue(talk_tg_wire._keyed(front + key), (front, key[:12]))
            text = f"C{key}"
            self.held((key[:12], "a.csv", text.encode()), (key[:12], "a.md", text.encode()),
                      (key[:12], "a.html", f"<p>{text}</p>".encode()), (key[:12], "a.svg", f"<svg><a b='{text}'/></svg>".encode()),
                      (key[:12], "a.docx", docx(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>")))
        self.assertTrue(talk_tg_wire._keyed("AKIAIOSFODNN7EXAMPLEtail"))  # glued behind
        self.assertTrue(talk_tg_wire._keyed("CAKIAIOSF\r\nODNN7EXAMPLE"))  # and broken by a line end
        self.assertFalse(talk_tg_wire._keyed("Risk-analiz: disk-alan 12, AKIA kodu, 1234567: not, eyJ"))

    def test_the_key_table_is_made_of_the_phone_filters_own(self):
        lower, cased = talk_tg_wire._DOC_KEYS
        self.assertEqual(len(lower), len(talk_redact._LOWER_SHAPES))
        self.assertEqual(len(cased), len(talk_redact._CASED_SHAPES) + sum(
            shape.pattern.startswith(r"\b") for shape in contracts._CREDENTIAL_VALUE_PATTERNS))
        for own, (kind, shape) in zip(lower, talk_redact._LOWER_SHAPES):
            self.assertTrue(shape.pattern.endswith(own.pattern), kind)
            self.assertEqual(own.flags, shape.flags)
        for own in (*lower, *cased):
            self.assertNotRegex(own.pattern, r"\A(?:\\b|\(\?<!\[(?:a-z|A-Za-z)0-9\]\))|(?:\\b|0-9\]\))\Z")

    def test_neg_only_a_plain_picture_may_be_embedded(self):
        body = f"<svg><text>padding words</text><text>{KEY}</text></svg>".encode()
        parted = "<svg><text>%s</text></svg>" % "".join(f"<tspan>{c}</tspan>" for c in KEY)
        flat, wrapped = base64.b64encode(body).decode(), base64.encodebytes(body).decode()
        svg = "data:image/svg+xml;base64,"
        links = {"wrapped": svg + wrapped, "crlf": svg + wrapped.replace("\n", "\r\n"),
                 "reference": svg + wrapped.replace("\n", "&#10;"), "newline and space": svg + wrapped.replace("\n", "\n  "),
                 "space first": svg + " " + flat, "capitals": svg.upper() + flat, "space in the type": "data: image/svg+xml ; base64 ," + flat,
                 "colon reference": svg.replace(":", "&colon;") + flat, "percent": svg.replace(";", "%3B").replace(",", "%2C") + flat,
                 "parted": svg + base64.b64encode(parted.encode()).decode(),
                 "docx": "data:application/vnd.openxmlformats;base64," + base64.b64encode(docx()).decode(),
                 "csv": "data:text/csv;base64," + base64.encodebytes(b"ad,tutar\n" * 9 + KEY.encode()).decode(),
                 "clean csv": "data:text/csv;base64,YWQsdHV0YXI=", "plain text": "data:text/plain,ad", "no type": "data:,ad",
                 "no type base64": "data:;base64,YWQ=", "parameter": "data:image/png;name=a.png;base64,YWQ="}
        for what, link in links.items():
            self.held((what, "a.html", f'<img src="{link}">'.encode()), (what, "a.svg", f'<svg><image href="{link}"/></svg>'.encode()),
                      (what, "b.html", f"<style>p {{background: url({link})}}</style>".encode()))
            self.held((what, "a.docx", docx(**{"word/_rels/document.xml.rels": f'<a Target="{link}"/>'})))
        for mark in ("\\n", "\\u000a", "\\\n"):
            self.held((mark, "a.html", f"<script>var a = '{svg}{wrapped.strip().replace(chr(10), mark)}'</script>".encode()))

    def test_only_a_whole_picture_of_its_own_type_is_let_through(self):
        signs = {"png": b"\x89PNG\r\n\x1a\n", "jpeg": b"\xff\xd8\xff\xe0", "gif": b"GIF89a", "webp": b"RIFF\n\0\0\0WEBPVP8 "}
        for kind, sign in signs.items():
            data = sign + bytes(range(16)) * 9
            flat, wrapped = base64.b64encode(data).decode(), base64.encodebytes(data).decode()
            for name, form in (("a.html", '<img src="%s">'), ("a.svg", "<svg><image href='%s'/></svg>"), ("a.md", "![x](%s)"),
                               ("b.html", "<style>p {background: url(%s)}</style>")):
                for data64 in (flat, wrapped, wrapped.replace("\n", "\r\n")):
                    self.assertIs(self.sent(name, (form % f"data:image/{kind};base64,{data64}").encode()), True, (name, kind))
                self.client.got.clear()
                own = f"data:image/{kind};base64,"
                other = base64.b64encode(signs["gif" if kind == "png" else "png"] + data).decode()
                for what, link in (("another's", own + other), ("not whole", own + flat.rstrip("=")[:-1] + "!"),
                                   ("odd length", own + flat.rstrip("=")[:41]), ("empty", own),
                                   ("not first", own + base64.b64encode(b" " + data).decode()),
                                   ("a key inside", own + base64.b64encode(data + b"C" + KEY.encode()).decode()),
                                   ("the second", f"{own}{flat}' 'data:text/csv;base64,YWQ=")):
                    self.held((f"{kind} {what}", name, (form % link).encode()))

    def test_neg_a_key_in_a_page_is_seen_with_the_tags_as_nothing_and_as_a_space(self):
        one, two = KEY[:9], KEY[9:]
        for what, body in (("line number", f"<span>12</span><span>{one}</span><span>{two}</span>"),
                           ("bold", f"<p>Anahtar<b>{KEY}</b></p>"), ("cells", f"<td>7</td><td>{one}</td><td>{two}</td>"),
                           ("lines", f"<div>x{one}</div>\n<div>{two}</div>")):
            self.held((what, "a.html", f"<pre>{body}</pre>".encode()))
        self.held(("a text a letter", "a.svg", ("<svg>" + "\n  ".join(f"<text x='{n}'>{c}</text>" for n, c in enumerate("x" + KEY))
                                                + "</svg>").encode()),
                  ("deleted with hyphen elements", "a.docx", docx("<w:p><w:del><w:r><w:delText>x%s</w:delText></w:r></w:del></w:p>"
                                                                  % "</w:delText><w:noBreakHyphen/><w:delText>".join(KEY.split("-")))),
                  ("rich cell", "a.xlsx", pack({"xl/sharedStrings.xml": f"<si><r><t>No7</t></r><r><t>{one}</t></r>\n<r><t>{two}</t></r></si>"})),
                  ("two parts of a header", "a.xlsx", pack({"xl/worksheets/sheet1.xml":
                                                            f"<h><oddHeader>&amp;C{KEY[:5]}</oddHeader><oddFooter>{KEY[5:]}</oddFooter></h>"})))
        page = talk_tg_wire._Page()
        page.feed("<p>a <b> b</b></p>\n<p>c</p>\n")
        self.assertEqual(page.out.bare(), ["abc", "a b c"])
        self.assertEqual(talk_tg_wire._xml_read("<w:p><w:t>a</w:t><w:x>9</w:x><w:t>b</w:t></w:p>")[1], ["ab", "a b", "a9b", "a 9 b"])

    def test_neg_a_markdown_escape_inside_a_key_is_seen(self):
        token = "ghp_" + "a1B2" * 9
        self.held(("github", "a.md", token.replace("_", "\\_").encode()), ("openai", "a.md", KEY.replace("-", "\\-").encode()),
                  ("bold", "a.md", f"**Anahtar**x{KEY.replace('-', chr(92) + '-')}".encode()),
                  ("telegram", "a.md", ("1234567890\\:" + "a1B2C" * 7).encode()))
        self.assertIs(self.sent("a.md", "1\\. madde \\* yıldız \\_alt\\_ C:\\yol".encode()), True)

    def test_neg_a_real_key_glued_to_a_word_is_still_a_key(self):  # SKMID1
        for key in ("sk-proj-" + "a1B2" * 10, KEY, "sk-ant-" + "b7Xq" * 6, "sk-" + "a1B2c" * 4, "sk-" + "Zy9x" * 12):
            for front in ("x", "7", "Ri", "risk-", "ı"):
                self.assertTrue(talk_tg_wire._keyed(front + key), (front, key[:12]))
                self.assertTrue(talk_tg_wire._keyed(f"{front}{key[:9]}\r\n{key[9:]}"), (front, key[:12], "line end"))
            for glued in (f"x{key}", f"7{key}"):
                self.held((key[:12], "a.csv", glued.encode()), (key[:12], "a.html", f"<p>{glued}</p>".encode()),
                          (key[:12], "a.docx", docx(f"<w:p><w:r><w:t>{glued}</w:t></w:r></w:p>")))
            self.held((f"tag {key[:12]}", "a.html", f"<p>Anahtar<b>{key}</b></p>".encode()),
                      (f"tags {key[:12]}", "a.html", f"<p>Anahtar<b>{key[:9]}</b><i>{key[9:]}</i></p>".encode()),
                      (f"tag {key[:12]}", "a.docx", docx(f"<w:p><w:r><w:t>No7</w:t></w:r><w:r><w:t>{key}</w:t></w:r></w:p>")))
        self.assertTrue(talk_tg_wire._keyed("risk-analiz-raporu ve x" + KEY))  # a word in front hides nothing
        self.assertTrue(talk_tg_wire._keyed("xsk-A1bcdef-\r\nsk-abcd"))  # one glued run, a line end before its own sk-

    def test_neg_a_free_standing_sk_word_is_a_key_as_today(self):
        word = "sk-abcdefghijkl"
        for front in ("", " ", "_", "-", "=", "/", '"', "\n", "an ", "文"):
            self.assertTrue(talk_tg_wire._keyed(front + word), ascii(front))
            self.assertTrue(talk_tg_wire._keyed(front + word.upper()), ascii(front))
        self.assertFalse(talk_tg_wire._keyed(word[:-1]))  # 11 letters, as today
        for cut in range(1, len(word)):  # free, then broken by a line end behind a word
            self.assertTrue(talk_tg_wire._keyed(f"Anahtar\n{word[:cut]}\r\n{word[cut:]}"), cut)
        for what, parted in {  # SKMID1FIX: free before the line ends go, so the start of the whole joined run
                "a second sk-": "Anahtar\nsk-abcdef\nsk-ghijklmnop", "5 line ends": "Anahtar\ns\n\n\n\n\nk-abcdefghijklmnop",
                "5 behind the k": "Anahtar\nsk\n\n\n\n\n-abcdefghijkl", "2000 line ends": "an\ns" + "\r\n" * 999 + "k\n\n-abcdefghijkl",
                "five sk-": "an\nsk-\nsk-\nsk-\nsk-\nsk-", "a second one, broken": "an\nsk-abcdef\ns\nk\n-ghi",
                "a glued second one": "an\nsk-abcdef\nxsk-gh", "capitals": "AN\nSK-ABCDEF\nSK-GHIJKL", "tabs": "an\tsk-abcdef\tsk-ghijkl",
                "line separators": "an\u2028sk-abcdef\u2028sk-ghijkl", "a rounded letter": "\u1c80s\nk-abcdefghijkl",
                "behind a run that ended": "an\nsk-ab. son\nsk-abcdef\nghijkl"}.items():
            self.assertTrue(talk_tg_wire._keyed(parted), what)
            self.held((what, "a.md", parted.encode()))
        self.assertFalse(talk_tg_wire._keyed("an\nsk-abcd\nsk-efgh"))  # 11 letters, as today
        self.assertFalse(talk_tg_wire._keyed("an\nsk-abcd sk-efgh.\nrisk-degerlendirme-raporu"))  # two runs and a word
        self.held(("free", "a.csv", word.encode()), ("free", "a.docx", docx(f"<w:p><w:r><w:t>{word}</w:t></w:r></w:p>")),
                  ("free, in tags", "a.html", f"<p>Anahtar</p><p>{word[:6]}<b>{word[6:]}</b></p>".encode()))

    def test_neg_a_free_sk_run_is_judged_as_before_the_loosening(self):  # SKMID1FIX: old and new rule side by side
        def old(text):
            folded = talk_redact._fold(text)[1]
            return any(shape.search(look) for form in (folded, talk_redact._joined(folded))
                       for look, shapes in zip((talk_redact._lower(form), form), talk_tg_wire._DOC_KEYS) for shape in shapes)
        dice, ends = random.Random(20261231), ("\n", "\r\n", "\r", "\t", "\u2028", "\n" * 5, "\r\n" * 4)

        def end(odds):
            return dice.choice(ends) if dice.random() < odds else ""
        seen = {True: 0, False: 0}
        for _ in range(24000):
            text, letters = dice.choice(("", "Anahtar", "an 7", "Bir.")), dice.choice(("abcxyzABC019_-", "abcxyz_-"))
            for _run in range(dice.randint(1, 2)):  # every run starts with a free "sk-"; a later one in it may be glued
                text += dice.choice((" ", ".", "\n", "\r\n", "\u2028")) if text else ""
                for turn in range(dice.randint(1, 3)):
                    text += end(0.6) if turn else ""
                    text += dice.choice(("s", "S")) + end(0.3) + dice.choice(("k", "K")) + end(0.3) + "-"
                    text += "".join(dice.choice(letters) + end(0.15) for _ in range(dice.randint(0, 7)))
                text += dice.choice(("", ".", " ", ". son"))
            was = old(text)
            seen[was] += 1
            self.assertEqual(talk_tg_wire._keyed(text), was, ascii(text))
        self.assertGreater(min(seen.values()), 4000, seen)  # both answers were asked for

    def test_neg_a_folded_look_stays_strict(self):
        for front in ("Straße ", "STRAẞE "):  # folding makes two letters of one: which letter was upper case is lost
            self.assertTrue(talk_tg_wire._keyed(front + "risk-degerlendirme-raporu"))
            self.assertTrue(talk_tg_wire._keyed(front + "xsk-" + "a1B2c" * 4))
        self.held(("folded", "a.csv", "Straße,risk-degerlendirme-raporu".encode()))
        self.assertFalse(talk_tg_wire._keyed("Straße, risk-analiz"))
        for run in ("abcdefghijklm1", "abcdefghijklmN"):  # one of the two is not enough, both are
            self.assertFalse(talk_tg_wire._keyed("xsk-" + run), run)
        self.assertTrue(talk_tg_wire._keyed("xsk-abcdefghijkl1N"))
        self.assertFalse(talk_tg_wire._keyed("N1 risk-degerlendirme-raporu 1N"))  # only the run itself counts

    def test_neg_other_key_kinds_are_unchanged(self):
        asked = [[own.pattern for own in table if own.pattern.startswith("sk-")] for table in talk_tg_wire._DOC_KEYS]
        self.assertEqual(asked, [["sk-[a-z0-9_-]{12,}"], ["sk-[A-Za-z0-9_-]{12,}"]])  # the one kind, from both sources
        for key in ("ghp_" + "a1b2" * 9, "github_pat_" + "a1b2" * 9, "AKIAIOSFODNN7EXAMPLE", "AIza" + "a1b2c" * 7,
                    "ya29." + "a1b2" * 9, "1//0" + "a1b2" * 9, "bearer " + "a1b2" * 9, "1234567890:" + "a1b2c" * 7):
            self.assertTrue(talk_tg_wire._keyed("x" + key), key[:12])  # no digit and upper case letter asked
            self.assertTrue(talk_tg_wire._keyed(f"risk-degerlendirme-raporu x{key}"), key[:12])

    def test_a_word_that_ends_in_sk_goes_to_the_phone(self):
        for word in ("risk-degerlendirme-raporu", "disk-temizleme-araclari"):
            for name, raw in (("a.csv", f"ad,not\n{word},1A\n".encode()), ("a.md", f"# {word}\n\n2026 A".encode()),
                              ("a.html", f'<p id="{word}">Bir <b>{word}</b></p>'.encode()),
                              ("a.svg", f"<svg><text>{word}</text></svg>".encode()),
                              ("a.docx", docx(f"<w:p><w:r><w:t>{word[:7]}</w:t></w:r><w:r><w:t>{word[7:]}</w:t></w:r></w:p>")),
                              ("a.xlsx", pack({"xl/sharedStrings.xml": f"<si><t>{word}</t></si>"}))):
                self.assertIs(self.sent(name, raw), True, (name, word))

    def test_ten_turkish_and_english_words_of_this_form_pass(self):
        for word in ("risk-değerlendirme-raporu", "Disk-Temizleme-Araçları", "RİSK-YÖNETİMİ-PLANI", "disk-bölümleme-rehberi",
                     "risk-analizi-2026-taslak", "task-management-overview", "Desk-Organisation-Ideas", "disk-partitioning-guide",
                     "mask-manufacturing-notes", "kiosk-installation-manual"):
            self.assertFalse(talk_tg_wire._keyed(word), ascii(word))
            self.assertIs(self.sent("a.md", f"- {word}\n- 7 Mart".encode()), True, ascii(word))


class DocumentsWiringTest(unittest.TestCase):
    """TGDOCWIRE1: what service_host gets from documents_wiring; every doubt is None and Telegram goes on."""

    def setUp(self):
        no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.out = Path(tmp.name), Path(tmp.name) / "out"
        self.out.mkdir()
        (self.out / "a.md").write_bytes(b"x")
        self.shared = self.root / "data" / "talk_attachments"
        self.client, self.halt = Uploads(), threading.Event()

    def made(self, tg="", out_root=None, **kw):
        tg = {"client": self.client, "redact": talk_redact.redact} if tg == "" else tg
        return talk_tg_wire.documents_wiring(tg, out_root or (lambda *_a: str(self.out)), self.root, self.halt, **kw)

    def test_neg_without_a_client_no_folder_is_asked_for_or_made(self):
        class Tg(dict):
            pass
        asked = mock.Mock(return_value=str(self.out))
        for tg in (None, {}, {"client": None, "redact": talk_redact.redact}, Tg(client=self.client, redact=None), [1]):
            self.assertIsNone(self.made(tg, asked))
        asked.assert_not_called()
        self.assertFalse(self.shared.exists())

    def test_neg_without_an_output_folder_nothing_is_built(self):
        for out in (None, "", 7, self.out):
            self.assertIsNone(self.made(out_root=lambda *_a, out=out: out), repr(out))
        self.assertIsNone(self.made(out_root=mock.Mock(side_effect=OSError("x"))))
        self.assertFalse(self.shared.exists())

    def test_neg_a_folder_that_cannot_be_made_is_no_port(self):
        self.shared.mkdir(parents=True)
        (self.shared / "telegram_documents").write_bytes(b"a file stands here")
        self.assertIsNone(self.made())

    def test_neg_a_foreign_jobs_object_is_not_the_gate(self):
        gate = mock.Mock()
        self.assertIs(self.made(jobs=gate).send("a.md", CHAT), True)
        gate.send_to_phone.assert_not_called()

    def test_a_second_start_finds_the_folder_and_asks_for_the_roots_folder(self):
        asked = mock.Mock(return_value=str(self.out))
        for _ in range(2):
            self.assertIs(self.made(out_root=asked).send("a.md", CHAT), True)
        self.assertEqual(asked.call_args_list, [mock.call(self.root, self.root)] * 2)

    def test_the_copies_have_a_folder_of_their_own(self):
        """CDX-TGDOC1FIX2 F1, F2: the sweep and the copy never touch what others keep in the shared folder."""
        self.shared.mkdir(parents=True)
        other = self.shared / "tgdoc-abcdefgh.md"
        other.write_bytes(b"not ours")
        self.assertIs(self.made().send("a.md", CHAT), True)
        self.assertEqual(self.client.got[0][4], self.shared / "telegram_documents")
        self.assertEqual(other.read_bytes(), b"not ours")
        self.assertEqual(list((self.shared / "telegram_documents").iterdir()), [])


class PhoneWiringGateTest(unittest.TestCase):
    """TGPHOTOWIRE1RL: a file sent from the PC to the phone is a job of the host's one Sources (TGDOCWIRE1 issue 1)."""

    def setUp(self):
        no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.client = Path(tmp.name), Uploads()
        store = self.root / "data" / "talk_attachments"
        store.mkdir(parents=True)
        self.index = talk_attach_index.AttachIndex(store, store / "index.jsonl", NOW.now)

    def sent(self, jobs):
        """One stored code file through the wiring's claim and its send; the send's answer."""
        aid = self.index.add(b"print(1)", "kod.txt", "local", "local").attachment_id
        self.assertEqual([one.attachment_id for one in self.index.bind("local", "in:pc:e1")], [aid])
        tg = {"client": self.client, "delivery_log": Log(), "chat_id": CHAT, "redact": talk_redact.redact}
        wired = talk_tg_wire.phone_wiring(self.index, tg, NOW.now, self.root, jobs=jobs)
        return wired["phone"](aid)()

    def test_code_files_to_the_phone_ask_the_job_gate(self):
        """The host's object is the subclass ConvSources; a gate that refuses keeps the file on the PC."""
        for refuse in (False, True):
            with self.subTest(refuse=refuse):
                jobs = conv_job_source.attach(job_sources.make(self.root / str(refuse), clock=NOW.now), self.root / "b")
                self.assertIs(type(jobs), conv_job_source.ConvSources)
                asked, real = [], job_sources.Sources.send_to_phone

                def gate(me, title, send):
                    asked.append((me, title))
                    return job_sources.Refused("stopped") if refuse else real(me, title, send)
                before = len(self.client.got)
                with mock.patch.object(job_sources.Sources, "send_to_phone", gate):
                    answer = self.sent(jobs)
                self.assertEqual(asked, [(jobs, "dosya")])
                self.assertEqual((answer == "ok", len(self.client.got) - before), (not refuse, 0 if refuse else 1))

    def test_neg_a_foreign_jobs_object_is_no_gate(self):
        foreign = mock.Mock()
        self.assertEqual(self.sent(foreign), "ok")
        foreign.send_to_phone.assert_not_called()
        self.assertEqual(len(self.client.got), 1)


if __name__ == "__main__":
    unittest.main()
