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


def waits(raw):
    """TURNLANE1FIX F7: a request from a window that reads the waiting field."""
    return raw.replace(b"\r\n", b"\r\n" + wire.VIEW_WAITS_HEADER.encode() + b": 1\r\n", 1)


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


class Crash(BaseException):
    """A core death the boundary's `except Exception` does not catch."""


class Dying(Brain):
    """Asks are held on the gate; the first one dies once released, the others answer."""

    def __init__(self, gate):
        super().__init__(gate)
        self.next = threading.Event()  # holds the asks after the first one in flight

    def ask(self, question, entry=""):
        self.entries.append(entry)
        if len(self.entries) == 1:
            self.gate.wait(30)
            raise Crash("core died mid-turn")
        self.next.wait(30)
        return "ok:" + question


class CrashTests(Case):
    """TURNQUEUE2: a turn whose core died frees its queue place once; a slow turn keeps it."""

    def dying(self):
        svc, inbox, _brain, gate = self.service()
        brain = Dying(gate)
        svc._brain = brain
        self.addCleanup(brain.next.set)
        return svc, inbox, brain, gate

    def test_a_core_dying_mid_turn_frees_the_place_and_the_next_turn_runs(self):
        svc, inbox, brain, gate = self.dying()
        self.assertEqual([type(svc.send(text(f"t{i}"))) for i in range(4)], [Command] * 4)
        self.assertTrue(until(lambda: len(brain.entries) == 1 and svc.view().waiting == 3))
        self.assertEqual(svc.send(text("t4")), Refusal("busy"))
        first = self.ids(inbox)[0]
        gate.set()  # the asked turn dies
        self.assertTrue(until(lambda: len(brain.entries) == 2 and svc.view().waiting == 2))  # next turn runs
        self.assertNotIn(first, svc._queued)
        self.assertEqual(len(svc._queued), 3)
        self.assertTrue(svc._lane.is_alive())
        self.assertIs(type(svc.send(text("t4"))), Command)  # the freed place takes a new send
        brain.next.set()
        self.assertTrue(until(lambda: len(brain.entries) == 5 and svc.view().waiting == 0 and not svc._queued))
        self.assertEqual(len(set(brain.entries)), 5)  # no turn ran twice, the dead one included

    def test_a_late_ack_after_the_release_neither_releases_again_nor_reruns(self):
        svc, inbox, brain, gate = self.dying()
        for i in range(4):
            svc.send(text(f"t{i}"))
        self.assertTrue(until(lambda: len(brain.entries) == 1 and svc.view().waiting == 3))
        first = self.ids(inbox)[0]
        gate.set()
        self.assertTrue(until(lambda: len(brain.entries) == 2 and first not in svc._queued))
        self.assertTrue(until(lambda: svc.view().waiting == 2))
        before = set(svc._queued)
        ls._Taking(svc).ack(first)  # the core's ack arrives after the release
        ls._Taking(svc).ack(first)
        self.assertEqual((set(svc._queued), svc.view().waiting), (before, 2))  # no other place was freed
        self.assertEqual(len(brain.entries), 2)  # and the turn was not asked again
        brain.next.set()
        self.assertTrue(until(lambda: len(brain.entries) == 4 and not svc._queued))
        self.assertEqual(len(set(brain.entries)), 4)

    def test_a_slow_but_alive_turn_keeps_its_place(self):
        svc, _inbox, brain, gate = self.service()
        for i in range(4):
            svc.send(text(f"s{i}"))
        self.assertTrue(until(lambda: len(brain.entries) == 1 and svc.view().waiting == 3))
        for _ in range(50):  # no clock: many scheduler turns while the ask stays open
            threading.Event().wait(0.001)
        self.assertEqual((len(svc._queued), len(brain.entries), svc.send(text("s4"))), (4, 1, Refusal("busy")))
        gate.set()
        self.assertTrue(until(lambda: len(brain.entries) == 4 and not svc._queued))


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
        self.crash = 0  # TURNQUEUE2: asks (counted from the next one) that die with a non-Exception once released

    def ask(self, *a, **k):
        with self._lock:
            self.asked.append(repr((a, k)))
        self.gate.wait(30)
        with self._lock:
            dies, self.crash = self.crash > 0, max(0, self.crash - 1)
        if dies:
            raise Crash("core died mid-turn")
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
            status, body = ask(waits(req("GET", "/view?since=0", key=paired.key)))
            return wire.decode_view(body)[2].waiting if status == 200 else None

        def remote_data(header):
            raw = req("GET", "/view?since=0", key=paired.key)
            status, body = ask(waits(raw) if header else raw)
            return json.loads(body)["view"] if status == 200 else None

        def remote_version():
            status, body = ask(req("GET", "/view?since=0", key=paired.key))
            return wire.decode_view(body)[1] if status == 200 else None

        return NS(host=host, brain=brain, gate=gate, remote=remote, remote_waiting=remote_waiting,
                  remote_version=remote_version, remote_data=remote_data,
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


class Threaded(Brain):
    """Brain that also records the thread each ask runs on."""

    def __init__(self, gate):
        super().__init__(gate)
        self.threads = []

    def ask(self, question, entry=""):
        self.threads.append(threading.current_thread().name)
        return super().ask(question, entry)


class Overlap(KeyedFile):
    """KeyedFile that counts appends running at the same moment (K33: one writer)."""

    def __init__(self, path):
        super().__init__(path)
        self.inflight, self.most, self._count = 0, 0, threading.Lock()

    def append(self, *a, **k):
        with self._count:
            self.inflight += 1
            self.most = max(self.most, self.inflight)
        threading.Event().wait(0.005)  # widen the window a second writer would hit
        try:
            return super().append(*a, **k)
        finally:
            with self._count:
                self.inflight -= 1


class TurnLaneTests(Case):
    """TURNLANE1: the brain ask runs on one lane thread; the worker keeps taking and logging meanwhile."""

    def lane_service(self, inbox=None, log=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        gate = threading.Event()
        brain, inbox = Threaded(gate), inbox if inbox is not None else Recorded()
        path = Path(tmp.name) / "log.jsonl"
        log = (log or KeyedFile)(path)
        svc = LocalService(inbox, log, brain, Tick())
        self.addCleanup(svc.stop)
        self.addCleanup(gate.set)  # runs before stop
        return svc, inbox, brain, gate, log, path

    def test_lane_switch_is_on_and_the_ask_runs_on_the_lane(self):
        self.assertIs(ls.TURN_LANE, True)
        svc, _inbox, brain, gate, _log, _path = self.lane_service()
        self.assertTrue(svc._lane.is_alive())
        svc.send(text("a"))
        gate.set()
        self.assertTrue(until(lambda: brain.threads == ["face-turn-lane"]))

    def test_rollback_false_is_the_single_worker_path(self):
        with mock.patch.object(ls, "TURN_LANE", False):
            svc, _inbox, brain, gate, _log, path = self.lane_service()
        self.assertIsNone(svc._lane)
        self.assertIsNone(svc._writer.lane)
        svc.send(text("a"))
        svc.send(text("b"))
        gate.set()
        self.assertTrue(until(lambda: len(brain.entries) == 2 and "ok:b" in path.read_text("utf-8")))
        self.assertNotIn("face-turn-lane", brain.threads)
        self.assertEqual(len(set(brain.entries)), 2)

    def test_worker_logs_a_new_turn_while_the_brain_blocks(self):
        svc, inbox, brain, gate, _log, _path = self.lane_service()
        svc.send(text("first"))
        self.assertTrue(until(lambda: len(brain.entries) == 1))
        self.assertIs(type(svc.send(text("second"))), Command)
        second = "in:pc:" + inbox.puts[-1]["id"]
        self.assertTrue(until(lambda: second in svc._writer.lines))  # logged while the first is still asked
        self.assertEqual(len(brain.entries), 1)
        gate.set()
        self.assertTrue(until(lambda: len(brain.entries) == 2 and "reply:" + second[6:] in svc._writer.lines))
        self.assertEqual(brain.entries, ["in:pc:" + p["id"] for p in inbox.puts])  # one ask per input, in order

    def test_phone_or_recovered_turn_in_ask_leaves_three_typed_places(self):
        for ident in ("tg.7", "0a1b-7"):
            with self.subTest(ident):
                svc, inbox, brain, _gate, _log, _path = self.lane_service()
                inbox.put({"id": ident, "kind": "text", "text": "not typed"})
                self.assertTrue(until(lambda: brain.entries == ["in:pc:" + ident]))
                self.assertEqual(svc._running, ("in:pc:" + ident, "phone" if ident.startswith("tg.") else "recovered"))
                for n in (1, 2, 3):
                    self.assertIs(type(svc.send(text(f"w{n}"))), Command)
                    self.assertTrue(until(lambda n=n: svc.view().waiting == n), n)
                self.assertEqual(svc.send(text("w4")), Refusal("busy"))
                self.assertEqual(len(svc._queued), 3)

    def test_an_ack_racing_the_put_frees_the_queue_place(self):
        class Racing(Inbox):
            def put(self, item):
                got = super().put(item)
                self.svc._queued.discard(item["id"])  # what _Taking.ack does when the turn is done at once
                return got

        inbox = Racing()
        svc, *_ = self.lane_service(inbox=inbox)
        inbox.svc = svc
        self.assertIs(type(svc.send(text("a"))), Command)
        self.assertEqual(svc._queued, set())

    def test_a_failed_put_takes_no_queue_place(self):
        class Broken(Inbox):
            def put(self, item):
                raise OSError("disk")

        svc, *_ = self.lane_service(inbox=Broken())
        svc.send(text("a"))
        self.assertEqual(svc._queued, set())

    def test_worker_and_lane_finishing_together_never_write_at_once(self):
        svc, _inbox, brain, gate, log, path = self.lane_service(log=Overlap)
        svc.send(text("t0"))
        self.assertTrue(until(lambda: len(brain.entries) == 1))
        svc.send(text("t1"))
        late = threading.Thread(target=lambda: [svc.send(text(f"t{i}")) for i in (2, 3)])
        late.start()
        gate.set()  # the lane writes reply t0 while the worker logs t2 / t3
        late.join(10)
        self.assertTrue(until(lambda: all(f"ok:t{i}" in path.read_text("utf-8") for i in range(4))))
        self.assertEqual(log.most, 1)
        body = path.read_text("utf-8")
        self.assertEqual([body.count(f"ok:t{i}") for i in range(4)], [1] * 4)  # no reply lost or doubled
        self.assertEqual(len(brain.entries), 4)
        self.assertEqual(len(set(brain.entries)), 4)

    def test_a_lane_needs_its_lock(self):
        from jarvis import talk_core
        with self.assertRaises(ValueError):
            talk_core.Core(None, NS(budget=1), lane=lambda _k: None)


class HostLaneTests(unittest.TestCase):
    """TURNLANE1 F1 / K69 on service_host.build: a phone turn in ask; typed sends and the feed keep moving."""

    build = HostSetupTests.build

    def phone(self, run, ident):
        run.host._service._inner._inbox.put({"id": ident, "kind": "text", "text": "telefon"})

    def test_phone_turn_in_ask_fourth_typed_is_busy(self):
        run = self.build()
        self.phone(run, "tg.9")
        self.assertTrue(until(lambda: len(run.brain.asked) == 1))
        for i in (1, 2, 3):
            self.assertIs(type(run.local(f"p{i}")), Command)
            self.assertTrue(until(lambda i=i: run.local_waiting() == i and run.remote_waiting() == i), i)
        self.assertEqual(run.local("p4"), Refusal("busy"))
        self.assertEqual(run.local_waiting(), 3)
        run.gate.set()
        self.assertTrue(until(lambda: len(run.brain.asked) == 4 and run.local_waiting() == 0))

    def test_k69_worker_stays_live_while_the_brain_blocks(self):
        run = self.build()
        core = run.host._service._inner._writer
        self.phone(run, "tg.9")
        self.assertTrue(until(lambda: len(run.brain.asked) == 1))
        before, rows = run.remote_version(), len(run.remote_data(True)["rows"])
        self.assertIs(type(run.local("k1")), Command)
        self.assertFalse(run.gate.is_set())  # POLISHB-TURNLANE1RB2 F5: the send returned with the ask
        self.assertIn("in:pc:tg.9", core.handed)  # still in flight, no wall-clock bound
        self.phone(run, "tg.10")

        def typed():
            return [k for k in core.lines if k.startswith("in:pc:") and not k.startswith("in:pc:tg.")]

        self.assertTrue(until(lambda: len(typed()) == 1 and "in:pc:tg.10" in core.lines))  # taken and logged
        self.assertTrue(until(lambda: run.remote_version() > before and run.remote_waiting() == 1))  # feed moves
        self.assertGreater(len(run.remote_data(True)["rows"]), rows)  # TURNLANE1FIX F6: a board field, gate closed
        self.assertEqual(len(run.brain.asked), 1)
        run.gate.set()
        ids = ["tg.9", typed()[0][6:], "tg.10"]
        self.assertTrue(until(lambda: all("reply:" + i in core.lines for i in ids)))
        self.assertEqual(len(run.brain.asked), 3)  # exactly one ask per turn
        self.assertEqual([next(n for n, a in enumerate(run.brain.asked) if i in a) for i in ids], [0, 1, 2])


    def test_f7_waiting_reaches_only_a_window_that_asks_for_it(self):
        run = self.build()
        self.phone(run, "tg.9")
        self.assertTrue(until(lambda: len(run.brain.asked) == 1))
        self.assertIs(type(run.local("w1")), Command)
        self.assertTrue(until(lambda: run.remote_waiting() == 1))
        data = run.remote_data(False)
        self.assertNotIn("waiting", data)
        self.assertLessEqual(set(data), set(port.ViewModel.__slots__) - {"waiting"})  # the pre-update strict check
        self.assertEqual(run.remote_data(True)["waiting"], 1)


class HostCrashTests(unittest.TestCase):
    """CK13: the same on the service service_host.build builds; local window and remote device alike."""

    build = HostSetupTests.build

    def test_a_dying_core_frees_the_place_for_the_local_window_and_the_remote_device(self):
        run = self.build()
        run.brain.crash = 1
        self.assertIs(type(run.local("h0")), Command)
        self.assertTrue(until(lambda: len(run.brain.asked) == 1))
        for i in (1, 2, 3):
            self.assertIs(type(run.local(f"h{i}")), Command)
        self.assertTrue(until(lambda: run.local_waiting() == 3 and run.remote_waiting() == 3))
        self.assertEqual(run.remote("h4")[1], Refusal("busy"))
        run.gate.set()
        self.assertTrue(until(lambda: len(run.brain.asked) == 4 and run.local_waiting() == 0
                              and run.remote_waiting() == 0))
        self.assertEqual(run.remote("h5")[1], None)  # a remote send is accepted again
        self.assertTrue(until(lambda: len(run.brain.asked) == 5))
        self.assertEqual(len(set(run.brain.asked)), 5)  # one ask per turn, the dead one not repeated


class Rec(threading.Event):
    """Records the worker's wait timeouts and the threads that set the wake."""

    def __init__(self):
        super().__init__()
        self.waits, self.setters = [], []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return super().wait(timeout)

    def set(self):
        self.setters.append(threading.current_thread().name)
        super().set()


class TurnLaneFixTests(Case):
    """TURNLANE1FIX: lane wake, paced polling, intake past handed items, lane-head count, one stop deadline."""

    def test_f1_unanswered_turn_does_not_wake_the_worker(self):
        svc, _inbox, _brain, _gate = self.service()
        calls = []
        svc._writer._answer = lambda *a: calls.append(a)  # the turn ends without its reply line
        wake = svc._wake = Rec()
        svc.send(text("a"))
        self.assertTrue(until(lambda: len(calls) >= 2))
        self.assertNotIn("face-turn-lane", wake.setters)

    def test_f2_only_handed_items_keep_the_idle_pace(self):
        svc, _inbox, brain, _gate = self.service()
        wake = svc._wake = Rec()
        svc.send(text("a"))
        self.assertTrue(until(lambda: len(brain.entries) == 1))
        start = len(wake.waits)
        self.assertTrue(until(lambda: len(wake.waits) >= start + 3, rounds=600))
        self.assertEqual(wake.waits[start + 1:start + 3], [ls.IDLE_SECONDS] * 2)

    def test_f3_a_later_item_is_logged_past_the_handed_share(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        gate, inbox = threading.Event(), Recorded()
        brain = Brain(gate)
        svc = LocalService(inbox, KeyedFile(Path(tmp.name) / "log.jsonl"), brain, Tick(), max_pc=1)
        self.addCleanup(svc.stop)
        self.addCleanup(gate.set)
        svc.send(text("a"))
        self.assertTrue(until(lambda: len(brain.entries) == 1))
        svc.send(text("b"))
        later = "in:pc:" + inbox.puts[-1]["id"]
        self.assertTrue(until(lambda: later in svc._writer.lines, rounds=300))
        self.assertEqual(len(brain.entries), 1)

    def test_f4_lane_held_phone_turn_counts_every_typed_send(self):
        svc, inbox, _brain, _gate = self.service()
        held, release, real = threading.Event(), threading.Event(), svc._writer.turn

        def turn(key):
            held.set()
            release.wait(30)
            return real(key)

        svc._writer.turn = turn
        self.addCleanup(release.set)  # runs first
        inbox.put({"id": "tg.1", "kind": "text", "text": "telefon"})
        self.assertTrue(held.wait(30))
        got = [svc.send(text(f"t{i}")) for i in range(4)]
        self.assertEqual([type(g) for g in got[:3]], [Command] * 3)
        self.assertEqual(got[3], Refusal("busy"))

    def test_f5_stop_spends_one_deadline(self):
        svc, _inbox, _brain, gate = self.service()
        gate.set()
        ticks, got, lane = [10.0, 11.5], [], svc._lane
        svc._monotonic = lambda: ticks.pop(0) if len(ticks) > 1 else ticks[0]
        svc._lane = NS(join=lambda t=None: got.append(t) or lane.join(5), is_alive=lane.is_alive)
        self.assertEqual(svc.stop(2.0), "stopped")
        self.assertIn(0.5, got)
        self.assertNotIn(2.0, got)


class LaneLock:
    """The writer lock with its owner recorded; armed, the lane's next acquire waits on go first."""

    def __init__(self, real):
        self.real, self.owner, self.armed = real, None, False
        self.at, self.go = threading.Event(), threading.Event()

    def acquire(self, *a, **k):
        if self.armed and threading.current_thread().name == "face-turn-lane":
            self.armed = False
            self.at.set()
            self.go.wait(30)
        got = self.real.acquire(*a, **k)
        if got:
            self.owner = threading.get_ident()
        return got

    def release(self):
        self.owner = None
        self.real.release()

    def locked(self):
        return self.real.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


class LaneBoundTests(Case):
    """POLISHB-TURNLANE1RB2: lane races and bounds (CDX-TURNLANE1RB2 F1-F4); events only, no sleeps."""

    lane_service = TurnLaneTests.lane_service

    def test_f1_phone_head_taken_not_handed_makes_fourth_typed_busy(self):
        at, go = threading.Event(), threading.Event()

        class Slow(KeyedFile):
            def append(self, key, line):
                if key == "in:pc:tg.9":  # the phone head is taken; its in line is not written yet
                    at.set()
                    go.wait(30)
                return super().append(key, line)

        svc, inbox, brain, gate, _log, _path = self.lane_service(log=Slow)
        self.addCleanup(go.set)  # runs first
        inbox.put({"id": "tg.9", "kind": "text", "text": "telefon"})
        svc._wake.set()
        self.assertTrue(at.wait(30))
        self.assertEqual((svc._running, dict(svc._writer.handed)), (None, {}))
        got = [svc.send(text(f"t{i}")) for i in range(4)]
        self.assertEqual([type(g) for g in got[:3]], [Command] * 3)
        self.assertEqual(got[3], Refusal("busy"))
        go.set()
        gate.set()
        self.assertTrue(until(lambda: len(brain.entries) == 4))
        self.assertEqual(brain.entries[0], "in:pc:tg.9")

    def test_f2_stop_after_lock_starts_no_ask(self):
        svc, _inbox, brain, _gate, _log, _path = self.lane_service()
        lock = svc._writer.lock = LaneLock(svc._writer.lock)
        self.addCleanup(lock.go.set)
        lock.armed = True
        svc.send(text("a"))
        self.assertTrue(lock.at.wait(30))  # the lane holds the key and waits for the writer lock
        svc._stop.set()
        lock.go.set()
        self.assertTrue(until(lambda: not svc._lane.is_alive() or brain.entries))
        self.assertEqual(brain.entries, [])
        self.assertFalse(svc._lane.is_alive())

    def test_f3_handed_is_capped_while_ask_blocks(self):
        svc, inbox, brain, gate, _log, _path = self.lane_service()
        for n in range(1, 26):  # more than cap + two takes of max_pc
            inbox.put({"id": f"tg.{n}", "kind": "text", "text": "telefon"})
        svc._wake.set()
        self.assertTrue(until(lambda: len(brain.entries) == 1))
        for _ in range(3):
            svc._writer.step()
        self.assertLessEqual(len(svc._writer.handed), ls.QUEUE_DEPTH + 1)
        self.assertLessEqual(svc._turns.qsize(), ls.QUEUE_DEPTH + 1)
        self.assertEqual(len(brain.entries), 1)
        gate.set()
        self.assertTrue(until(lambda: len(brain.entries) == 25))
        self.assertEqual(sorted(brain.entries), sorted(f"in:pc:tg.{n}" for n in range(1, 26)))  # each once

    def test_f4_ask_publishes_under_the_writer_lock(self):
        svc, _inbox, brain, gate, _log, _path = self.lane_service()
        lock = svc._writer.lock = LaneLock(svc._writer.lock)
        held, real = [], svc._publish

        def publish(model):
            if threading.current_thread().name == "face-turn-lane":
                held.append(lock.owner == threading.get_ident())
            return real(model)

        svc._publish = publish
        gate.set()
        svc.send(text("a"))
        self.assertTrue(until(lambda: len(brain.entries) == 1 and held))
        self.assertTrue(all(held), held)


class OldDecoderTests(unittest.TestCase):
    """TURNLANE1 F3: waiting is omitted at 0, so an old strict decoder keeps reading an idle new host."""

    def test_old_strict_decoder_reads_an_idle_new_host(self):
        old = set(port.ViewModel.__slots__) - {"waiting"}
        data = json.loads(wire.encode_view("b1", 1, BASE))["view"]
        self.assertLessEqual(set(data), old)  # the old check: slots - optional <= data <= slots

    def test_new_decoder_reads_an_old_host(self):
        data = json.loads(wire.encode_view("b1", 1, BASE))
        data["view"].pop("waiting", None)
        self.assertEqual(wire.decode_view(json.dumps(data).encode())[2].waiting, 0)


if __name__ == "__main__":
    unittest.main()
