"""FACECILA4C: show_older / show_newest page one device's view inside the 200-row window (K64 option a)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from jarvis.face import local_service as ls  # noqa: E402
from jarvis.face import net_server, port, wire  # noqa: E402
from jarvis.face import view as face_view  # noqa: E402
from tests.adversarial import HOSTILE_NUMBERS, each  # noqa: E402
from tests.test_face_host_feed import HostCase, make_root, until  # noqa: E402
from tests.test_face_local_service import Store  # noqa: E402
from tests.test_face_net_server import TAIL, Harness, cmd, req  # noqa: E402

W = port.WINDOW_ROWS["large"]
STEP = ls.PAGE_ROWS
FIXTURE = (26558, "165e11fb4d5c64c8bacd5abc3c65f76824fc2f26698c63b99e26545b8007fcb2")  # 150 turns, large, pre-change
ROOT = Path(ls.__file__).resolve().parents[2]
NAMES = ("show_older", "show_newest")
TOPICS = {"group": "", "topics": [{"id": "a", "title": "t", "summary": "", "current": False, "needs_you": False}]}


def turns(n):
    return [{"id": f"t{i}", "kind": "text", "state": "done", "text": f"soru {i}", "reply": f"cevap {i}"}
            for i in range(n)]


def fields(vm, **changes):
    return port.ViewModel(**{**{s: getattr(vm, s) for s in port.ViewModel.__slots__}, **changes})


def refused(call):
    """A wire refusal, raised or returned."""
    try:
        result = call()
    except wire.WireError:
        return True
    return type(result) is wire.WireError


def ids(vm):
    return [r.entry_id for r in vm.rows]


class ShowOlderUnitTests(unittest.TestCase):
    def vm(self):
        entries = ls._entries({"turns": turns(150)}, {})
        return port.present(entries, {"ring": "idle"}, None, "yazili", "large", link="ok")

    def test_a1_the_commands_are_fieldless_and_listed_together(self):
        vm = self.vm()
        for name in NAMES:
            self.assertEqual((), port.COMMANDS[name])
            self.assertIn(name, net_server.REMOTE_COMMANDS)
            self.assertIs(type(port.validate({"name": name}, vm)), port.Command)
        self.assertIn("folded", port.ViewModel.__slots__)
        self.assertEqual(0, vm.folded)
        self.assertEqual((200, 200), (W, port.WINDOW_ROWS["full"]))  # WINDOW_ROWS unchanged

    def test_negative1_any_field_is_refused(self):
        vm = self.vm()
        for name in NAMES:
            each(self, ({"x": 1}, {"size": "large"}, {"topic_id": "a"}, {"rows": 100}, {"offset": 1}),
                 lambda extra: self.assertIs(type(port.validate({"name": name, **extra}, vm)), port.Refusal))

    def test_a3_the_default_view_is_byte_identical_to_the_pre_change_fixture(self):
        body = wire.encode_view("a" * 16, 7, self.vm())
        self.assertEqual(FIXTURE, (len(body), hashlib.sha256(body).hexdigest()))
        self.assertNotIn(b'"folded"', body)

    def test_contract_folded_is_a_strict_int_on_the_wire(self):
        vm = self.vm()
        for good in (1, 100, port.MAX_SIZE):
            self.assertEqual(good, wire.decode_view(wire.encode_view("b1", 1, fields(vm, folded=good)))[2].folded)
        self.assertEqual(0, wire.decode_view(wire.encode_view("b1", 1, vm))[2].folded)  # absent means newest
        body5 = wire.encode_view("b1", 1, fields(vm, folded=5))
        self.assertRegex(body5, rb'"folded":\s*5')
        bad = [True, False, 1.5, -1, port.MAX_SIZE + 1, "1", None, [], {}]
        bad += [v for v in HOSTILE_NUMBERS if not (type(v) is int and 0 <= v <= port.MAX_SIZE)]

        def check(value):
            self.assertTrue(refused(lambda: wire.encode_view("b1", 1, fields(vm, folded=value))))
            try:
                raw = json.dumps(value).encode()
            except (TypeError, ValueError):
                return
            self.assertTrue(refused(lambda: wire.decode_view(re.sub(rb'"folded":\s*5', b'"folded":' + raw, body5))))
        each(self, bad, check)

    def test_a5_faceview_slots_send_the_commands_and_folded_reaches_the_property(self):
        vm, sent = self.vm(), []
        for slot in (face_view.FaceView.showOlder, face_view.FaceView.showNewest):
            self.assertEqual("sent", slot(NS(_link="ok", _vm=vm, _send=lambda d: sent.append(d) or "sent")))
            self.assertIsNone(slot(NS(_link="unreachable", _vm=vm, _send=sent.append)))  # K41: no dead send
        self.assertEqual([{"name": "show_older"}, {"name": "show_newest"}], sent)
        self.assertEqual(7, face_view.FaceView.folded.fget(NS(_folded=7)))
        source = Path(face_view.__file__).read_text(encoding="utf-8")
        self.assertIn('folded = getattr(vm, "folded", 0)', source)
        self.assertIn("self.foldedChanged.emit()", source)

    def test_negative3_only_the_face_layer_names_the_commands(self):
        hits = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "jarvis").rglob("*.py")
                      if "show_older" in p.read_text(encoding="utf-8", errors="replace"))
        self.assertEqual(["jarvis/face/local_service.py", "jarvis/face/net_server.py", "jarvis/face/port.py",
                          "jarvis/face/view.py"], hits)


class ShowOlderHostTests(HostCase):
    def boot(self, n=250):
        run = self.start(make_root(self))
        self.assertTrue(until(lambda: self.settled(run)))
        run.svc._publish({"turns": turns(n)})
        self.assertIs(type(run.svc.send({"name": "resize", "size": "large"})), port.Command)
        return run

    def total(self, svc):
        return len(ls._entries(svc._model, svc._notes))

    def expected(self, svc, end):
        return ids(svc._present(ls._entries(svc._model, svc._notes)[:end]))

    def remote(self, run, name):
        command = port.validate({"name": name}, run.svc.view(port.LOCAL_DEVICE))
        self.assertEqual(200, run.ask(req("POST", "/command", wire.encode_command(command), key=run.key))[0])

    def test_a2_a3_negative4_local_steps_back_100_rows_to_the_record_start(self):
        run = self.boot()
        svc, dev = run.svc, port.LOCAL_DEVICE
        n = self.total(svc)
        self.assertGreaterEqual(n, W + 2 * STEP)
        v0 = svc.view(dev)
        self.assertEqual((self.expected(svc, n), W, 0), (ids(v0), len(v0.rows), v0.folded))
        end = n
        for _ in range(n // STEP + 2):  # the last steps are at the record start: unchanged, no error
            end = max(W, end - STEP)
            self.assertIs(type(svc.send({"name": "show_older"}, dev)), port.Command)
            shown = svc.view(dev)
            self.assertEqual((self.expected(svc, end), max(0, end - W)), (ids(shown), shown.folded))
        self.assertIs(type(svc.send({"name": "show_newest"}, dev)), port.Command)
        self.assertEqual(wire.encode_view("a" * 16, 7, v0), wire.encode_view("a" * 16, 7, svc.view(dev)))
        self.assertEqual(0, svc.view(None).folded)

    def test_a2_negative5_a_device_pages_only_itself_and_remote_carries_folded(self):
        run = self.boot()
        svc = run.svc
        n = self.total(svc)
        local0 = ids(svc.view(port.LOCAL_DEVICE))
        self.assertEqual(0, run.remote_view().folded)
        self.remote(run, "show_older")
        phone = run.remote_view()
        self.assertEqual((self.expected(svc, n - STEP), n - STEP - W), (ids(phone), phone.folded))
        self.assertEqual(local0, ids(svc.view(port.LOCAL_DEVICE)))  # A paged, B did not move
        svc.send({"name": "show_older"}, port.LOCAL_DEVICE)
        svc.send({"name": "show_older"}, port.LOCAL_DEVICE)
        self.assertEqual(ids(phone), ids(run.remote_view()))  # B paged, A did not move
        self.remote(run, "show_newest")
        newest = run.remote_view()
        self.assertEqual((self.expected(svc, n), 0), (ids(newest), newest.folded))

    def test_a4_a_new_answer_keeps_a_paged_view_still(self):
        run = self.boot()
        svc = run.svc
        self.remote(run, "show_older")
        before = run.remote_view()
        svc._publish({"turns": turns(251)})
        after = run.remote_view()
        self.assertEqual((ids(before), before.folded), (ids(after), after.folded))
        local = svc.view(port.LOCAL_DEVICE)
        self.assertEqual((self.expected(svc, self.total(svc)), 0), (ids(local), local.folded))

    def test_a2_a_topic_switch_returns_every_device_to_the_newest(self):
        run = self.boot()
        svc = run.svc
        self.remote(run, "show_older")
        svc.send({"name": "show_older"}, port.LOCAL_DEVICE)
        self.assertEqual(2, len(svc._ends))
        svc._focus = Store()

        def switch():
            with svc._vlock:
                svc._view = fields(svc._view, topics=TOPICS)
            return svc.send({"name": "topic_open", "topic_id": "a"})
        self.assertTrue(until(lambda: type(switch()) is port.Command, rounds=50))
        self.assertEqual({}, svc._ends)
        self.assertEqual((0, 0), (run.remote_view().folded, svc.view(port.LOCAL_DEVICE).folded))

    def test_ck10_paging_races_new_answers_without_error(self):
        run = self.boot()
        svc, errors = run.svc, []

        def pager():
            try:
                for i in range(200):
                    result = svc.send({"name": "show_older" if i % 3 else "show_newest"}, port.LOCAL_DEVICE)
                    if type(result) is not port.Command or type(svc.view(port.LOCAL_DEVICE)) is not port.ViewModel:
                        errors.append(result)
            except Exception as exc:  # noqa: BLE001 - the test reports any raise
                errors.append(exc)
        worker = threading.Thread(target=pager)
        worker.start()
        for k in range(250, 300):
            svc._publish({"turns": turns(k)})
        worker.join(30)
        self.assertFalse(worker.is_alive())
        self.assertEqual([], errors)
        svc.send({"name": "show_newest"}, port.LOCAL_DEVICE)
        self.assertEqual(0, svc.view(port.LOCAL_DEVICE).folded)


class ShowOlderNetTests(unittest.TestCase):
    def test_negative2_an_unpaired_key_is_401_and_reaches_nothing(self):
        for name in NAMES:
            with self.subTest(name=name):
                _device, stranger = Harness(self).pair()
                h = Harness(self)
                self.assertEqual(401, h.ask(req("POST", "/command", cmd(name), key=stranger))[0])
                self.assertEqual([], h.service.commands)
                self.assertEqual((401, b""), Harness(self, local=True).ask(
                    req("POST", "/command", cmd(name), key=Harness(self, local=True).local[1]), TAIL))
                self.assertEqual(200, h.ask(req("POST", "/command", cmd(name), key=h.pair()[1]))[0])
                self.assertEqual([name], [c.name for c in h.service.commands])
