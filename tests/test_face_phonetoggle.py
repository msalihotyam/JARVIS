"""PHONETOGGLESW1: the phone-approve switch. Only the window at this PC turns it on; off at every start."""
from __future__ import annotations

import itertools
import json
import threading

from jarvis.face import net_server, port, wire
from jarvis.face.local_service import LocalService
from tests import test_face_host_parity as host_parity
from tests.test_face_host_feed import NOW, make_root
from tests.test_face_local_service import Case
from tests.test_face_net_server import TAIL, Harness, cmd, req

ON, OFF = "phone_approve_on", "phone_approve_off"
LOCAL_ONLY = (200, port.Refusal("local_only"))


def answer(reply):
    status, body = reply
    return status, wire.decode_command_response(body)[0]


class SwitchTests(Case):
    """The switch on one LocalService, no host."""

    def test_neg_default_is_off(self):
        self.assertIs(False, self.service().phone_approve_on())

    def test_neg_command_with_fields_refused(self):
        svc = self.service()
        for extra in ({"x": 1}, {"on": True}, {"device": "local"}, {"text": ""}, {"origin": "local"}):
            with self.subTest(extra=extra):
                self.assertEqual(port.Refusal("unexpected or missing command fields"), svc.send({"name": ON, **extra}))
                self.assertIs(False, svc.phone_approve_on())
        svc.send({"name": ON})
        self.assertIs(port.Refusal, type(svc.send({"name": OFF, "x": 1})))
        self.assertIs(True, svc.phone_approve_on())  # a refused command changes nothing

    def test_neg_near_names_are_unknown(self):
        svc = self.service()
        for name in ("phone_approve", "PHONE_APPROVE_ON", ON + " ", ON + "\n", "phone_approve_toggle", None, True):
            with self.subTest(name=repr(name)):
                self.assertEqual(port.Refusal("unknown command"), svc.send({"name": name}))
        self.assertIs(False, svc.phone_approve_on())

    def test_neg_a_new_service_is_off(self):
        first = self.service()
        first.send({"name": ON})
        self.assertIs(True, first.phone_approve_on())
        self.assertIs(False, self.service().phone_approve_on())

    def test_neg_a_stopped_service_refuses(self):
        svc = self.service()
        svc.stop()
        self.assertEqual(port.Refusal("stopped"), svc.send({"name": ON}))
        self.assertIs(False, svc.phone_approve_on())

    def test_neg_a_view_without_link_refuses(self):
        vm = port.present([], {"ring": "idle"}, None, "yazili", "small", link="unknown")
        self.assertIs(port.ViewModel, type(vm))
        for name in (ON, OFF):
            self.assertEqual(port.Refusal("link"), port.validate({"name": name}, vm))

    def test_neg_getter_says_true_only_for_exactly_true(self):
        svc = self.service()
        for value in (1, "on", "True", [True], object(), None, 0):
            svc._phone_approve = value
            self.assertIs(False, svc.phone_approve_on(), repr(value))
        self.assertIs(False, LocalService.__new__(LocalService).phone_approve_on())  # half built: off, no raise

    def test_neg_not_in_the_remote_list(self):
        self.assertEqual(set(), {ON, OFF} & set(net_server.REMOTE_COMMANDS))
        self.assertEqual(((), ()), (port.COMMANDS[ON], port.COMMANDS[OFF]))

    def test_local_on_then_off(self):
        svc = self.service()
        for device in ("", None, port.LOCAL_DEVICE):
            for name, want in ((OFF, False), (ON, True), (ON, True), (OFF, False), (OFF, False)):
                result = svc.send({"name": name}, device)
                self.assertEqual((port.Command, name), (type(result), result.name))
                self.assertIs(want, svc.phone_approve_on())

    def test_neg_the_switch_changes_no_byte_of_the_phone_view(self):
        svc = self.service()  # no feed: nothing else moves the view
        h = Harness(self, local=True, service=svc)
        _device, key = h.pair()
        before, shown = h.ask(req("GET", "/view?since=0", key=key)), svc.view()
        self.assertEqual(200, before[0])
        for name, want in ((ON, True), (OFF, False)):
            self.assertEqual((200, None), answer(h.ask(req("POST", "/command", cmd(name), key=h.local[1]),
                                                       net_server.LOOPBACK)))
            self.assertIs(want, svc.phone_approve_on())
            self.assertEqual(before, h.ask(req("GET", "/view?since=0", key=key)))
            self.assertIs(shown, svc.view())
        self.assertNotIn(b"phone_approve", before[1])


class HostSwitchTests(Case):
    """CK13: the service service_host.build builds, the phone and the window through the net server."""

    def boot(self, root, saved, ticks):
        run = host_parity.LocalWindowPinTests.boot(self, root, saved, ticks)
        run.outer, registry = run.host._service, run.host._registry
        run.service = run.outer._inner  # the LocalService under the host's dictation wrapper; it holds the switch
        run.phone = registry.pair(registry.issue_code(NOW), "phone", NOW).key
        run.post = lambda name, key, peer: answer(run.ask(req("POST", "/command", cmd(name), key=key), peer))
        return run

    def start(self):
        saved = {}
        run = self.boot(make_root(self), saved, itertools.count(1000, 10))
        run.window = saved["key"]
        return run

    def test_neg_remote_device_cannot_turn_on(self):
        run = self.start()
        for peer in (TAIL, net_server.LOOPBACK):  # a phone on 127.0.0.1 stays a phone
            self.assertEqual(LOCAL_ONLY, run.post(ON, run.phone, peer))
            self.assertIs(False, run.service.phone_approve_on())
        self.assertEqual((200, None), run.post(ON, run.window, net_server.LOOPBACK))
        self.assertEqual(LOCAL_ONLY, run.post(OFF, run.phone, TAIL))  # nor off
        self.assertIs(True, run.service.phone_approve_on())
        self.assertNotIn(b"phone_approve", run.ask(req("GET", "/view?since=0", key=run.phone), TAIL)[1])

    def test_neg_the_window_key_from_another_address_cannot_turn_on(self):
        run = self.start()
        status, _body = run.ask(req("POST", "/command", cmd(ON), key=run.window), TAIL)
        self.assertNotEqual(200, status)
        self.assertIs(False, run.service.phone_approve_on())

    def test_neg_fields_over_the_wire_are_malformed(self):
        run = self.start()
        raw = json.dumps({"wire": 1, "name": ON, "fields": {"on": True}}).encode()
        for key, peer in ((run.window, net_server.LOOPBACK), (run.phone, TAIL)):
            self.assertEqual(wire.STATUS_MALFORMED, run.ask(req("POST", "/command", raw, key=key), peer)[0])
        self.assertIs(False, run.service.phone_approve_on())

    def test_neg_restart_turns_off(self):
        root, saved, ticks = make_root(self), {}, itertools.count(1000, 10)
        run = self.boot(root, saved, ticks)
        self.assertIs(False, run.service.phone_approve_on())
        self.assertEqual((200, None), run.post(ON, saved["key"], net_server.LOOPBACK))
        self.assertIs(True, run.service.phone_approve_on())
        self.assertEqual("stopped", run.host.stop(5.0))
        written = [p.name for p in root.rglob("*") if p.is_file() and b"phone_approve" in p.read_bytes()]
        self.assertEqual([], written)  # nothing on disk could turn it on again
        again = self.boot(root, saved, ticks)
        self.assertIs(False, again.service.phone_approve_on())

    def test_window_and_in_process_window_turn_it_on_and_off(self):
        run = self.start()
        self.assertEqual((200, None), run.post(ON, run.window, net_server.LOOPBACK))
        self.assertIs(True, run.service.phone_approve_on())
        self.assertEqual(OFF, run.outer.send({"name": OFF}, port.LOCAL_DEVICE).name)
        self.assertIs(False, run.service.phone_approve_on())

    def test_neg_race_a_phone_never_moves_the_switch_the_window_uses(self):  # CK10
        run = self.start()
        for name, state in ((OFF, False), (ON, True)):
            self.assertEqual((200, None), run.post(name, run.window, net_server.LOOPBACK))
            gate, got, seen, problems = threading.Barrier(3), [], [], []

            def work(key, peer, sent, out, gate=gate, seen=seen, problems=problems):
                try:
                    gate.wait(30)
                    for _ in range(10):
                        out.append(run.post(sent, key, peer))
                        seen.append(run.service.phone_approve_on())
                except Exception as exc:  # noqa: BLE001 - reported below, never swallowed
                    problems.append(repr(exc))

            mine, other = [], OFF if name == ON else ON
            jobs = [(run.phone, TAIL, other, got), (run.phone, net_server.LOOPBACK, other, got),
                    (run.window, net_server.LOOPBACK, name, mine)]
            workers = [threading.Thread(target=work, args=job) for job in jobs]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(60)
            self.assertEqual([], problems)
            self.assertEqual(([LOCAL_ONLY] * 20, [(200, None)] * 10, [state] * 30), (got, mine, seen))
