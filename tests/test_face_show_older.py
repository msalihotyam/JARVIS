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
from tests.test_face_local_service import Case, Store  # noqa: E402
from tests.test_face_net_server import TAIL, Harness, cmd, req  # noqa: E402
from tests.test_face_speak_bind import window  # noqa: E402
from tests.test_face_speak_port import FakeSpeaker  # noqa: E402
from jarvis.face import outbox  # noqa: E402

W = port.WINDOW_ROWS["large"]
STEP = ls.PAGE_ROWS
FIXTURE = (26558, "165e11fb4d5c64c8bacd5abc3c65f76824fc2f26698c63b99e26545b8007fcb2")  # 150 turns, large, pre-change
ROOT = Path(ls.__file__).resolve().parents[2]
NAMES = ("show_older", "show_newest")
TOPICS = {"group": "", "topics": [{"id": "a", "title": "t", "summary": "", "current": False, "needs_you": False}]}


def turns(n, state="done", pending=()):
    return [{"id": f"t{i}", "kind": "text", "state": "pending" if i in pending else state, "text": f"soru {i}",
             "reply": f"cevap {i}"} for i in range(n)]


class RecInbox(ls.Inbox):
    """Records every put and hands nothing to the worker: proves a command never reaches the brain."""

    def __init__(self):
        super().__init__()
        self.got = []

    def put(self, item):
        self.got.append(item)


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
        self.assertEqual(2**31 - 1, wire.FOLDED_MAX)  # F5: a Qt int holds every folded
        for good in (1, 100, wire.FOLDED_MAX):
            self.assertEqual(good, wire.decode_view(wire.encode_view("b1", 1, fields(vm, folded=good)))[2].folded)
        self.assertEqual(0, wire.decode_view(wire.encode_view("b1", 1, vm))[2].folded)  # absent means newest
        body5 = wire.encode_view("b1", 1, fields(vm, folded=5))
        self.assertRegex(body5, rb'"folded":\s*5')
        bad = [True, False, 1.5, -1, wire.FOLDED_MAX + 1, port.MAX_SIZE, "1", None, [], {}]
        bad += [v for v in HOSTILE_NUMBERS if not (type(v) is int and 0 <= v <= wire.FOLDED_MAX)]

        def check(value):
            self.assertTrue(refused(lambda: wire.encode_view("b1", 1, fields(vm, folded=value))))
            try:
                raw = json.dumps(value).encode()
            except (TypeError, ValueError):
                return
            self.assertTrue(refused(lambda: wire.decode_view(re.sub(rb'"folded":\s*5', b'"folded":' + raw, body5))))
        each(self, bad, check)

    def test_folded_reaches_the_property(self):
        self.assertEqual(7, face_view.FaceView.folded.fget(NS(_folded=7)))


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

    def test_f7_a_topic_change_from_the_feed_returns_every_device_to_the_newest(self):
        run = self.boot()
        svc = run.svc
        svc.send({"name": "show_older"}, port.LOCAL_DEVICE)
        self.remote(run, "show_older")
        self.assertEqual(2, len(svc._ends))
        snap = {"board": None, "remaining": None, **(svc._pane or {}), "topics": {"group": "", "topics": [
            {"id": "b", "title": "t", "summary": "", "current": True, "needs_you": False}]}}
        svc._feed, svc._fed_at = NS(snapshot=lambda: snap), ls._NEVER_FED
        svc._poll_feed()
        self.assertEqual(snap, svc._pane)
        self.assertEqual({}, svc._ends)
        self.assertEqual((0, 0), (run.remote_view().folded, svc.view(port.LOCAL_DEVICE).folded))

    def test_f6_host_built_local_faceview_survives_a_page_reset(self):
        run = self.boot()
        svc = run.svc
        svc._publish({"turns": turns(250, "reply")})
        face = window(svc)[0]
        face.setConnection("local", "")
        face.refresh()
        face.showOlder()
        face.refresh()
        self.assertGreater(face.folded, 0)
        face._await_answer = True
        snap = {"board": None, "remaining": None, **(svc._pane or {}), "topics": {"group": "", "topics": [
            {"id": "b", "title": "t", "summary": "", "current": True, "needs_you": False}]}}
        svc._feed, svc._fed_at = NS(snapshot=lambda: snap), ls._NEVER_FED
        svc._poll_feed()  # the production reset: a topic change from the feed
        self.assertEqual({}, svc._ends)
        face.refresh()
        self.assertEqual((0, True), (face.folded, face._await_answer))  # the newer rows are not a new answer
        svc._publish({"turns": turns(251, "reply")})
        face.refresh()
        self.assertFalse(face._await_answer)

    def test_f6_remote_speak_request_checks_the_paged_view(self):
        run = self.boot()
        svc = run.svc
        svc._publish({"turns": turns(250, "reply")})
        self.remote(run, "show_older")
        phone, newest = run.remote_view(), svc.view(None)
        self.assertGreater(phone.folded, 0)
        jarvis = port.WHO["jarvis"]
        paged_only = [r.entry_id for r in phone.rows if r.who == jarvis and r.entry_id not in ids(newest)]
        newest_only = [r.entry_id for r in newest.rows if r.who == jarvis and r.entry_id not in ids(phone)]
        self.assertTrue(paged_only and newest_only)

        def speak(vm, entry):
            command = port.validate({"name": "speak_request", "entry_id": entry}, vm)
            self.assertIs(type(command), port.Command)
            return run.ask(req("POST", "/command", wire.encode_command(command), key=run.key))[1]
        self.assertIn(b"no_engine", speak(phone, paged_only[0]))  # validated against the page: passes to the engine
        body = speak(newest, newest_only[0])
        self.assertNotIn(b"no_engine", body)  # not on this device's page: refused before the engine
        self.assertIn(b"unknown_entry", body)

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
                loop = Harness(self, local=True)  # F12: the loopback server's own key, 401 only for TAIL
                self.assertEqual((401, b""), loop.ask(req("POST", "/command", cmd(name), key=loop.local[1]), TAIL))
                self.assertEqual([], loop.service.commands)  # F7: the TAIL 401 reached no command
                self.assertEqual(200, loop.ask(req("POST", "/command", cmd(name), key=loop.local[1]),
                                               net_server.LOOPBACK)[0])
                self.assertEqual(200, h.ask(req("POST", "/command", cmd(name), key=h.pair()[1]))[0])
                self.assertEqual([name], [c.name for c in h.service.commands])


LOCAL = port.LOCAL_DEVICE


class ShowOlderServiceTests(Case):
    def rig(self, model, speaker=False, inbox=None):
        kw = {}
        if speaker:
            said = []
            kw = dict(speaker=FakeSpeaker(said), said=said, outbox=outbox.Outbox(clock=lambda: 0.0), speak_wait=0.0)
        self._old = set(threading.enumerate())
        svc = self.service(inbox=inbox, **kw)
        svc._publish({"turns": model})
        self.assertIs(type(svc.send({"name": "resize", "size": "large"})), port.Command)
        return svc

    def settle(self):
        for t in threading.enumerate():
            if t.name == "speak-pump" and t not in self._old:
                t.join(5)

    def test_f1_speak_request_is_checked_against_the_requesters_paged_rows(self):
        svc = self.rig(turns(250, "reply"), speaker=True)
        self.addCleanup(self.settle)
        self.assertIs(type(svc.send({"name": "show_older"}, LOCAL)), port.Command)
        paged, newest = ids(svc.view(LOCAL)), ids(svc.view(None))
        self.assertIn("reply:t120", paged)
        self.assertNotIn("reply:t120", newest)
        self.assertIn("reply:t220", newest)
        self.assertNotIn("reply:t220", paged)
        self.assertIs(type(svc.send({"name": "speak_request", "entry_id": "reply:t120"}, LOCAL)), port.Command)
        self.assertIs(type(svc.send({"name": "speak_request", "entry_id": "reply:t220"}, LOCAL)), port.Refusal)
        self.assertEqual([LOCAL], [d for d, _job in svc._speaker.started])

    def test_f5_f8_a_pending_turn_answered_while_paged_keeps_the_anchor(self):
        svc = self.rig(turns(250, "reply", pending=(150,)))
        svc.send({"name": "show_older"}, LOCAL)
        before = ids(svc.view(LOCAL))
        self.assertIn("in:pc:t150", before)
        self.assertNotIn("reply:t150", before)
        svc._publish({"turns": turns(250, "reply")})
        after = svc.view(LOCAL)
        self.assertEqual(before[-1], ids(after)[-1])  # the anchor is the last shown entry, not an index
        self.assertIn("reply:t150", ids(after))
        self.assertEqual((W, 200), (len(after.rows), after.folded))

    def test_f6_f10_a_reader_waits_for_the_writer_and_sees_rows_and_folded_together(self):
        svc = self.rig(turns(250, "reply"))
        svc.send({"name": "show_older"}, LOCAL)
        self.assertGreater(svc.view(LOCAL).folded, 0)
        got = []
        with svc._vlock:
            reader = threading.Thread(target=lambda: got.append(svc.view(LOCAL)))
            reader.start()
            reader.join(0.2)
            waited = reader.is_alive()
            svc._ends.clear()  # the writer: back to newest with a new answer, all under the lock
            svc._model = {"turns": turns(260, "reply")}
            svc._view = svc._present(ls._entries(svc._model, svc._notes))
        reader.join(5)
        self.assertTrue(waited)
        newest = ids(svc._present(ls._entries(svc._model, svc._notes)))
        self.assertEqual((newest, 0), (ids(got[0]), got[0].folded))
        self.assertIn("reply:t259", ids(got[0]))

    def test_f3_forget_waits_for_a_view_read(self):
        svc = self.rig(turns(250, "reply"))
        svc.send({"name": "show_older"}, LOCAL)
        with svc._vlock:  # a view read in progress: forget may not pop the page under it
            worker = threading.Thread(target=svc.forget, args=(LOCAL,))
            worker.start()
            worker.join(0.2)
            waited = worker.is_alive()
            self.assertIn(LOCAL, svc._ends)
        worker.join(5)
        self.assertTrue(waited)
        self.assertNotIn(LOCAL, svc._ends)
        self.assertEqual(0, svc.view(LOCAL).folded)

    def test_f4_show_older_never_raises_the_end(self):
        svc = self.rig(turns(250, "reply"))
        self.assertIs(type(svc.send({"name": "resize", "size": "small"})), port.Command)
        for _ in range(8):
            svc.send({"name": "show_older"}, LOCAL)
        start = ids(svc.view(LOCAL))
        self.assertEqual(port.WINDOW_ROWS["small"], len(start))  # the record start at the small size
        self.assertIs(type(svc.send({"name": "resize", "size": "large"})), port.Command)
        last = ids(svc.view(LOCAL))[-1]
        self.assertEqual(start[-1], last)
        self.assertIs(type(svc.send({"name": "show_older"}, LOCAL)), port.Command)
        self.assertEqual(last, ids(svc.view(LOCAL))[-1])  # older or the same, never newer rows

    def test_f11_a_bad_device_or_field_is_refused_and_reaches_nothing(self):
        rec = RecInbox()
        svc = self.rig(turns(250), inbox=rec)
        for name in NAMES:
            with self.subTest(name=name):
                for bad in ("../x", 7, "a" * 300):
                    result = svc.send({"name": name}, bad)
                    self.assertEqual((port.Refusal, "bad_device"), (type(result), getattr(result, "reason", None)))
                    self.assertLessEqual(set(svc._ends), {LOCAL})  # a refused device never gets a page
                self.assertIs(type(svc.send({"name": name, "x": 1}, LOCAL)), port.Refusal)
                self.assertIs(type(svc.send({"name": name}, LOCAL)), port.Command)
                h = Harness(self)
                body = json.dumps({**json.loads(cmd(name)), "x": 1}).encode()
                self.assertNotEqual(200, h.ask(req("POST", "/command", body, key=h.pair()[1]))[0])
                self.assertEqual([], h.service.commands)
        self.assertEqual([], rec.got)


class ShowOlderFaceTests(Case):
    def rig(self):
        svc = self.service()
        svc._publish({"turns": turns(250, "reply")})
        self.assertIs(type(svc.send({"name": "resize", "size": "large"})), port.Command)
        face = window(svc)[0]
        face.setConnection("local", "")
        face.refresh()
        self.assertEqual("ok", face._link)
        return svc, face

    def shown(self, face):
        return [r["entryId"] for r in face._rows.rows]

    def test_f9_the_real_faceview_pages_and_returns(self):
        svc, face = self.rig()
        self.assertIsNone(face.showOlder())
        face.refresh()
        paged = svc.view(LOCAL)
        self.assertGreater(paged.folded, 0)
        self.assertEqual((ids(paged), paged.folded), (self.shown(face), face.folded))
        self.assertIsNone(face.showNewest())
        face.refresh()
        self.assertEqual((ids(svc.view(None)), 0), (self.shown(face), face.folded))
        face._link = "unreachable"  # the link guard: a dead link sends nothing
        self.assertIsNone(face.showOlder())
        self.assertNotIn(LOCAL, svc._ends)

    def test_f2_paging_does_not_spend_the_await_answer_on_old_rows(self):
        svc, face = self.rig()
        face._await_answer = True
        for slot in (face.showOlder, face.showNewest, face.showOlder):
            slot()
            face.refresh()
            self.assertTrue(face._await_answer)
        face.showNewest()
        face.refresh()
        svc._publish({"turns": turns(251, "reply")})
        face.refresh()
        self.assertFalse(face._await_answer)  # a real new answer still spends it

    def test_f1_a_stale_pull_after_a_page_click_reads_no_old_answer(self):
        svc, face = self.rig()
        face._await_answer = True
        real, stale = svc.view, []
        svc.view = lambda *a, **k: stale.pop() if stale else real(*a, **k)
        for slot in (face.showOlder, face.showNewest):
            stale.append(real(LOCAL))  # the pull cached before the click lands first
            slot()
            face.refresh()
            face.refresh()
            self.assertEqual([], stale)
            self.assertTrue(face._await_answer)
        self.assertEqual(0, face.folded)
        svc._publish({"turns": turns(251, "reply")})
        face.refresh()
        self.assertFalse(face._await_answer)  # a real new answer still spends it

    def test_f2_a_service_reset_of_the_page_reads_no_old_answer(self):
        svc, face = self.rig()
        face.showOlder()
        face.refresh()
        self.assertGreater(face.folded, 0)
        face._await_answer = True
        with svc._vlock:
            svc._ends.clear()  # what a topic change or a feed topic change does to every device
        face.refresh()
        self.assertEqual((0, True), (face.folded, face._await_answer))
        svc._publish({"turns": turns(251, "reply")})
        face.refresh()
        self.assertFalse(face._await_answer)

    def test_f5_faceview_clamps_an_oversize_folded(self):
        svc, face = self.rig()
        real, folded = svc.view, []
        svc.view = lambda *a, **k: fields(real(*a, **k), folded=folded[0])
        for value, want in ((2**31, 0), (2**53, 0), (2**31 - 1, 2**31 - 1)):
            folded[:] = [value]
            face.refresh()
            self.assertEqual(want, face.folded)
