"""FACERACE1 (from AUD1R): one service_host, three windows sending at once.

The Predator window (local loopback, in process), the Nitro window (a paired device on the remote_bind
server) and the phone (a Telegram inbox item) each send one text per round, released together by a
Barrier(3), for 50 rounds. Every input must make one talk-log input line, one brain turn and one answer
line; no duplicates. Fakes only: brain, Telegram client/inbox/delivery log, store, dictation, tts, and the
listener (nothing binds). The clock and wall are injected. An audit hook records every file open, socket
connect and process start while the host runs: no live DB, no ~/.jarvis, no .env*, no network, no process.
"""
from __future__ import annotations

import itertools
import os
import re
import sys
import threading
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace as NS

from jarvis import brain_port, talk_tg_out
from jarvis import talk_boundary as tb
from jarvis.face import net_server, port, service_config, service_host, wire
from jarvis.face.port import Command
from tests.test_face_host_feed import NOW, make_root
from tests.test_face_host_parity import Transcriber, _speaking_tts
from tests.test_face_local_service import until
from tests.test_face_net_server import TAIL, FakeConn, req
from tests.test_face_service_host import REMOTE

ROUNDS = 50
SPEAK_ROUNDS = 20  # FACERACE1FIX: L and R speak_request rounds, released together by a Barrier(2)
SIDES = ("L", "R", "T")  # L: Predator local window, R: Nitro remote window, T: phone (Telegram)
QUESTION = re.compile(r"q-([LRT]\d\d)-q")
RECEIPT = re.compile(r"in:pc:[0-9a-f]+-\d{9}")
BUSY_TRIES = 20  # a documented "busy" answer (HTTP 503 / Refusal("busy")) is retried, never counted as sent
_AUDIT = {"armed": False, "events": []}


def _audit(event, args):
    if _AUDIT["armed"] and event in ("open", "os.open", "socket.connect", "subprocess.Popen", "os.system"):
        _AUDIT["events"].append((event, args[0] if args else None))


sys.addaudithook(_audit)  # cannot be removed: _AUDIT["armed"] gates it


def forbidden(events):
    """The recorded events that touch a protected path, the network or a process."""
    db_tail = os.sep + os.path.join("data", "jarvis.db")
    home = os.path.normcase(str(Path.home() / ".jarvis"))
    bad = []
    for event, target in events:
        if event != "open" and event != "os.open":
            bad.append((event, repr(target)))
            continue
        if type(target) is int:  # an fd: already opened by a path open recorded here
            continue
        try:
            path = os.path.normcase(os.path.abspath(os.fsdecode(target)))
        except (TypeError, ValueError):
            continue
        if (path.endswith(os.path.normcase(db_tail)) or path == home or path.startswith(home + os.sep)
                or os.path.basename(path).startswith(".env")):
            bad.append((event, path))
    return bad


def question(side, n):
    return f"soru q-{side}{n:02d}-q"


class CountingBrain:
    """Fake brain: one turn per ask, answering the asked question's token; no model, no process."""

    def __init__(self):
        self.lock = threading.Lock()
        self.turns = []

    def ask(self, packet, entry=""):
        found = QUESTION.findall(packet) if type(packet) is str else []
        token = found[-1] if found else "?"
        with self.lock:
            self.turns.append(token)
            n = len(self.turns)
        return brain_port.Reply(f"cevap a-{token}-a", False, brain_port.Counters(n, 0.0, 0, 0))


class Ok:
    """The Telegram client's success class, by name (talk_tg_out reads the class name)."""


class Phone:
    """Fake Telegram: the update inbox (TgInbox item shape), the client that records sends, the delivery log."""

    def __init__(self):
        self.lock = threading.Lock()
        self.items, self.acked, self.sent, self.log = [], [], [], {}
        self.update = itertools.count(5000)

    def push(self, text):
        uid = next(self.update)
        with self.lock:
            self.items.append({"id": "tg.%d" % uid, "kind": "text", "text": text, "handle": uid})

    def take(self, limit):
        with self.lock:
            return [dict(item) for item in self.items[:limit]]

    def ack(self, handle):
        with self.lock:
            self.acked.append(handle)
            self.items = [i for i in self.items if handle not in (i["handle"], i["id"])]
        return True

    def call(self, method, body):
        with self.lock:
            self.sent.append(repr(body))
        return Ok()

    def read(self):
        with self.lock:
            return [dict(rec) for rec in self.log.values()]

    def append(self, key, rec):
        with self.lock:
            if key in self.log:
                return "exists"
            self.log[key] = dict(rec)
            return "ok"

    def copies(self, token):
        with self.lock:
            return sum(f"a-{token}-a" in body for body in self.sent)


class HostRaceTests(unittest.TestCase):
    def start(self):
        """The real host over a temp root, remote_bind and Telegram on; fakes for every outside part."""
        servers, ticks, self.lines = [], itertools.count(1000, 10), []
        self.brain, self.phone = CountingBrain(), Phone()

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")  # in-process: nothing binds

        def telegram(_root, _config):
            return {"client": self.phone, "tg_inbox": self.phone, "delivery_log": self.phone, "chat_id": 12345,
                    "redact": lambda _text: NS(flagged=False)}

        def phone_step(lines, log, client, now, settings, **kw):  # no 20-reply notice: every reply is sent
            return talk_tg_out.step(lines, log, client, now, {**settings, "cap": 10_000}, **kw)

        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": lambda: self.brain, "clock": lambda: float(next(ticks)),
                 "wall": lambda: NOW, "dictation": lambda _talk: Transcriber(), "tts": _speaking_tts,
                 "serve": serve, "telegram": telegram, "phone_interval": 0.01, "phone_step": phone_step}
        _AUDIT["events"].clear()
        _AUDIT["armed"] = True
        self.addCleanup(_AUDIT.update, armed=False)
        self.root = make_root(self)
        cfg = service_config.ServiceConfig(port=47123, remote_bind=REMOTE, telegram_enabled=True)
        self.host = service_host.build(self.root, cfg, parts)
        self.assertIsNone(self.host.start(say=self.lines.append))
        self.addCleanup(self.host.stop, 5.0)
        self.assertEqual(2, len(servers))  # servers[0]: Predator loopback, servers[1]: Nitro remote_bind
        self.servers = servers
        paired = self.host._registry.pair(self.host._registry.issue_code(NOW), "phone", NOW)
        self.key, self.device = paired.key, paired.device.id
        self.busy = Counter()

    def local_send(self, text):
        for _ in range(BUSY_TRIES):
            got = self.host._service.send({"name": "send_text", "text": text}, device="")
            if getattr(got, "reason", None) != "busy":
                return repr(got)
            self.busy["L"] += 1
            threading.Event().wait(0.01)
        return repr(got)

    def remote_send(self, text):
        raw = req("POST", "/command", wire.encode_command(Command("send_text", text=text)), self.key)
        for _ in range(BUSY_TRIES):
            conn = FakeConn(raw)
            self.servers[1].handle_connection(conn, TAIL)
            head, _, body = conn.sent.partition(b"\r\n\r\n")
            status = int(head.split(b" ")[1])
            if status != 503:
                break
            self.busy["R"] += 1
            threading.Event().wait(0.01)
        return f"{status} {body.decode('utf-8', 'replace')}"

    def race(self):
        """Barrier(3), ROUNDS rounds: the local send, the remote send and one Telegram item at once."""
        receipts, problems = {}, []
        for n in range(ROUNDS):
            gate = threading.Barrier(3)

            def side(name, act, n=n, gate=gate):
                try:
                    gate.wait(10)
                    receipts[f"{name}{n:02d}"] = act(question(name, n))
                except Exception as exc:  # noqa: BLE001 - reported below, never swallowed
                    problems.append(f"{name}{n:02d}: {exc!r}")

            workers = [threading.Thread(target=side, args=("L", self.local_send)),
                       threading.Thread(target=side, args=("R", self.remote_send)),
                       threading.Thread(target=side, args=("T", self.phone.push))]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(30)
            # TURNQUEUE1RFIX2: the next round starts once this round is answered (3 at once, never a QUEUE_DEPTH overflow)
            until(lambda n=n: {f"{s}{n:02d}" for s in SIDES} <= set(self.log_counts()[1]), rounds=6000)
        self.assertEqual([], problems)
        return receipts

    def log_counts(self):
        """Per token: (input lines, answer lines, line key of its input) in the one talk log."""
        lines = self.host._log.read()
        ins, outs, keys = Counter(), Counter(), {}
        for line in lines if type(lines) is list else []:
            text, key = str(line.get("text", "")), str(line.get("key", ""))
            if key.startswith("in:") and line.get("kind") in tb.IN_KINDS:
                for token in QUESTION.findall(text):
                    ins[token] += 1
                    keys[token] = key
            elif line.get("kind") in tb.REPLY_KINDS:
                for token in re.findall(r"a-([LRT]\d\d)-a", text):
                    outs[token] += 1
        return ins, outs, keys

    def remote_view(self):
        conn = FakeConn(req("GET", "/view?since=0", key=self.key))
        self.servers[1].handle_connection(conn, TAIL)
        return wire.decode_view(conn.sent.partition(b"\r\n\r\n")[2])[2]

    def test_race_three_windows_fifty_rounds_one_turn_and_one_answer_per_input(self):
        self.start()
        receipts = self.race()
        tokens = [f"{s}{n:02d}" for s in SIDES for n in range(ROUNDS)]
        once = dict.fromkeys(tokens, 1)
        self.assertTrue(until(lambda: set(self.log_counts()[1]) >= set(tokens), rounds=6000),
                        f"answered: {len(self.log_counts()[1])}/{len(tokens)}, lines: {self.lines}")
        ins, outs, keys = self.log_counts()
        self.assertEqual(once, dict(ins))  # A3: one talk-log input line per input, no duplicate
        self.assertEqual(once, dict(outs))  # A3: one answer line per input
        with self.brain.lock:
            self.assertEqual(Counter(once), Counter(self.brain.turns))  # A3: one brain turn per input
        for token in tokens[:2 * ROUNDS]:  # A4 (the per-sender part that holds): each receipt names its own input
            self.assertEqual({keys[token]}, set(RECEIPT.findall(receipts[token])), token)
        phone = [t for t in tokens if t.startswith("T")]
        self.assertTrue(until(lambda: all(self.phone.copies(t) >= 1 for t in phone), rounds=3000))
        self.assertEqual(dict.fromkeys(phone, 1), {t: self.phone.copies(t) for t in phone})  # A4: once to the phone
        self.assertEqual([], self.phone.items)  # every Telegram item was taken and acked once
        self.assertEqual([], self.host._service._inner._said)  # A5/F5: no spoken answer, so said stays empty
        local, remote = self.host._service.view(port.LOCAL_DEVICE), self.remote_view()
        self.assertEqual(([], []), (list(local.conveyor_requests), list(remote.conveyor_requests)))
        self.assertEqual([], [p.name for p in (self.root / "talk" / "state").rglob("*conv*")])  # no conveyor call
        # AUD1R A4 as written cannot hold (reported BLOCKED): the conversation rows are the one common view
        # (VIEWDEV1) and the phone step copies every reply (ADR K1/K6), the PC windows' answers too.
        self.assertTrue(until(lambda: all(self.phone.copies(t) == 1 for t in tokens[:2 * ROUNDS]), rounds=3000))
        self.assertTrue(any(f"a-R{n:02d}-a" in repr(local) for n in range(ROUNDS)))
        self.host.stop(5.0)
        _AUDIT["armed"] = False
        self.assertTrue(any(event == "open" for event, _ in _AUDIT["events"]))  # the hook saw the run's opens
        self.assertEqual([], forbidden(_AUDIT["events"]))  # N2/N3: no protected path, socket or process
        sys.stderr.write(f"FACERACE1 busy retries: {dict(self.busy)}\n")

    def test_race_local_and_remote_speak_request_each_start_sees_one_said_row_of_its_own(self):
        """A5/F5 (FACERACE1FIX): L and R speak a shown JARVIS row at once; `said` holds exactly the one
        requested row while start() runs, one start() per accepted request, and is empty again after."""
        self.start()
        self.local_send(question("L", 0))
        self.remote_send(question("R", 0))
        self.assertTrue(until(lambda: {"L00", "R00"} <= set(self.log_counts()[1]), rounds=6000))
        inner = self.host._service._inner
        speaker = inner._speaker  # the one Speaker the host built from the fake tts part
        self.assertIsInstance(speaker, service_host.talk_tts.Speaker)
        self.assertIs(inner._said, speaker._read())  # the list the service fills is the one the Speaker reads

        def rows():  # each device's own view, its own shown answer row (the view may lag the log)
            local, remote = self.host._service.view(port.LOCAL_DEVICE), self.remote_view()
            return {device: next((r for r in view.rows if r.who == port.WHO["jarvis"] and f"a-{token}-a" in str(r.text)), None)
                    for device, view, token in ((port.LOCAL_DEVICE, local, "L00"), (self.device, remote, "R00"))}
        self.assertTrue(until(lambda: None not in rows().values(), rounds=6000))
        mine = rows()
        self.assertNotEqual(mine[port.LOCAL_DEVICE].text, mine[self.device].text)  # a crossed row would show
        seen, seen_lock, real = [], threading.Lock(), speaker.start

        def recording(device, entry_id):  # what start() sees in `said`, then the real start
            first = [dict(r) for r in speaker._read()]
            threading.Event().wait(0.005)  # widen the window: without _speak_lock the other side overwrites `said`
            with seen_lock:
                seen.append((device, first + [dict(r) for r in speaker._read()]))
            return real(device, entry_id)
        speaker.start = recording

        def local_speak():
            return type(self.host._service.send({"name": "speak_request", "entry_id": mine[port.LOCAL_DEVICE]
                                                 .entry_id}, device="")) is Command

        def remote_speak():
            conn = FakeConn(req("POST", "/command", wire.encode_command(
                Command("speak_request", entry_id=mine[self.device].entry_id)), self.key))
            self.servers[1].handle_connection(conn, TAIL)
            head, _, body = conn.sent.partition(b"\r\n\r\n")
            return head.startswith(b"HTTP/1.1 200") and wire.decode_command_response(body) == (None, None)

        accepted, problems = [], []
        for _ in range(SPEAK_ROUNDS):
            gate = threading.Barrier(2)

            def side(act, gate=gate):
                try:
                    gate.wait(10)
                    accepted.append(act())
                except Exception as exc:  # noqa: BLE001 - reported below, never swallowed
                    problems.append(repr(exc))
            workers = [threading.Thread(target=side, args=(local_speak,), daemon=True),
                       threading.Thread(target=side, args=(remote_speak,), daemon=True)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(30)
                self.assertFalse(worker.is_alive(), "speak_request deadlocked")
        self.assertEqual([], problems)
        self.assertEqual([True] * 2 * SPEAK_ROUNDS, accepted)  # every speak request was accepted
        self.assertEqual(accepted.count(True), len(seen))  # one start() per accepted request
        self.assertEqual(Counter({port.LOCAL_DEVICE: SPEAK_ROUNDS, self.device: SPEAK_ROUNDS}),
                         Counter(device for device, _ in seen))
        for device, said in seen:  # exactly one row, its own device's row text, before and after the wait
            self.assertEqual([mine[device].text] * 2, [r.get("text") for r in said], device)
        self.assertEqual([], inner._said)  # A5/F5: emptied after every start()
        self.host.stop(5.0)
        _AUDIT["armed"] = False
        self.assertEqual([], forbidden(_AUDIT["events"]))  # no protected path, socket or process


if __name__ == "__main__":
    unittest.main()
