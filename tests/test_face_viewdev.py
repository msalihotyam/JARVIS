"""VIEWDEV1: the per-device view at the gate. Temp dirs and fakes only; no network, no live DB."""
import ast
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from jarvis.face import devices, dictation, local_pair, net_server, port, wire
from jarvis.face.local_service import Inbox, KeyedFile, LocalService
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each
from tests.test_face_local_service import Brain, Tick
from tests.test_face_net_server import NOW, TAIL, FakeConn, Harness, req

ATT = "att_" + "1" * 16
CHIP = port.Chip("a.txt", 10, "file", attachment_id=ATT)
DETACH = wire.encode_command(port.Command("detach", attachment_id=ATT))
# encode_view of two default views at 308135b, before VIEWDEV1 (wire unchanged, K59 wire.contract)
WIRE_308135B = (
    (port.present([], {"ring": "idle"}, None, "yazili", "small", "ok"),
     b'{"boot":"b1","version":7,"view":{"focus_label":"","link":"ok","mode":"yazili","open_cards":[],'
     b'"ring":"idle","rows":[],"window":"small"},"wire":1}'),
    (port.present([], {"ring": "idle"}, None, "sesli", "small", "ok", topic_switch=True),
     b'{"boot":"b1","version":7,"view":{"focus_label":"","link":"ok","mode":"sesli","open_cards":[],'
     b'"ring":"idle","rows":[],"topic_switch":true,"window":"small"},"wire":1}'),
)


class Raising:
    def __eq__(self, _other):
        raise RuntimeError("eq")

    def __hash__(self):
        raise RuntimeError("hash")


class LocalStr(str):
    pass


def bad_devices():
    texts = [t for t in HOSTILE_TEXT if type(t) is not str or not re.fullmatch(r"local|[0-9a-f]{16}", t)]
    values = [*texts, *HOSTILE_NUMBERS, *HOSTILE_JSON, Raising(), LocalStr("local"), b"local", ["local"],
              "x" * 1_000_000, "A" * 16, "0" * 15, "0" * 17, ""]
    return [v for v in values if v is not None]  # None is the contract's common-only call


def service(case):
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    svc = LocalService(Inbox(), KeyedFile(Path(tmp.name) / "log.jsonl"), Brain(), Tick())
    case.addCleanup(svc.stop)
    return svc


def private_empty(view):
    return all(getattr(view, f) == port.ViewModel._defaults[f] for f in port.PRIVATE_FIELDS)


REVOKED, BUSY = devices.Refusal("revoked"), devices.Refusal("registry_busy")
UNREADABLE, NOT_WRITTEN = devices.Refusal("registry_unreadable"), devices.Refusal("write_failed")
DUE = NOW + devices.SEEN_EVERY  # a phone paired at NOW: from here a check writes last_seen
REPO = Path(devices.__file__).resolve().parents[2]


def elsewhere(root):
    """The registry as another process has it: the same file, its own memory."""
    registry = devices.Registry(root)
    registry._denied = set()
    return registry


class Clock:
    """devices.time without waiting: sleep() moves the clock on, then runs hook. A wait without an end fails."""

    def __init__(self, hook=lambda: None):
        self.now, self.slept, self.hook = 1_000.0, 0.0, hook

    def monotonic(self):
        return self.now

    time = monotonic

    def sleep(self, seconds):
        self.now += seconds
        self.slept += seconds
        if self.slept > 20:  # not an OSError: devices.py catches those
            raise AssertionError("a bounded wait did not end")
        self.hook()


def clocked(hook=lambda: None):
    return mock.patch.object(devices, "time", Clock(hook))


@contextlib.contextmanager
def refuse_replace(times=None, error=None, lands=False):
    """os.replace of devices.json answers as Windows does while another process has it open: refused `times` times,
    None = always. lands: the file is replaced and the call raises all the same. Yields _FILE.locked() per call."""
    real, calls = os.replace, []

    def replace(src, dst):
        if Path(dst).name != "devices.json":
            return real(src, dst)
        calls.append(devices._FILE.locked())
        if times is not None and len(calls) > times:
            return real(src, dst)
        if lands:
            real(src, dst)
        raise error or PermissionError(13, "in use")
    with mock.patch.object(devices.os, "replace", replace):
        yield calls


@contextlib.contextmanager
def readers(check, keys):
    """One thread per key calls check(key, NOW) until the block ends. Yields every answer; a thread's error is raised."""
    seen, stop, ready = set(), threading.Event(), threading.Barrier(len(keys) + 1, timeout=30)

    def loop(key):
        seen.add(check(key, NOW))
        ready.wait()
        while not stop.is_set():
            seen.add(check(key, NOW))
    with ThreadPoolExecutor(len(keys)) as pool:
        threads = [pool.submit(loop, key) for key in keys]
        try:
            ready.wait()
            yield seen
        finally:
            stop.set()
    for thread in threads:
        thread.result()


class LayerTests(unittest.TestCase):
    def test_none_is_common_and_a_device_adds_only_its_own_layer(self):  # acceptance 1, 2; negative 5
        svc, a, b = service(self), "a" * 16, "b" * 16
        svc._private[a] = {"draft_chips": (CHIP,)}
        self.assertEqual(port.PRIVATE_FIELDS, ("draft_chips", "speech", "conveyor_requests", "holo"))
        self.assertTrue(private_empty(svc.view()) and private_empty(svc.view(None)))
        self.assertEqual(svc.view(a).draft_chips, (CHIP,))
        self.assertTrue(private_empty(svc.view(b)) and private_empty(svc.view(port.LOCAL_DEVICE)))
        self.assertTrue(svc.forget(a))
        self.assertTrue(private_empty(svc.view(a)))

    def test_common_view_of_a_view_without_private_fields_is_the_same_object(self):
        view = WIRE_308135B[0][0]
        self.assertIs(port.common_view(view), view)

    def test_validate_refuses_a_chip_of_another_device(self):  # acceptance 5
        a, b = "a" * 16, "b" * 16
        view_a = port.device_view(WIRE_308135B[0][0], {"draft_chips": (CHIP,)})
        mapping = {"name": "detach", "attachment_id": ATT}
        self.assertIs(type(port.validate(mapping, view_a, device=a)), port.Command)
        refused = port.validate(mapping, port.common_view(view_a), device=b)
        self.assertEqual(refused, port.Refusal("chip is not in this device's view"))

    def test_dictation_passes_the_device_through(self):  # acceptance 7
        calls = []

        class Inner:
            def view(self, *args):
                calls.append(args)
                return WIRE_308135B[0][0]

        svc = dictation.DictationService(Inner(), None)
        svc.view("c" * 16)
        svc.view()
        self.assertEqual(calls, [("c" * 16,), ()])

    def test_hostile_device_arguments_are_refused_never_raised(self):  # input contract
        svc = service(self)
        dict_svc = dictation.DictationService(svc, None)
        mapping = {"name": "detach", "attachment_id": ATT}

        def check(value):
            self.assertEqual(svc.view(value), port.Refusal("bad_device"))
            self.assertIs(svc.forget(value), False)
            self.assertEqual(dict_svc.view(value), port.Refusal("bad_device"))
            self.assertIs(dict_svc.forget(value), False)
            self.assertEqual(port.validate(mapping, WIRE_308135B[0][0], device=value), port.Refusal("bad_device"))
        each(self, bad_devices(), check)


class GateTests(unittest.TestCase):
    def setUp(self):
        self.svc = service(self)
        self.h = Harness(self, local=True, service=self.svc)
        self.a, self.b = self.h.pair("a"), self.h.pair("b")
        self.svc._private[self.a[0]] = {"draft_chips": (CHIP,)}

    def get(self, who, since=0, peer=TAIL, extra=""):
        return self.h.ask(req("GET", f"/view?since={since}{extra}", key=who[1]), peer)

    def test_b_version_is_stable_across_a_private_change(self):  # acceptance 3; negative 2
        status, body = self.get(self.b)
        version = json.loads(body)["version"]
        self.assertEqual(self.get(self.a)[0], 200)
        self.svc._private[self.a[0]] = {"draft_chips": ()}
        self.assertEqual(self.get(self.a)[0], 200)
        self.assertEqual(self.get(self.b, since=version), (204, b""))
        self.assertEqual(json.loads(self.get(self.b)[1])["version"], version)

    def test_a_device_named_in_query_or_body_is_ignored(self):  # acceptance 6; negative 3
        status, body = self.get(self.b, extra=f"&device={self.a[0]}")
        self.assertEqual(status, 400)
        self.assertNotIn(ATT.encode(), self.get(self.b)[1])
        smuggled = json.dumps({**json.loads(DETACH), "device": self.a[0]}).encode()
        local, peer = self.h.local, net_server.LOOPBACK
        self.assertEqual(self.h.ask(req("POST", "/command", smuggled, key=local[1]), peer)[0], 400)
        status, body = self.h.ask(req("POST", "/command", DETACH, key=local[1]), peer)
        self.assertEqual((status, wire.decode_command_response(body)[0]),
                         (200, port.Refusal("chip is not in this device's view")))

    def test_unpaired_device_is_evicted_and_then_refused(self):  # acceptance 4; negative 4
        self.assertEqual(self.get(self.a)[0], 200)
        self.assertEqual(self.get(self.b)[0], 200)
        self.assertIn(self.a[0], self.h.server._views)
        self.h.registry.revoke(self.a[0])
        self.assertEqual(self.get(self.b)[0], 200)
        self.assertNotIn(self.a[0], self.h.server._views)
        self.assertNotIn(self.a[0], self.svc._private)
        self.assertEqual(self.get(self.a)[0], 401)
        self.assertLessEqual(len(self.h.server._views), 2 + 1)  # paired b + local window

    def test_a_command_also_evicts_an_unpaired_device(self):
        self.assertEqual(self.get(self.a)[0], 200)
        self.h.registry.revoke(self.a[0])
        self.h.ask(req("POST", "/command", DETACH, key=self.h.local[1]), net_server.LOOPBACK)
        self.assertNotIn(self.a[0], self.h.server._views)
        self.assertNotIn(self.a[0], self.svc._private)

    def test_the_local_constant_entry_survives_a_prune(self):
        self.h.server._local = port.LOCAL_DEVICE
        self.h.server._views[port.LOCAL_DEVICE] = (1, WIRE_308135B[0][0])
        self.assertEqual(self.get(self.b)[0], 200)
        self.assertIn(port.LOCAL_DEVICE, self.h.server._views)

    def test_an_unreadable_registry_keeps_the_cache_and_answers(self):
        self.assertEqual(self.get(self.a)[0], 200)

        def broken():
            raise OSError("registry")
        self.h.registry.list = broken
        self.assertEqual(self.get(self.b)[0], 200)
        self.assertIn(self.a[0], self.h.server._views)

    def test_a_chip_never_reaches_another_window_under_threads(self):  # negative 1: 200x local + remote race
        seen = {"a": [], "b": [], "local": []}

        def ask(name, who, peer):
            seen[name].append(self.get(who, peer=peer))
        for _ in range(200):
            threads = [threading.Thread(target=ask, args=args) for args in
                       (("a", self.a, TAIL), ("b", self.b, TAIL), ("local", self.h.local, net_server.LOOPBACK))]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertTrue(all(s == 200 and ATT.encode() in body for s, body in seen["a"]))
        for name in ("b", "local"):
            self.assertEqual(len(seen[name]), 200)
            self.assertTrue(all(s == 200 and ATT.encode() not in body for s, body in seen[name]), name)

    # VIEWDEV1C: a revoke through a second Registry on the same root stands in for the CLI process,
    # so the in-process revoke hook cannot hide the other paths.
    def revoke_elsewhere(self, device_id):
        self.assertTrue(elsewhere(self.h.registry.path.parents[2]).revoke(device_id).revoked)

    def test_a_command_only_device_layer_is_forgotten_on_prune(self):  # V1: never in _views
        self.assertEqual(self.h.ask(req("POST", "/command", DETACH, key=self.a[1]))[0], 200)
        self.assertNotIn(self.a[0], self.h.server._views)
        self.revoke_elsewhere(self.a[0])
        self.assertEqual(self.get(self.b)[0], 200)
        self.assertNotIn(self.a[0], self.svc._private)

    def test_an_in_process_revoke_forgets_at_once(self):  # V2: no request needed
        self.assertEqual(self.get(self.a)[0], 200)
        self.assertIsNotNone(self.h.registry.revoke(self.a[0]))
        self.assertNotIn(self.a[0], self.h.server._views)
        self.assertNotIn(self.a[0], self.svc._private)

    def test_a_prune_on_one_server_forgets_a_layer_only_the_other_server_saw(self):  # V3
        remote = net_server.Server(self.svc, self.h.registry, net_server.LOOPBACK, 0, (), self.h.sink, None,
                                   view_wait=0, poll=0, clock=lambda: NOW, monotonic=lambda: 0.0,
                                   sleep=lambda _s: None, log=lambda _l: None)
        conn = FakeConn(req("GET", "/view?since=0", key=self.a[1]))
        remote.handle_connection(conn, TAIL)
        self.assertTrue(conn.sent.startswith(b"HTTP/1.1 200 "))
        self.assertIn(self.a[0], remote._views)
        self.assertNotIn(self.a[0], self.h.server._views)
        self.revoke_elsewhere(self.a[0])
        self.assertEqual(self.get(self.b)[0], 200)  # the loopback server prunes
        self.assertNotIn(self.a[0], self.svc._private)
        self.assertNotIn(self.a[0], remote._views)

    def test_a_revoked_device_own_request_forgets_its_layer(self):  # V4: 401 comes before any prune
        self.assertEqual(self.get(self.a)[0], 200)
        self.revoke_elsewhere(self.a[0])
        self.assertEqual(self.get(self.a)[0], 401)
        self.assertNotIn(self.a[0], self.h.server._views)
        self.assertNotIn(self.a[0], self.svc._private)

    def test_a_long_poll_in_flight_ends_401_and_never_re_adds(self):  # V5
        h = Harness(self, service=self.svc, view_wait=60, poll=0.01)
        self.addCleanup(h.server._stop.set)
        device, key = h.pair("c")
        self.svc._private[device] = {"draft_chips": (CHIP,)}
        status, body = h.ask(req("GET", "/view?since=0", key=key))
        version = json.loads(body)["version"]
        polling, got = threading.Event(), []
        view = self.svc.view

        def watched(*args):
            polling.set()
            return view(*args)
        self.svc.view = watched
        thread = threading.Thread(target=lambda: got.append(h.ask(req("GET", f"/view?since={version}", key=key))))
        thread.start()
        self.assertTrue(polling.wait(5))
        elsewhere(h.registry.path.parents[2]).revoke(device)
        thread.join(5)
        h.server._stop.set()
        thread.join(5)
        self.assertEqual(got, [(401, b"")])
        self.assertNotIn(device, h.server._views)
        self.assertNotIn(device, self.svc._private)

    def test_hostile_service_keys_never_raise_or_forget_a_live_device(self):  # V6
        forgotten = []
        self.svc.forget = forgotten.append
        self.svc.devices = lambda: [*bad_devices(), self.b[0], self.h.local[0], port.LOCAL_DEVICE, self.a[0]]
        self.assertEqual(self.get(self.b)[0], 200)
        self.assertEqual(forgotten, [])

        def broken():
            raise RuntimeError("devices")
        self.svc.devices = broken
        self.assertEqual(self.get(self.b)[0], 200)
        self.revoke_elsewhere(self.a[0])
        self.svc.devices = lambda: [self.a[0]]
        self.h.registry.list = lambda: devices.Refusal("registry_unreadable")
        self.assertEqual(self.get(self.b)[0], 200)
        self.assertEqual(forgotten, [])  # an unreadable registry forgets nothing

    def test_a_raising_revoke_callback_does_not_break_revoke(self):  # V7
        def boom(_device):
            raise RuntimeError("callback")
        self.h.registry.on_revoke(boom)
        self.h.registry.on_revoke(boom)
        self.assertTrue(self.h.registry.revoke(self.a[0]).revoked)
        self.assertNotIn(self.a[0], self.svc._private)
        self.assertEqual(self.get(self.a)[0], 401)

    def test_a_cache_only_entry_on_the_other_server_is_forgotten(self):  # review R4: no private layer
        remote = net_server.Server(self.svc, self.h.registry, net_server.LOOPBACK, 0, (), self.h.sink, None,
                                   view_wait=0, poll=0, clock=lambda: NOW, monotonic=lambda: 0.0,
                                   sleep=lambda _s: None, log=lambda _l: None)
        remote.handle_connection(FakeConn(req("GET", "/view?since=0", key=self.a[1])), TAIL)
        self.assertIn(self.a[0], remote._views)
        self.svc._private.pop(self.a[0], None)
        self.revoke_elsewhere(self.a[0])
        self.assertEqual(self.get(self.b)[0], 200)  # the loopback server prunes
        self.assertNotIn(self.a[0], remote._views)

    def test_a_device_paired_while_prune_lists_is_never_forgotten(self):  # review R5: stale list() race
        stale = self.h.registry.list()
        c = self.h.pair("c")

        def racing():  # c pairs and is seen after list() read the file
            self.svc._private[c[0]] = {"draft_chips": (CHIP,)}
            return stale
        self.h.registry.list = racing
        self.assertEqual(self.get(self.b)[0], 200)
        self.assertIn(c[0], self.svc._private)


    # DEVREGFIX1: the same registry behind the phone (remote gate) and the local window (loopback).
    def test_a_revoke_that_could_not_be_written_shuts_the_phone_out_at_the_gate(self):
        with clocked(), refuse_replace():
            self.assertEqual(self.h.registry.revoke(self.a[0]), NOT_WRITTEN)
        self.assertEqual(self.get(self.a)[0], 401)
        self.assertEqual(self.get(self.b, peer="100.64.0.8")[0], 200)
        self.assertEqual(self.get(self.h.local, peer=net_server.LOOPBACK)[0], 200)

    def test_a_held_registry_at_the_gate_answers_503_and_a_leftover_lock_file_is_nobody(self):
        now = [NOW]
        h = Harness(self, service=self.svc, clock=lambda: now[0])
        phone = h.pair("c")
        ask = req("GET", "/view?since=0", key=phone[1])
        other = elsewhere(h.registry.path.parent)
        other.path = h.registry.path
        self.assertTrue(h.registry.path.with_name("devices.writer.lock").exists())  # left by pair(): nobody holds it
        with clocked() as clock:
            now[0] = DUE
            self.assertEqual((h.ask(ask)[0], clock.slept), (200, 0))
            with other._locked():
                self.assertEqual(h.ask(ask)[0], 200)  # last_seen is fresh: no lock needed
                now[0] = DUE + devices.SEEN_EVERY
                for _ in range(3):
                    self.assertEqual(h.ask(ask)[0], 503)
            self.assertEqual(h.server.counts["unauthorized"], 0)
            self.assertEqual(h.ask(ask)[0], 200)

    def test_phone_and_local_window_poll_on_while_others_are_paired_and_revoked(self):  # CK10 race
        def polled(who, _now):
            return self.get(who, peer=net_server.LOOPBACK if who is self.h.local else "100.64.0.8")[0]
        with readers(polled, [self.b, self.h.local]) as seen:
            for n in range(12):
                phone = self.h.pair("c")
                self.assertEqual(self.get(phone)[0], 200)
                if n % 2:
                    self.revoke_elsewhere(phone[0])
                else:
                    self.assertTrue(self.h.registry.revoke(phone[0]).revoked)
                self.assertEqual(self.get(phone, peer=f"100.64.1.{n}")[0], 401)
        self.assertEqual(seen, {200})


class WireTests(unittest.TestCase):
    def test_default_views_encode_byte_identical_to_308135b(self):  # acceptance 3: wire unchanged
        for view, raw in WIRE_308135B:
            self.assertEqual(wire.encode_view("b1", 7, view), raw)
            self.assertEqual(wire.encode_view("b1", 7, port.common_view(port.device_view(view, {"speech": "x"}))), raw)

    def test_a_filled_speech_place_never_crosses_the_wire(self):  # F2: wire.py speech refusal
        view, raw = WIRE_308135B[0]
        with self.assertRaises(wire.WireError):
            wire.encode_view("b1", 7, port.device_view(view, {"speech": "x"}))
        with self.assertRaises(wire.WireError):
            wire.decode_view(raw.replace(b'"rows":[]', b'"rows":[],"speech":null'))
        self.assertEqual(wire.decode_view(raw)[2], view)


class TelegramTests(unittest.TestCase):
    def test_telegram_modules_never_import_the_face(self):  # negative 6: Telegram output unchanged
        root = Path(net_server.__file__).parents[1]
        files = sorted([*root.glob("telegram_*.py"), *root.glob("talk_tg_*.py")])
        self.assertTrue(files)
        for path in files:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                self.assertFalse([n for n in names if n.startswith("jarvis.face")], path.name)


class RegistryCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.reg = devices.Registry(self.root)
        self.path, self.lock = self.reg.path, self.reg.path.with_name("devices.lock")
        self.a, self.b = self.pair("a"), self.pair("b")

    def pair(self, name):
        paired = self.reg.pair(self.reg.issue_code(NOW), name, NOW)
        return paired.device.id, paired.key

    def other(self):
        return elsewhere(self.root)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = devices.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue().strip()


class RegistryReaderTests(RegistryCase):
    """DEVREGFIX1: a reader never fails a write, and a revoke that was not written still refuses here."""

    def test_reader_threads_never_fail_a_writer_and_never_see_an_unreadable_file(self):
        with readers(self.reg.check, [self.a[1], self.b[1]] * 2) as seen:
            for _ in range(60):  # any PermissionError ends the test
                self.assertTrue(self.reg.revoke(self.pair("c")[0]).revoked)
        self.assertEqual(seen, {self.a[0], self.b[0]})

    def test_a_revoke_under_readers_is_on_disk_when_it_returns(self):
        with readers(self.reg.check, [self.a[1], self.b[1]] * 2):
            for _ in range(20):
                phone, key = self.pair("c")
                self.assertTrue(self.reg.revoke(phone).revoked)
                self.assertEqual([d.revoked for d in self.other().list() if d.id == phone], [True])
                self.assertEqual(self.other().check(key, NOW), REVOKED)

    def test_a_revoke_whose_replace_never_succeeds_says_so_and_refuses_the_phone(self):
        heard, before = [], self.path.read_bytes()
        self.reg.on_revoke(heard.append)
        with clocked() as clock, refuse_replace():
            start = clock.now
            self.assertEqual(self.reg.revoke(self.a[0]), NOT_WRITTEN)
            self.assertGreaterEqual(clock.now - start, devices.REPLACE_WAIT)
            self.assertLess(clock.now - start, devices.LOCK_WAIT)  # the next writer still gets its turn
            self.assertEqual(self.reg.check(self.a[1], NOW), REVOKED)
            self.assertEqual(self.reg.check(self.b[1], DUE), self.b[0])  # a lost last_seen locks nobody out
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["devices.json", "devices.writer.lock"])  # no temp
        self.assertEqual(heard, [])
        self.assertEqual(self.reg.check(self.a[1], NOW), REVOKED)  # from that moment on, not only while it fails
        self.assertTrue(self.reg.revoke(self.a[0]).revoked)  # asked again: now it is written
        self.assertEqual(self.other().check(self.a[1], NOW), REVOKED)
        self.assertEqual(heard, [self.a[0]])

    def test_a_refused_replace_is_tried_again_and_the_gate_is_free_while_it_waits(self):
        waiting = []
        with clocked(lambda: waiting.append(devices._FILE.locked())), refuse_replace(times=2) as calls:
            self.assertTrue(self.reg.revoke(self.a[0]).revoked)
        self.assertEqual((calls, waiting), ([True] * 3, [False] * 2))
        self.assertEqual(self.other().check(self.a[1], NOW), REVOKED)

    def test_only_a_permission_error_is_tried_again(self):
        with clocked(), refuse_replace(error=OSError(28, "disk full")) as calls:
            self.assertEqual(self.reg.revoke(self.a[0]), NOT_WRITTEN)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.reg.check(self.a[1], NOW), REVOKED)

    def test_a_file_another_process_holds_open_is_replaced_once_it_closes(self):
        held = open(self.path, "rb")  # a real handle: no fake refuses here
        self.addCleanup(held.close)
        with clocked(held.close):
            self.assertTrue(self.reg.revoke(self.a[0]).revoked)
        self.assertEqual(self.other().check(self.a[1], NOW), REVOKED)

    def test_a_refused_open_is_tried_again_for_a_bounded_time(self):
        opened = []

        def opener(refused):
            def fake(*args):
                opened.append(devices._FILE.locked())
                if len(opened) <= refused:
                    raise PermissionError(13, "being replaced")
                return open(*args)
            return mock.patch.object(devices, "open", fake, create=True)
        with clocked(), opener(refused=1):
            self.assertEqual(self.reg.check(self.a[1], NOW), self.a[0])
        self.assertEqual(opened, [True, True])
        with clocked() as clock, opener(refused=10**6):
            start = clock.now
            self.assertEqual(self.reg.check(self.a[1], NOW), UNREADABLE)
            self.assertEqual(self.reg.list(), UNREADABLE)
            self.assertLess(clock.now - start, 4 * devices.READ_WAIT)

    def test_a_replace_that_lands_and_then_raises_is_not_reported_as_done(self):
        with clocked(), refuse_replace(lands=True, error=OSError(5, "late")):
            self.assertEqual(self.reg.revoke(self.a[0]), NOT_WRITTEN)
        for registry in (self.reg, self.other()):
            self.assertEqual(registry.check(self.a[1], NOW), REVOKED)
        self.assertTrue(self.reg.revoke(self.a[0]).revoked)

    def test_a_revoke_on_an_unreadable_file_still_refuses_once_it_reads_again(self):
        before = self.path.read_bytes()
        self.path.write_bytes(b"{")
        self.assertEqual(self.reg.revoke(self.a[0]), UNREADABLE)
        self.path.write_bytes(before)
        self.assertEqual(self.reg.check(self.a[1], NOW), REVOKED)
        self.assertEqual(self.reg.check(self.b[1], NOW), self.b[0])

    def test_a_failed_revoke_refuses_the_phone_in_every_registry_of_this_process(self):
        with clocked(), refuse_replace():
            self.assertEqual(self.reg.revoke(self.a[0]), NOT_WRITTEN)
        roots = [self.root, self.root / "talk" / ".."]  # one file, however its path is spelled
        if os.name == "nt":
            roots.append(str(self.root).upper())
        for root in roots:
            with self.subTest(root=root):
                self.assertEqual(devices.Registry(root).check(self.a[1], NOW), REVOKED)
                self.assertEqual(devices.Registry(root).check(self.b[1], NOW), self.b[0])
        self.assertEqual(self.other().check(self.a[1], NOW), self.a[0])  # another process: only the file tells it
        with tempfile.TemporaryDirectory() as temp:  # another registry with the same ids is not this one
            copy = devices.Registry(temp)
            copy.path.parent.mkdir(parents=True)
            copy.path.write_bytes(self.path.read_bytes())
            self.assertEqual(copy.check(self.a[1], NOW), self.a[0])

    def test_a_revoke_by_a_real_other_process_holds_at_the_next_check(self):
        with readers(self.reg.check, [self.b[1]] * 2) as seen:
            done = subprocess.run(
                [sys.executable, "-m", "jarvis.face.devices", "--root", str(self.root), "revoke", self.a[0]],
                cwd=REPO, capture_output=True, text=True, timeout=60)
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            self.assertEqual(self.reg.check(self.a[1], NOW), REVOKED)
        self.assertEqual(seen, {self.b[0]})

    def test_a_last_seen_that_cannot_be_written_costs_one_try_a_minute_and_refuses_nobody(self):
        with clocked() as clock, refuse_replace() as calls:
            self.assertEqual(self.reg.check(self.a[1], DUE), self.a[0])
            tried, now = len(calls), clock.now
            self.assertGreater(tried, 1)
            with self.other()._locked():  # a check that wants the lock now would wait, then refuse
                for _ in range(20):
                    self.assertEqual(self.reg.check(self.a[1], DUE + 1), self.a[0])
            self.assertEqual((len(calls), clock.now), (tried, now))
            self.assertEqual(self.reg.check(self.b[1], DUE + 1), self.b[0])  # each phone has its own minute
            self.assertGreater(len(calls), tried)
            tried = len(calls)
            self.assertEqual(self.reg.check(self.a[1], DUE + devices.SEEN_EVERY), self.a[0])
            self.assertGreater(len(calls), tried)
        self.assertEqual({d.last_seen for d in self.other().list()}, {int(NOW)})
        late = DUE + 2 * devices.SEEN_EVERY
        self.assertEqual(self.reg.check(self.a[1], late), self.a[0])  # writable again: it lands
        self.assertEqual(self.other().list()[0].last_seen, int(late))

    def test_a_revoke_of_no_id_is_refused_and_denies_nobody(self):
        for bad in ([], {}, None, 7, "0" * 16):
            self.assertEqual(self.reg.revoke(bad), devices.Refusal("unknown_device"))
        self.assertEqual(self.reg.check(self.a[1], NOW), self.a[0])

    def test_the_local_window_shows_a_revoke_that_was_not_written(self):
        self.pair(local_pair.LOCAL_NAME)
        store = mock.Mock()
        store.load_address.return_value = None
        with clocked(), refuse_replace():
            self.assertEqual(local_pair.ensure(self.reg, store, 8765, NOW).reason, "revoke_failed")

    def test_the_command_line_shows_a_revoke_that_was_not_written(self):
        with clocked(), refuse_replace():
            self.assertEqual(self.cli("revoke", self.a[0]), (1, "", "refused: write_failed"))
        code, out, _err = self.cli("revoke", self.a[0])
        self.assertEqual((code, "revoked" in out), (0, True))
        self.assertEqual(self.reg.check(self.a[1], NOW), REVOKED)  # the serving process reads it at once


class RegistryLockTests(RegistryCase):
    """DEVREGFIX1: a check that needs the lock and cannot have it, or finds the file changed once it has it.
    DEVREGFIX2: only a living holder keeps the lock, or a young empty devices.lock: an older build may be in it."""

    @contextlib.contextmanager
    def older_locked(self, clock):
        """Registry._locked of the builds before DEVREGFIX2, step by step."""
        deadline = clock.monotonic() + 2.0
        while True:
            try:
                fd = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except (FileExistsError, PermissionError):
                with contextlib.suppress(OSError):
                    if clock.time() - self.lock.stat().st_mtime > 30.0:
                        self.lock.unlink()
                        continue
                if clock.monotonic() > deadline:
                    raise TimeoutError("registry busy") from None
                clock.sleep(0.01)
        try:
            yield
        finally:
            os.close(fd)
            self.lock.unlink(missing_ok=True)

    def test_an_older_build_inside_its_write_cannot_undo_a_revoke(self):
        with clocked() as clock:
            with self.older_locked(clock):
                stale = self.path.read_bytes()
                with self.assertRaises(devices.RegistryBusy):
                    self.reg.revoke(self.a[0])
                self.assertGreaterEqual(clock.slept, devices.LOCK_WAIT)
                self.assertEqual((self.reg.check(self.b[1], DUE), self.reg.lock_refusal()), (BUSY, BUSY))
                self.path.write_bytes(stale)  # its last_seen write
            clock.slept = 0.0
            self.assertTrue(self.reg.revoke(self.a[0]).revoked)
            self.assertEqual((clock.slept, self.other().check(self.a[1], NOW)), (0, REVOKED))

    def test_an_older_build_waits_for_a_writer_of_this_build(self):
        with clocked() as clock, self.reg._locked():
            with self.assertRaises(TimeoutError), self.older_locked(clock):
                self.fail("both inside")
        self.assertFalse(self.lock.exists())

    def test_a_living_holder_refuses_a_due_phone_for_now_and_only_while_it_holds(self):
        with clocked():
            with self.other()._locked():
                for phone, key in (self.a, self.b):
                    self.assertEqual(self.reg.check(key, DUE - 1), phone)  # not due: no lock, every phone goes on
                    self.assertEqual(self.reg.check(key, DUE), BUSY)  # due: refused after LOCK_WAIT
                with self.assertRaises(devices.RegistryBusy):  # never reported as done
                    self.reg.revoke(self.a[0])
                self.assertEqual(self.reg.check(self.a[1], NOW), REVOKED)
                self.assertEqual(self.reg.check(self.a[1], DUE), REVOKED)  # known here: not "try again"
            self.assertEqual(self.reg.check(self.b[1], DUE), self.b[0])
        self.assertEqual({d.id: d.last_seen for d in self.other().list()}, {self.a[0]: int(NOW), self.b[0]: int(DUE)})
        self.assertFalse(any(d.revoked for d in self.other().list()))

    def test_a_revoke_asked_while_a_check_waits_for_a_held_lock_is_revoked_and_not_busy(self):
        real, asked = devices._take, []

        def take(fd):
            if not asked:  # the check is past its first look and waits: now the owner revokes the phone here
                asked.append(fd)
                with self.assertRaises(devices.RegistryBusy):
                    self.reg.revoke(self.a[0])
            real(fd)

        with clocked(), self.other()._locked(), mock.patch.object(devices, "_take", take):
            self.assertEqual(self.reg.check(self.a[1], DUE), REVOKED)
            self.assertEqual(self.reg.check(self.b[1], DUE), BUSY)
        self.assertEqual(len(asked), 1)

    def test_a_holder_that_is_killed_frees_the_registry_at_once(self):
        code = ("import sys\nfrom jarvis.face import devices\nwith devices.Registry(sys.argv[1])._locked():\n"
                "    print('held', flush=True)\n    sys.stdin.read()")
        held = subprocess.Popen([sys.executable, "-c", code, str(self.root)], cwd=REPO, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(held.stdin.close)
        self.addCleanup(held.stdout.close)
        self.addCleanup(held.wait)
        self.addCleanup(held.kill)
        self.assertEqual(held.stdout.readline(), "held\n")
        with clocked() as clock:
            clock.now = self.lock.stat().st_mtime  # to a reader of file dates the lock is brand new
            self.assertEqual(self.reg.check(self.a[1], DUE), BUSY)
            held.kill()
            held.wait(30)
            clock.now, clock.slept = self.lock.stat().st_mtime, 0.0
            self.assertEqual(self.reg.check(self.a[1], DUE), self.a[0])
            self.assertTrue(self.reg.revoke(self.b[0]).revoked)
            self.assertEqual(self.reg.check(self.pair("c")[1], NOW), self.reg.list()[-1].id)
            self.assertEqual(clock.slept, 0)

    def test_a_check_that_cannot_take_the_lock_does_not_raise(self):
        for number, (error, answer) in enumerate((
                (devices.RegistryBusy("registry busy"), BUSY), (PermissionError(13, "x"), self.a[0]),
                (OSError(28, "disk full"), self.a[0]))):
            with self.subTest(error=error), mock.patch.object(self.reg, "_locked", side_effect=error) as locked:
                self.assertEqual(self.reg.check(self.a[1], DUE + number * devices.SEEN_EVERY), answer)
                self.assertEqual(locked.call_count, 1)
                self.assertEqual(self.reg.check(self.a[1], NOW), self.a[0])

    def test_a_lock_file_that_cannot_be_opened_is_broken_and_not_a_living_holder(self):
        third = self.pair("c")[0]
        self.lock.unlink(missing_ok=True)
        self.lock.mkdir()  # os.open refuses a folder on every system
        with clocked():
            self.assertEqual(self.reg.check(self.a[1], DUE), self.a[0])
            self.assertEqual(self.reg.revoke(self.a[0]), UNREADABLE)
            self.assertEqual(self.reg.check(self.a[1], DUE), REVOKED)
            self.assertEqual(self.cli("revoke", third), (1, "", "refused: registry_unreadable"))
            self.lock.rmdir()
            self.assertEqual(self.reg.check(self.b[1], DUE), self.b[0])
            self.lock.touch(0o400)  # read-only and left behind: Windows deletes it for nobody
            self.assertEqual(self.reg.check(self.b[1], DUE + devices.SEEN_EVERY), self.b[0])
            self.assertEqual(self.reg.lock_refusal(), UNREADABLE)
            self.assertRaises(devices.LockUnusable, devices._older_lock(self.path / "devices.lock", 0).__enter__)

    def break_lock(self):
        self.lock.unlink(missing_ok=True)
        self.lock.mkdir()

    def test_neg_an_unusable_lock_writes_nothing_and_reports_nothing_as_done(self):
        heard, before = [], self.path.read_bytes()
        self.reg.on_revoke(heard.append)
        self.break_lock()
        with clocked():
            self.assertEqual(self.reg.lock_refusal(), UNREADABLE)
            self.assertEqual(self.reg.pair(self.reg.issue_code(NOW), "c", NOW), UNREADABLE)
            self.assertEqual(self.reg.revoke(self.a[0]), UNREADABLE)
        self.assertEqual((heard, self.path.read_bytes()), ([], before))
        self.assertEqual(self.reg.check(self.a[1], NOW), REVOKED)  # refused here from the first try on
        self.assertEqual(self.other().check(self.a[1], NOW), self.a[0])  # and never said to be on disk

    def test_neg_a_lock_whose_stat_is_denied_refuses_pair_and_revoke(self):
        heard, before, real = [], self.path.read_bytes(), Path.stat
        self.reg.on_revoke(heard.append)
        self.lock.write_bytes(b"")

        def stat(path, **how):
            if path.name == "devices.lock":
                raise PermissionError(13, "x")
            return real(path, **how)
        with clocked(), mock.patch.object(Path, "stat", stat):
            self.assertEqual(self.reg.pair(self.reg.issue_code(NOW), "c", NOW), UNREADABLE)
            self.assertEqual(self.reg.revoke(self.a[0]), UNREADABLE)
        self.assertEqual((heard, self.path.read_bytes()), ([], before))
        self.assertEqual(self.reg.check(self.a[1], NOW), REVOKED)

    def test_neg_an_unusable_lock_lets_no_revoked_unknown_or_unreadable_key_in(self):
        self.assertTrue(self.other().revoke(self.a[0]).revoked)
        self.break_lock()
        with clocked():
            self.assertEqual(self.reg.check(self.a[1], DUE), REVOKED)
            self.assertIs(type(self.reg.check("0" * 64, DUE)), devices.Refusal)
            self.path.write_bytes(b"{")
            self.assertEqual(self.reg.check(self.b[1], DUE), UNREADABLE)

    def test_neg_what_changed_while_the_lock_was_tried_in_vain_is_seen(self):
        before = self.path.read_bytes()

        def after(act, at):
            def locked():
                act()
                raise devices.LockUnusable("x")
            with mock.patch.object(self.reg, "_locked", locked):
                return self.reg.check(self.a[1], at)
        self.assertEqual(after(self.path.unlink, DUE), REVOKED)
        self.path.write_bytes(before)
        self.assertEqual(after(lambda: self.path.write_bytes(b"{"), DUE + devices.SEEN_EVERY), BUSY)
        self.path.write_bytes(before)
        self.assertEqual(after(lambda: self.other().revoke(self.a[0]), DUE + 2 * devices.SEEN_EVERY), REVOKED)

    def test_an_unusable_lock_is_waited_for_once_and_not_on_every_poll(self):
        self.break_lock()
        with clocked() as clock:
            self.assertEqual(self.reg.check(self.a[1], DUE), self.a[0])
            waited = clock.slept
            self.assertGreater(waited, 0)
            self.assertEqual(self.reg.check(self.a[1], DUE + 1), self.a[0])
            self.assertEqual(clock.slept, waited)
            self.assertEqual(self.reg.check(self.a[1], DUE + devices.SEEN_EVERY), self.a[0])
            self.assertGreater(clock.slept, waited)

    def test_a_drive_without_byte_locks_is_unusable_and_not_busy(self):
        with clocked() as clock, mock.patch.object(devices, "_take", side_effect=OSError(22, "no locks here")):
            self.assertEqual(self.reg.lock_refusal(), UNREADABLE)
            self.assertEqual(self.reg.check(self.a[1], DUE), self.a[0])
            self.assertEqual(self.reg.revoke(self.b[0]), UNREADABLE)
            self.assertEqual(clock.slept, 0)

    def test_the_lock_question_names_a_living_holder_and_changes_nothing(self):
        before = self.path.read_bytes()
        self.assertIsNone(self.reg.lock_refusal())
        with clocked(), self.other()._locked():
            self.assertEqual(self.reg.lock_refusal(), BUSY)
        self.assertIsNone(self.reg.lock_refusal())
        self.assertEqual(self.path.read_bytes(), before)

    def test_the_command_line_shows_a_busy_registry(self):
        with clocked(), self.other()._locked():
            self.assertEqual(self.cli("revoke", self.a[0]), (1, "", "refused: registry_busy"))
        with mock.patch.object(devices.Registry, "_locked", side_effect=OSError(28, "disk full")):
            self.assertEqual(self.cli("revoke", self.b[0]), (1, "", "refused: write_failed"))

    def test_a_lock_file_left_behind_blocks_nobody_once_it_is_stale_or_of_this_build(self):
        with clocked() as clock:
            for number, (age, content, free) in enumerate((
                    (0, b"", False), (devices.LOCK_STALE + 1, b"", True), (0, b"1", True), (-1000, b"1", True))):
                with self.subTest(age=age, content=content):
                    self.lock.write_bytes(content)
                    os.utime(self.lock, (clock.now - age, clock.now - age))
                    clock.slept = 0.0
                    self.assertEqual(self.reg.check(self.a[1], DUE + number * devices.SEEN_EVERY),
                                     self.a[0] if free else BUSY)
                    self.assertEqual((clock.slept == 0, self.lock.exists()), (free, not free))

    def test_an_unlock_that_fails_does_not_make_finished_work_look_failed(self):
        heard, phone = [], self.pair("c")[0]
        self.reg.on_revoke(heard.append)
        module, name, unlock = ((devices.msvcrt, "locking", "LK_UNLCK") if devices.msvcrt
                                else (devices.fcntl, "flock", "LOCK_UN"))
        real, unlock, failed = getattr(module, name), getattr(module, unlock), []

        def refuse(fd, mode, *rest):
            if mode == unlock:
                failed.append(fd)
                raise OSError(5, "unlock")
            return real(fd, mode, *rest)
        with clocked() as clock:
            with mock.patch.object(module, name, refuse):
                self.assertTrue(self.reg.revoke(phone).revoked)
            self.assertEqual((len(failed), heard), (1, [phone]))
            self.assertTrue(next(d for d in self.other().list() if d.id == phone).revoked)
            self.assertTrue(self.other().revoke(self.b[0]).revoked)  # closing the file freed the lock
            self.assertEqual(clock.slept, 0)

    def between(self, act):
        """A due check of phone a: act() runs after its first read and before it has the lock."""
        real = self.reg._locked

        def locked():
            del self.reg._locked  # once: act() may take the lock itself
            act()
            return real()
        self.reg._locked = locked
        return self.reg.check(self.a[1], DUE)

    def test_a_revoke_between_the_check_and_its_lock_wins(self):
        self.assertEqual(self.between(lambda: self.other().revoke(self.a[0])), REVOKED)
        self.assertEqual([d.revoked for d in self.other().list()], [True, False])

    def test_a_failed_revoke_between_the_check_and_its_lock_wins(self):
        def fail():
            with clocked(), refuse_replace():
                self.assertEqual(self.reg.revoke(self.a[0]), NOT_WRITTEN)
        self.assertEqual(self.between(fail), REVOKED)

    def test_a_registry_gone_or_broken_between_the_check_and_its_lock_refuses(self):
        before = self.path.read_bytes()
        self.assertEqual(self.between(self.path.unlink), REVOKED)
        self.path.write_bytes(before)
        self.assertEqual(self.between(lambda: self.path.write_bytes(b"{")), BUSY)
        self.assertEqual(self.path.read_bytes(), b"{")  # never written over

    def test_a_last_seen_write_that_failed_while_waiting_is_not_tried_again(self):
        def fail():
            with clocked(), refuse_replace():
                self.assertEqual(self.reg.check(self.a[1], DUE), self.a[0])
        self.assertEqual(self.between(fail), self.a[0])
        self.assertEqual(self.other().list()[0].last_seen, int(NOW))

    def test_a_later_last_seen_written_while_waiting_is_kept(self):
        self.assertEqual(self.between(lambda: self.other().check(self.a[1], DUE + 5)), self.a[0])
        self.assertEqual(self.other().list()[0].last_seen, int(DUE + 5))


if __name__ == "__main__":
    unittest.main()
