"""TGINTAKE1: Telegram intake off the worker step (Background's bounded "tg-intake" thread).

Fakes only: a fake inner inbox, the FakeClient of tests.test_talk_tg_wire, a blocking fake brain;
no socket, no live call, a temp root. Polls are bounded by a count of 10 ms waits, never by a
wall clock read. TGINTAKE1FIX: the intake decisions survive a restart (telegram_intake.txt).
"""

import builtins
import copy
import io
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import talk_tg_wire
from tests import adversarial
from tests import test_face_net_server as nsrv
from tests import test_face_service_host as fsh
from tests import test_talk_tg_wire as tw
from tests.test_talk_tg_in import text

BUSY = talk_tg_wire.BUSY


def item(uid):
    return {"id": "tg.%d" % uid, "kind": "text", "text": "t%d" % uid, "handle": uid}


def poll(check, rounds=200):
    """A bounded poll: at most `rounds` 10 ms waits (200 = the 2 s of acceptance 1)."""
    for _ in range(rounds):
        if check():
            return True
        threading.Event().wait(0.01)
    return check()


def until(bg, check, rounds=20):
    """Intake rounds until check() holds, at most `rounds` (no wait: each round is one fetch)."""
    for _ in range(rounds):
        if check():
            return True
        bg._round()
    return check()


def recorded(root, key):
    """True when a file under root holds the keyed line `key` (the durable record)."""
    needle = key.encode()
    for path in root.rglob("*"):
        try:
            if path.is_file() and needle in path.read_bytes():
                return True
        except OSError:
            pass
    return False


def said(client):
    out = []
    for body in client.sends():
        if isinstance(body, bytes):
            body = body.decode("utf-8", "replace")
        out.append(body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str))
    return out


class Inner:
    """A fake TgInbox: hands out `items` on every take (the offset never moves), records acks."""

    def __init__(self, items=()):
        self.items, self.acks, self.lock = list(items), [], threading.Lock()

    def take(self, limit):
        with self.lock:
            got = copy.deepcopy(self.items)
            return got[:limit] if type(got) is list else got

    def ack(self, uid):
        with self.lock:
            self.acks.append(uid)
            return True


def make(items=(), busy=None):
    sent, closed = [], []
    bg = talk_tg_wire.Background(Inner(items), NS(close=lambda: closed.append(1)),
                                 busy=sent.append if busy is None else busy)
    return bg, sent, closed


class RoundTest(unittest.TestCase):
    def test_holds_the_bound_and_refuses_each_extra_once(self):
        self.assertEqual(talk_tg_wire.INTAKE_BOUND, 4)
        bg, sent, _ = make(item(u) for u in range(1, 7))
        bg._round()
        self.assertEqual(list(bg._admitted), [1, 2, 3, 4])
        self.assertEqual(sent, [BUSY, BUSY])
        self.assertEqual(bg.inner.acks, [5, 6])  # refused: the offset moves only after the send
        bg._round()
        self.assertEqual(sent, [BUSY, BUSY])  # re-delivered: never a second BUSY
        self.assertEqual((bg.inner.acks, list(bg._admitted)), ([5, 6, 5, 6], [1, 2, 3, 4]))

    def test_offset_moves_only_after_the_worker_ack(self):
        bg, _, _ = make([item(1), item(2)])
        bg._round()
        bg._round()
        self.assertEqual(bg.inner.acks, [])  # fetched and held, not recorded yet: no offset move
        self.assertIs(bg.ack(1), True)
        self.assertEqual(bg.inner.acks, [])  # only the intake round calls the inner inbox
        bg._round()
        self.assertEqual((bg.inner.acks, list(bg._admitted)), ([1], [2]))
        bg.inner.items = [item(2)]  # the offset passed 1: its uid is forgotten
        bg._round()
        self.assertEqual(bg._handled, set())

    def test_a_failed_busy_send_still_refuses_once(self):
        def boom(_text):
            raise OSError("send")
        bg, _, _ = make([item(u) for u in range(1, 6)], busy=boom)
        bg._round()
        bg._round()
        self.assertEqual((bg.inner.acks, 5 in bg._admitted), ([5, 5], False))

    def test_malformed_and_failing_takes_hold_nothing(self):
        # TGINTAKE1FIX F4: hostile handles from tests.adversarial, plus ints that are no update_id
        handles = adversarial.HOSTILE_NUMBERS + adversarial.HOSTILE_TEXT + (0, -1, 2**63, 10**400, 2.0)
        takes = (None, "x", 7, {"handle": 1}, [None, 1, "x", {}]) + tuple([{"handle": h}] for h in handles)

        def check(got):
            bg, sent, _ = make()
            bg.inner.items = got
            bg._round()
            self.assertEqual((bg._admitted, sent, bg.inner.acks, bg.rounds), ({}, [], [], 1))
        adversarial.each(self, takes, check)
        bg, _, _ = make()
        bg.inner.take = mock.Mock(side_effect=RuntimeError("client"))
        bg._round()
        self.assertEqual((bg._admitted, bg.rounds), ({}, 1))

    def test_ack_refuses_unknown_unhashable_and_closed(self):
        bg, _, closed = make([item(1)])
        bg._round()
        self.assertEqual([bg.ack(9), bg.ack([1]), bg.ack("1")], [False, False, False])
        bg.close()
        self.assertEqual(closed, [1])
        self.assertEqual((bg.take(4), bg.ack(1)), ([], False))
        bg._round()
        self.assertEqual(bg.inner.acks, [])  # no offset write after close

    def test_ack_refuses_hostile_handles(self):
        # TGINTAKE1FIX F4: never raises (a 5000-digit "tg." id overflowed int()), never acks the held uid 1
        bg, _, _ = make([item(1)])
        bg._round()
        texts = adversarial.HOSTILE_TEXT
        values = adversarial.HOSTILE_NUMBERS + texts + tuple("tg." + t for t in texts) + ("tg." + "1" * 5000, {}, [1])
        adversarial.each(self, values, lambda value: self.assertIs(bg.ack(value), False))
        self.assertEqual(list(bg._admitted), [1])

    def test_take_hands_held_items_until_acked_and_close_joins_the_thread(self):
        bg, _, _ = make([item(1), item(2)])
        with mock.patch.object(talk_tg_wire, "INTAKE_SECONDS", 0.01):
            self.assertEqual(bg.take(4), [])  # starts the intake thread, never waits on the client
            self.assertTrue(poll(lambda: len(bg._admitted) == 2))
            self.assertEqual([i["id"] for i in bg.take(4)], ["tg.1", "tg.2"])
            self.assertEqual([i["id"] for i in bg.take(1)], ["tg.1"])
            self.assertEqual(bg.take(0), [])
            self.assertIs(bg.ack(1), True)
            self.assertEqual([i["id"] for i in bg.take(4)], ["tg.2"])
            thread = bg._thread
            self.assertEqual(thread.name, "tg-intake")
            bg.close()  # acceptance 4: joined within CLOSE_SECONDS
        self.assertFalse(thread.is_alive())

    def test_close_keeps_its_deadline_when_the_client_hangs(self):
        release, entered = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        bg, sent, _ = make([item(u) for u in range(1, 6)])
        real = bg.inner.take

        def hang(limit):
            entered.set()
            release.wait(5.0)
            return real(limit)
        bg.inner.take = hang
        with mock.patch.object(talk_tg_wire, "CLOSE_SECONDS", 0.05):
            bg.take(4)
            self.assertTrue(entered.wait(5.0))
            bg.close()
        thread = bg._thread
        self.assertTrue(thread.is_alive())  # still in the client: close did not wait past its deadline
        release.set()
        thread.join(5.0)
        self.assertEqual((bg.inner.acks, bg._admitted, sent), ([], {}, []))


BAD_FILES = (b"", b" ", b"x", b"1 ", b" 1", b"1\n", b"01", b"1 01", b"5 3 2", b"5 2 2", b"5 0", b"5 6", b"-1",
             b"+1", b"1\x002", "١".encode(), b"1" * 20, b"9223372036854775808",
             b"200 " + b" ".join(b"%d" % u for u in range(1, 102)))


class IntakeTest(unittest.TestCase):
    """TGINTAKE1FIX F1 variants d-g: the saved decisions on a real IntakeFile in a temp dir (or a fake)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / talk_tg_wire.INTAKE_NAME

    def make(self, items, intake=None):
        sent = []
        bg = talk_tg_wire.Background(Inner(items), NS(close=lambda: None), busy=sent.append,
                                     intake=talk_tg_wire.IntakeFile(self.path) if intake is None else intake)
        self.addCleanup(bg.close)
        return bg, sent

    def test_the_file_round_trips_and_a_saved_state_decides_as_before(self):
        f = talk_tg_wire.IntakeFile(self.path)
        self.assertIsNone(f.load())
        top = 2**63 - 1
        for state in ((0, frozenset()), (7, frozenset({2, 7})), (top, frozenset({1, top}))):
            self.assertIs(f.keep(state), True)
            self.assertEqual(f.load(), state)
        for bad in ((1, frozenset({2})), (top + 1, frozenset()), (-1, frozenset()), None, ("1",), 5):
            self.assertIs(f.keep(bad), False)  # keep never writes a file the next load refuses
        self.assertEqual(f.load(), (top, frozenset({1, top})))
        self.path.write_bytes(b"6 4")  # 4 refused, 3-6 decided before the restart
        bg, sent = self.make([item(u) for u in range(3, 10)])
        bg._round()
        self.assertEqual((list(bg._admitted), sent, bg.inner.acks), ([3, 5, 6, 7], [BUSY, BUSY], [4, 8, 9]))
        self.assertEqual(self.path.read_bytes(), b"9 4 8 9")  # saved before it showed

    def test_a_failed_save_shows_nothing_and_the_next_round_decides_again(self):  # variant d
        texts, ok = [], [False]
        bg, sent = self.make([item(u) for u in range(1, 7)],
                             NS(load=lambda: None, close=lambda: None,
                                keep=lambda s: texts.append(" ".join(map(str, (s[0], *sorted(s[1]))))) or ok[0]))
        bg._round()
        self.assertEqual((bg._admitted, sent, bg.inner.acks, texts), ({}, [], [], ["6 5 6"]))
        ok[0] = True
        bg._round()
        self.assertEqual((list(bg._admitted), sent, bg.inner.acks, texts), ([1, 2, 3, 4], [BUSY, BUSY], [5, 6],
                                                                             ["6 5 6", "6 5 6"]))

    def test_close_after_the_save_still_sends_the_saved_busy(self):  # variant e
        box = []
        bg, sent = self.make([item(u) for u in range(1, 7)],
                             NS(load=lambda: None, keep=lambda _s: box[0].close() or True, close=lambda: None))
        box.append(bg)
        bg._round()
        self.assertEqual((sent, bg.inner.acks, bg._admitted), ([BUSY, BUSY], [], {}))

    def test_out_of_range_uids_never_reach_the_file(self):  # variant f
        hostile = [{"id": "tg.x", "handle": h} for h in (2**63, 10**400, 0, -1, True, False)]
        bg, sent = self.make(hostile + [item(1)])
        bg._round()
        self.assertEqual((list(bg._admitted), sent, self.path.read_bytes()), ([1], [], b"1"))

    def test_a_bad_intake_file_decides_nothing_and_is_counted(self):  # variant g
        def check(data):
            self.path.write_bytes(data)
            bg, sent = self.make([item(u) for u in range(1, 7)])
            bg._round()
            bg._round()
            self.assertEqual((bg._admitted, sent, bg.inner.acks, bg.state_errors), ({}, [], [], 2))
            self.assertEqual(self.path.read_bytes(), data)  # never overwritten
        adversarial.each(self, BAD_FILES + (b"1" * (talk_tg_wire.INTAKE_MAX_BYTES + 1),), check)
        self.path.unlink()
        self.path.mkdir()  # not a regular file
        bg, sent = self.make([item(1)])
        bg._round()
        self.assertEqual((bg._admitted, sent, bg.state_errors), ({}, [], 1))

    def test_a_linked_or_swapped_intake_file_decides_nothing(self):  # variant g: the lstat and fstat checks
        self.path.write_bytes(b"1")  # a valid file: only the file type check can refuse it
        link = os.stat_result((0o120777,) + (0,) * 9)  # S_IFLNK: lstat sees a link, not its target
        pipe = os.stat_result((0o010666,) + (0,) * 9)  # S_IFIFO: swapped in between lstat and open
        for name, fake in (("lstat", link), ("fstat", pipe)):
            bg, sent = self.make([item(2)])
            with self.subTest(name), mock.patch.object(talk_tg_wire.os, name, return_value=fake):
                bg._round()
            self.assertEqual((bg._admitted, sent, bg.inner.acks, bg.state_errors), ({}, [], [], 1))
        self.assertEqual(self.path.read_bytes(), b"1")


class RaceTest(unittest.TestCase):
    def test_worker_and_intake_threads_share_one_background(self):
        bg, sent, _ = make(item(u) for u in range(1, 9))
        errors, acked, peak = [], set(), []

        def worker():
            try:
                for _ in range(300):
                    for got in bg.take(8):
                        peak.append(len(bg._admitted))
                        if bg.ack(got["handle"]):
                            acked.add(got["handle"])
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)
        thread = threading.Thread(target=worker)
        with mock.patch.object(talk_tg_wire, "INTAKE_SECONDS", 0.001):
            thread.start()
            for _ in range(300):
                bg._round()
            thread.join(10.0)
            for got in bg.take(8):  # the worker's last pass: whatever the race left held
                if bg.ack(got["handle"]):
                    acked.add(got["handle"])
            bg._round()
        bg.close()
        self.assertEqual(errors, [])
        self.assertLessEqual(max(peak, default=0), talk_tg_wire.INTAKE_BOUND)
        refused = set(bg.inner.acks) - acked
        self.assertEqual(sorted(acked | refused), list(range(1, 9)))  # TGINTAKE1FIX F3: each uid decided once
        self.assertEqual(len(sent), len(refused))  # each refused uid got exactly one BUSY
        self.assertEqual(set(bg.inner.acks), acked | refused)  # and the inner inbox was acked for all of them


class RestartTest(tw.Base):
    """Acceptance 3 on the real TgInbox + offset file: a keyed fake core (record once, reply once, ack)."""

    def drive(self, crash, log, replies):
        got, _made = self.build(updates=[text(5, "A")])
        inbox = got["tg_inbox"]
        items = tw.drain(inbox)
        for it in items:
            if crash == "fetch":
                break  # died between fetch and record
            log.setdefault("in:pc:" + it["id"], it["text"])
            if "reply:" + it["id"] not in log:
                log["reply:" + it["id"]] = "re:" + it["text"]
                replies.append(it["id"])
            if crash == "ack":
                break  # record and reply landed, the ack (offset) did not
            self.assertIs(inbox.ack(it["handle"]), True)
            tw.settle(inbox)
        inbox.close()
        return [it["id"] for it in items]

    def test_crash_between_fetch_and_record_redelivers_and_records_once(self):
        log, replies = {}, []
        self.assertEqual(self.drive("fetch", log, replies), ["tg.5"])
        self.assertEqual(log, {})
        self.assertEqual(self.drive(None, log, replies), ["tg.5"])  # re-delivered, never lost
        self.assertEqual(self.drive(None, log, replies), [])  # recorded and acked: the offset passed it
        self.assertEqual((log, replies), ({"in:pc:tg.5": "A", "reply:tg.5": "re:A"}, ["tg.5"]))

    def test_crash_after_record_before_the_offset_never_answers_twice(self):
        log, replies = {}, []
        self.assertEqual(self.drive("ack", log, replies), ["tg.5"])
        self.assertEqual(self.drive(None, log, replies), ["tg.5"])
        self.assertEqual(self.drive(None, log, replies), [])
        self.assertEqual(replies, ["tg.5"])

    def restarted(self):
        """TGINTAKE1FIX F1, the reviewer's case: 5 done (offset 6), 6-8 held, 9 BUSY, 10 held; then a restart."""
        got, made = self.build(updates=[text(u, "t%d" % u) for u in range(5, 10)])
        bg, client = got["tg_inbox"], made[-1]
        self.addCleanup(bg.close)
        self.assertTrue(until(bg, lambda: len(bg._admitted) == 4))
        self.assertEqual((sorted(bg._admitted), sum(BUSY in s for s in said(client))), ([5, 6, 7, 8], 1))
        self.assertIs(bg.ack(5), True)
        client.updates.append(text(10, "t10"))
        self.assertTrue(until(bg, lambda: 10 in bg._admitted))
        self.assertEqual(sorted(bg._admitted), [6, 7, 8, 10])
        bg.close()
        got, made = self.build(updates=[text(u, "t%d" % u) for u in range(5, 11)])
        bg = got["tg_inbox"]
        self.addCleanup(bg.close)
        until(bg, lambda: len(bg._admitted) >= 4)
        return bg, made[-1]

    def test_a_busy_uid_is_never_admitted_after_a_restart(self):  # variant a
        bg, _ = self.restarted()
        self.assertNotIn(9, bg._admitted)

    def test_b_held_uid_is_never_refused_and_lost_after_a_restart(self):  # variant b
        bg, _ = self.restarted()
        self.assertEqual(sorted(bg._admitted), [6, 7, 8, 10])

    def test_c_restart_sends_no_second_busy(self):  # variant c
        _, client = self.restarted()
        self.assertEqual([s for s in said(client) if BUSY in s], [])


class Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append("%s %r" % (record.msg, record.args))


def host_inbox_state(got):
    """The intake buffer's held uids and finished uids, for a failure message."""
    bg = got["tg_inbox"]
    return [("admitted", sorted(bg._admitted)), ("handled", sorted(bg._handled)), ("rounds", bg.rounds)]


class ServiceTest(tw.Base):
    """Acceptance 1, 2, 4, 5 on service_host.build: a fake client, a brain that blocks on an Event."""

    def host(self, got, brain):
        binds = []
        store = NS(load=lambda *_a: fsh.port.Refusal("missing"), load_address=lambda *_a: fsh.port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": brain, "wall": lambda: 1_700_000_000,
                 "server_options": {"auth_delay": 0, "socket_factory":
                                    lambda: fsh.TailnetSocket(binds, {"127.0.0.1", fsh.REMOTE})},
                 "dictation": fsh._no_home_dictation, "tts": fsh._no_tts,
                 "telegram": lambda *_a, **_k: got, "phone_interval": 0.01, "out_root": lambda *_a: None,
                 # LEDGERBIRTH1: none is born here, so a ledger file is still one that a turn made
                 "ledger": lambda _root: ("there", ())}
        config = fsh.service_config.ServiceConfig(remote_bind=fsh.REMOTE, telegram_enabled=True)
        host = fsh.service_host.build(self.root, config, parts)
        self.assertIsNone(host.start())
        self.addCleanup(host.stop, 5.0)
        return host

    def spy(self):
        opened, real = [], io.open

        def watch(file, *a, **k):
            if isinstance(file, (str, bytes, os.PathLike)):
                opened.append(os.fsdecode(file))
            return real(file, *a, **k)
        for target in (builtins, io):
            patch = mock.patch.object(target, "open", watch)
            patch.start()
            self.addCleanup(patch.stop)
        logs, root = Records(), logging.getLogger()
        root.addHandler(logs)
        self.addCleanup(root.removeHandler, logs)
        self.addCleanup(root.setLevel, root.level)
        root.setLevel(logging.DEBUG)
        return opened, logs

    def test_phone_messages_are_recorded_during_a_turn_and_answered_in_order(self):
        gate, entered, asked = threading.Event(), threading.Event(), []

        class Brain:
            def ask(self, question, **_k):
                asked.append(question)
                if question == "A":
                    entered.set()
                    gate.wait(10.0)
                # "re:X" reads as a URL scheme: telegram_out refuses it (token_or_url_in_output), so it never sends
                return fsh.brain_port.Reply("cevap " + question, False, fsh.brain_port.Counters(0, 0.0, 0, 0))
        opened, logs = self.spy()
        got, made = self.build(updates=[text(5, "A")])
        client, before = made[-1], set(threading.enumerate())
        with mock.patch.object(talk_tg_wire, "INTAKE_SECONDS", 0.02):
            host = self.host(got, Brain)
            self.addCleanup(gate.set)
            self.assertTrue(entered.wait(5.0))
            client.updates.extend([text(6, "B"), text(7, "C"), text(8, "D")])
            for uid in (6, 7, 8):  # acceptance 1 and 5: the worker steps (records, publishes) during the turn
                self.assertTrue(poll(lambda: recorded(self.root, "in:pc:tg.%d" % uid)), uid)
            # acceptance 5 and CK13: the pane shows the recorded phone rows during the turn, locally
            # (LOCAL_DEVICE) and remotely (net_server Harness); the view is rebuilt a step after the record
            remote = nsrv.Harness(self, service=host._service,  # its registry inside this test's root, like the host's
                                  registry=lambda _tmp: nsrv.devices.Registry(self.root / "remote"))
            key = remote.pair()[1]

            def panes():
                status, body = remote.ask(nsrv.req("GET", "/view?since=0", key=key))
                self.assertEqual(status, 200)
                return host._service.view(fsh.port.LOCAL_DEVICE), nsrv.wire.decode_view(body)[2]
            during = ("thinking", ["A", "B", "C", "D"])
            self.assertTrue(poll(lambda: all((p.ring, [r.text for r in p.rows]) == during for p in panes())),
                            [(p.ring, [r.text for r in p.rows]) for p in panes()])
            self.assertEqual(asked, ["A"])
            client.updates.append(text(9, "E"))  # acceptance 2: a fifth unanswered message
            self.assertTrue(poll(lambda: sum(BUSY in s for s in said(client)) == 1))
            gate.set()
            # TGINTAKE1FIX F5: answered in order on the phone (the outbound sender's sendMessage calls)
            answers = ["cevap " + q for q in "ABCD"]
            self.assertTrue(poll(lambda: all(any(a in s for s in said(client)) for a in answers), 1000),
                            (asked, sorted(host_inbox_state(got)), said(client), host._counts))
            sends = said(client)
            self.assertEqual(sorted(answers, key=lambda a: min(i for i, s in enumerate(sends) if a in s)), answers)
            self.assertEqual(sum(BUSY in s for s in said(client)), 1)
            self.assertEqual(asked, ["A", "B", "C", "D"])
            for pane in panes():  # CK13: both setups show the phone turns in order after the turn
                shown = [row.text for row in pane.rows]
                self.assertEqual([t for t in shown if t in "ABCDE"], ["A", "B", "C", "D"], shown)
            self.assertFalse(recorded(self.root, "in:pc:tg.9"))
            self.assertEqual(host.stop(2.0), "stopped")  # acceptance 4
        self.assertEqual([t for t in threading.enumerate() if t.name == "tg-intake" and t not in before], [])
        secret = tw.SECRET  # K24: never in files, argv or logs
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(secret.encode(), path.read_bytes(), path)
        self.assertFalse(any(secret in arg for arg in sys.argv))
        self.assertFalse(any(secret in line for line in logs.lines))
        top = os.path.abspath(self.root)
        for name in opened:
            low = os.path.abspath(name).lower()
            self.assertFalse("jarvis.db" in low or os.sep + ".jarvis" in low or ".env" in os.path.basename(low), name)
            if "talk" in low.split(os.sep):
                self.assertTrue(low.startswith(top.lower()), name)


if __name__ == "__main__":
    unittest.main()
