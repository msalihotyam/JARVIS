"""TURNQUEUE1R: typed turns queue up to QUEUE_DEPTH behind the asked one; overflow is a typed busy; one ask per entry."""
from __future__ import annotations

import builtins
import io
import itertools
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis.face import devices, net_server, port, service_config, service_host, status_word, wire
from jarvis.face import local_service as ls
from jarvis.face.local_service import Inbox, KeyedFile, LocalService
from jarvis.face.port import Command, Refusal
from tests.adversarial import each
from tests.test_face_host_feed import NOW, make_root
from tests.test_face_host_parity import Transcriber, _speaking_tts
from tests.test_face_net_server import TAIL, FakeConn, Harness, cmd, req
from tests.test_face_service_host import Brain as HostBrain

BASE = port.present([], {"ring": "thinking"}, None, "yazili", "small", "ok")


def until(pred, rounds=2000):
    for _ in range(rounds):
        if pred():
            return True
        threading.Event().wait(0.01)
    return False


def text(value):
    return {"name": "send_text", "text": value}


class Tick:
    def __init__(self):
        self._n, self._lock = 1, threading.Lock()

    def now(self):
        with self._lock:
            self._n += 1
            return self._n


class Brain:
    """Records each entry asked; blocks on the gate so turns pile up."""

    def __init__(self, gate):
        self.entries, self.gate = [], gate

    def ask(self, question, entry=""):
        self.entries.append(entry)
        self.gate.wait(30)
        return "ok:" + question


class Recorded(Inbox):
    def __init__(self):
        super().__init__()
        self.puts = []

    def put(self, item):
        self.puts.append(dict(item))
        return super().put(item)


class Case(unittest.TestCase):
    def service(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        gate, inbox = threading.Event(), Recorded()
        brain = Brain(gate)
        svc = LocalService(inbox, KeyedFile(Path(tmp.name) / "log.jsonl"), brain, Tick())
        self.addCleanup(svc.stop)
        self.addCleanup(gate.set)  # runs before stop
        return svc, inbox, brain, gate

    def ids(self, inbox):
        return [item["id"] for item in inbox.puts]


class QueueTests(Case):
    def test_depth_constant_matches_the_port_cap(self):
        self.assertEqual((ls.QUEUE_DEPTH, port.WAITING_MAX), (3, 3))

    def test_fifth_send_is_busy_no_put_no_id_consumed(self):
        svc, inbox, brain, gate = self.service()
        got = [svc.send(text(f"t{i}")) for i in range(5)]
        self.assertEqual([type(g) for g in got], [Command] * 4 + [Refusal])
        self.assertEqual(got[4], Refusal("busy"))
        self.assertEqual(len(inbox.puts), 4)
        self.assertTrue(until(lambda: svc.view().waiting == 3))
        gate.set()
        self.assertTrue(until(lambda: len(brain.entries) == 4 and svc.view().waiting == 0))
        self.assertTrue(until(lambda: type(svc.send(text("t5"))) is Command))
        self.assertEqual([int(i[-9:]) for i in self.ids(inbox)], [1, 2, 3, 4, 5])  # the busy one took no id

    def test_busy_is_fixed_ascii_and_never_echoes(self):
        svc, _inbox, _brain, _gate = self.service()
        secret = "gizli şifre 12345"
        for _ in range(4):
            svc.send(text(secret))
        busy = svc.send(text(secret))
        self.assertEqual(busy, Refusal("busy"))
        self.assertTrue(busy.reason.isascii())
        self.assertNotIn(secret, repr(busy))

    def test_waiting_counts_up_while_busy(self):
        svc, _inbox, brain, _gate = self.service()
        svc.send(text("a"))
        self.assertTrue(until(lambda: len(brain.entries) == 1 and svc.view().ring == "thinking"))
        self.assertEqual(svc.view().waiting, 0)
        for n in (1, 2, 3):
            svc.send(text(f"w{n}"))
            self.assertTrue(until(lambda n=n: svc.view().waiting == n))

    def test_restart_starts_with_an_empty_queue(self):
        # TURNQUEUE1RFIX F2: a turn never acked (core crashed in ask) keeps its place only until the service restarts
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path, old_gate, new_gate = Path(tmp.name) / "log.jsonl", threading.Event(), threading.Event()
        old = LocalService(Inbox(), KeyedFile(path), Brain(old_gate), Tick())
        self.addCleanup(old.stop)
        self.addCleanup(old_gate.set)
        for i in range(4):
            old.send(text(f"o{i}"))
        self.assertTrue(until(lambda: old.view().waiting == 3))
        self.assertEqual(old.send(text("o4")), Refusal("busy"))
        old.stop(timeout=0.2)  # the crashed core stays stuck in ask; only the restart matters
        brain = Brain(new_gate)
        new = LocalService(Inbox(), KeyedFile(path), brain, Tick())  # the restarted service on the same log
        self.addCleanup(new.stop)
        self.addCleanup(new_gate.set)
        self.assertEqual(new.view().waiting, 0)
        got = [new.send(text(f"n{i}")) for i in range(4)]
        self.assertEqual([type(g) for g in got], [Command] * 4)  # the old turns hold no place
        self.assertTrue(until(lambda: len(brain.entries) == 1 and new.view().waiting == 3))

    def test_five_threads_one_busy_four_asked_in_order(self):
        svc, inbox, brain, gate = self.service()
        barrier, got, lock = threading.Barrier(5), [], threading.Lock()

        def go(i):
            barrier.wait(10)
            out = svc.send(text(f"p{i}"))
            with lock:
                got.append(out)

        opened = []
        real = builtins.open

        def spy(file, *a, **k):
            opened.append(str(file))
            return real(file, *a, **k)

        with mock.patch("builtins.open", spy), mock.patch("io.open", spy):
            threads = [threading.Thread(target=go, args=(i,)) for i in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertEqual(sorted(type(g).__name__ for g in got), ["Command"] * 4 + ["Refusal"])
            self.assertEqual([g for g in got if type(g) is Refusal], [Refusal("busy")])
            gate.set()
            self.assertTrue(until(lambda: len(brain.entries) == 4 and svc.view().waiting == 0))
        self.assertEqual(brain.entries, ["in:pc:" + i for i in self.ids(inbox)])  # in order, none lost, none twice
        for path in opened:
            self.assertNotIn("jarvis.db", path)
            self.assertNotIn(".jarvis", path)
        self.assertIs(io.open, builtins.open)


class DedupeTests(Case):
    def test_inbox_drops_and_counts_a_duplicate_id(self):
        box = Inbox()
        box.put({"id": "a", "kind": "text", "text": "x"})
        box.put({"id": "a", "kind": "text", "text": "x"})
        box.put({"id": "b", "kind": "text", "text": "y"})
        self.assertEqual(box.duplicates, 1)
        self.assertEqual([i["id"] for i in box.take(10)], ["a", "b"])

    def test_recovery_requeue_racing_a_send_is_asked_once(self):
        svc, inbox, brain, gate = self.service()
        barrier = threading.Barrier(2)
        svc.send(text("first"))
        rid = self.ids(inbox)[0]

        def recover():
            barrier.wait(10)
            inbox.put({"id": rid, "kind": "text", "text": "first"})  # turn_jobs.recover_at_start's re-put

        t = threading.Thread(target=recover)
        t.start()
        barrier.wait(10)
        svc.send(text("second"))
        t.join(10)
        self.assertEqual(inbox.duplicates, 1)
        gate.set()
        self.assertTrue(until(lambda: len(brain.entries) == 2 and svc.view().waiting == 0))
        inbox.put({"id": rid, "kind": "text", "text": "first"})  # a late re-put after the answer
        svc.send(text("third"))
        self.assertTrue(until(lambda: len(brain.entries) == 3 and inbox.take(10) == []))
        self.assertEqual(brain.entries.count("in:pc:" + rid), 1)
        self.assertEqual(len(set(brain.entries)), 3)


class PortWireTests(unittest.TestCase):
    def test_default_is_zero_and_valid_values_ride(self):
        self.assertEqual(BASE.waiting, 0)
        for n in (0, 1, 3):
            self.assertEqual(port.present([], {"ring": "thinking"}, None, "yazili", "small", "ok", waiting=n).waiting, n)

    def test_port_refuses_bad_type_or_range(self):
        each(self, [True, False, -1, 4, "1", 1.0, None, 2**53], lambda v: self.assertEqual(
            port.present([], {"ring": "thinking"}, None, "yazili", "small", "ok", waiting=v), Refusal("waiting")))

    def test_wire_roundtrip_and_old_clients_read_zero(self):
        vm = port.present([], {"ring": "thinking"}, None, "yazili", "small", "ok", waiting=2)
        body = wire.encode_view("b1", 1, vm)
        self.assertEqual(wire.decode_view(body)[2].waiting, 2)
        self.assertEqual(wire.encode_view("b1", 1, BASE), wire.encode_view("b1", 1, BASE))
        self.assertNotIn(b"waiting", wire.encode_view("b1", 1, BASE))  # default omitted: old bytes unchanged
        data = json.loads(body)
        del data["view"]["waiting"]
        self.assertEqual(wire.decode_view(json.dumps(data).encode()), ("b1", 1, BASE))

    def test_wire_refuses_bad_waiting_bytes(self):
        data = json.loads(wire.encode_view("b1", 1, BASE))

        def bad(value):
            data["view"]["waiting"] = value
            try:
                got = wire.decode_view(json.dumps(data).encode())
            except wire.WireError as exc:
                got = exc
            self.assertIsInstance(got, wire.WireError)

        each(self, [True, -1, 4, "2", 2.0, None, [], 10**30], bad)


class StatusWordTests(unittest.TestCase):
    def test_queued_word_only_while_busy(self):
        for n in (1, 2, 3):
            self.assertEqual(status_word.word("yazili", "ok", "thinking", waiting=n), {"word": f"sırada ({n})", "tone": "busy"})
        for bad in (0, 4, -1, True, "2", 2.0):
            self.assertEqual(status_word.word("yazili", "ok", "thinking", waiting=bad), {"word": "Düşünüyor", "tone": "busy"})
        self.assertEqual(status_word.word("yazili", "ok", "idle", waiting=2), {"word": "Hazır", "tone": "ok"})
        self.assertEqual(status_word.word("yazili", "ok", "idle"), {"word": "Hazır", "tone": "ok"})
        self.assertEqual(len(status_word.WORDS), 12)


class SetupTests(Case):
    """CK13: the local window (port.LOCAL_DEVICE) and a remote device through net_server.handle_connection."""

    def test_local_device_overflow_is_busy(self):
        svc, inbox, _brain, _gate = self.service()
        got = [svc.send(text(f"l{i}"), device=port.LOCAL_DEVICE) for i in range(5)]
        self.assertEqual(got[4], Refusal("busy"))
        self.assertEqual(len(inbox.puts), 4)

    def test_remote_overflow_is_busy_on_the_wire(self):
        svc, inbox, _brain, _gate = self.service()
        h = Harness(self, service=svc, registry=devices.Registry)
        _device, key = h.pair()
        answers = []
        for i in range(5):
            status, body = h.ask(req("POST", "/command", cmd("send_text", text=f"r{i}"), key=key))
            answers.append((status, wire.decode_command_response(body, send_text=True)[0]))
        self.assertEqual([a[1] for a in answers], [None] * 4 + [Refusal("busy")])
        self.assertEqual(len(inbox.puts), 4)
        self.assertIsNotNone(net_server.LOOPBACK)


class GatedHostBrain(HostBrain):
    """The host's fake brain part, held on a gate so turns pile up behind the asked one."""

    def __init__(self, gate):
        self.gate, self.asked, self._lock = gate, [], threading.Lock()

    def ask(self, *a, **k):
        with self._lock:
            self.asked.append(repr((a, k)))
        self.gate.wait(30)
        return super().ask(*a, **k)


class HostSetupTests(unittest.TestCase):
    """CK13 / C12b: acceptance on the service service_host.build builds, remote through the net server's
    handle_connection and local through port.LOCAL_DEVICE; fakes only for store, listener, brain, dictation, tts."""

    def build(self):
        servers, ticks, gate = [], itertools.count(1000, 10), threading.Event()
        brain = GatedHostBrain(gate)

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")  # in-process: nothing binds

        store = NS(load=lambda *_a: Refusal("missing"), load_address=lambda *_a: Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": lambda: brain, "clock": lambda: float(next(ticks)),
                 "wall": lambda: NOW, "dictation": lambda _talk: Transcriber(), "tts": _speaking_tts, "serve": serve}
        host = service_host.build(make_root(self), service_config.ServiceConfig(port=47123), parts)
        self.assertIsNone(host.start(say=lambda _line: None))
        self.addCleanup(host.stop, 5.0)
        self.addCleanup(gate.set)  # runs before stop
        paired = host._registry.pair(host._registry.issue_code(NOW), "nitro", NOW)

        def ask(raw):
            conn = FakeConn(raw)
            servers[0].handle_connection(conn, TAIL)
            head, _, body = conn.sent.partition(b"\r\n\r\n")
            return int(head.split(b" ")[1]), body

        def remote(value):
            status, body = ask(req("POST", "/command", wire.encode_command(Command("send_text", text=value)),
                                   paired.key))
            return status, wire.decode_command_response(body, send_text=True)[0]

        def remote_waiting():
            status, body = ask(req("GET", "/view?since=0", key=paired.key))
            return wire.decode_view(body)[2].waiting if status == 200 else None

        return NS(host=host, brain=brain, gate=gate, remote=remote, remote_waiting=remote_waiting,
                  local=lambda value: host._service.send(text(value), device=port.LOCAL_DEVICE),
                  local_waiting=lambda: host._service.view(port.LOCAL_DEVICE).waiting)

    def test_ck13_local_window_overflow_is_busy_on_the_built_host(self):
        run = self.build()
        got = [run.local("l0")]
        self.assertTrue(until(lambda: len(run.brain.asked) == 1))  # worker held inside ask
        for i in range(1, 4):  # each queued send alone must publish waiting=i (redraw on send, no -1 slip)
            got.append(run.local(f"l{i}"))
            self.assertTrue(until(lambda: run.local_waiting() == i and run.remote_waiting() == i), i)
        got.append(run.local("l4"))
        self.assertEqual([type(g) for g in got], [Command] * 4 + [Refusal])
        self.assertEqual(got[4], Refusal("busy"))
        self.assertTrue(until(lambda: run.local_waiting() == 3 and run.remote_waiting() == 3))
        run.gate.set()
        self.assertTrue(until(lambda: len(run.brain.asked) == 4 and run.local_waiting() == 0))
        self.assertEqual(len(set(run.brain.asked)), 4)  # one ask per accepted input
        self.assertIs(type(run.local("l5")), Command)  # the queue drained: room again

    def test_ck13_remote_device_overflow_is_busy_on_the_wire_of_the_built_host(self):
        run = self.build()
        got = [run.remote(f"r{i}") for i in range(5)]
        self.assertEqual([g[1] for g in got], [None] * 4 + [Refusal("busy")])
        self.assertTrue(until(lambda: run.remote_waiting() == 3 and run.local_waiting() == 3))
        run.gate.set()
        self.assertTrue(until(lambda: len(run.brain.asked) == 4 and run.remote_waiting() == 0))
        self.assertEqual(len(set(run.brain.asked)), 4)

    def test_ck10_nitro_and_predator_send_at_the_same_moment(self):
        run = self.build()
        barrier, got, problems, lock = threading.Barrier(2), [], [], threading.Lock()

        def window(send, side):
            try:
                barrier.wait(10)
                for i in range(3):
                    out = send(f"{side}{i}")
                    with lock:
                        got.append(out)
            except Exception as exc:  # noqa: BLE001 - reported below, never swallowed
                problems.append(repr(exc))

        threads = [threading.Thread(target=window, args=(lambda v: run.local(v), "p")),
                   threading.Thread(target=window, args=(lambda v: run.remote(v)[1], "n"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual([], problems)
        busy = [g for g in got if g is not None and type(g) is Refusal]
        self.assertEqual((len(got), busy), (6, [Refusal("busy")] * 2))  # 1 asked + 3 waiting, the rest busy
        self.assertTrue(until(lambda: run.local_waiting() == 3))
        run.gate.set()
        self.assertTrue(until(lambda: len(run.brain.asked) == 4 and run.local_waiting() == 0))
        self.assertEqual(len(set(run.brain.asked)), 4)  # none lost, none asked twice


if __name__ == "__main__":
    unittest.main()
