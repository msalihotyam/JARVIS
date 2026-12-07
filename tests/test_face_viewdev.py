"""VIEWDEV1: the per-device view at the gate. Temp dirs and fakes only; no network, no live DB."""
import ast
import json
import re
import tempfile
import threading
import unittest
from pathlib import Path

from jarvis.face import devices, dictation, net_server, port, wire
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


class LayerTests(unittest.TestCase):
    def test_none_is_common_and_a_device_adds_only_its_own_layer(self):  # acceptance 1, 2; negative 5
        svc, a, b = service(self), "a" * 16, "b" * 16
        svc._private[a] = {"draft_chips": (CHIP,)}
        self.assertEqual(port.PRIVATE_FIELDS, ("draft_chips", "speech", "conveyor_requests"))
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
        self.assertTrue(devices.Registry(self.h.registry.path.parents[2]).revoke(device_id).revoked)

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
        devices.Registry(h.registry.path.parents[2]).revoke(device)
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


if __name__ == "__main__":
    unittest.main()
