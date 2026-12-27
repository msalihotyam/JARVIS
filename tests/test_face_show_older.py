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


def seeded(faces, n):
    """K69RACE1: the seeded talk log is ready for the K69 sends only once every face shows its newest reply; a
    turn count alone already passes on boot's synthetic model, and a send anchored there is K77-spent unread
    when the worker's seeded model replaces it. Call only while no face awaits a turn (refresh reads nothing)."""
    return all((face.refresh(), f"reply:k69h-{n - 1}" in ids(face._vm))[1] for face in faces)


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
        face._await_turn = "in:pc:t250"
        snap = {"board": None, "remaining": None, **(svc._pane or {}), "topics": {"group": "", "topics": [
            {"id": "b", "title": "t", "summary": "", "current": True, "needs_you": False}]}}
        svc._feed, svc._fed_at = NS(snapshot=lambda: snap), ls._NEVER_FED
        svc._poll_feed()  # the production reset: a topic change from the feed
        self.assertEqual({}, svc._ends)
        face.refresh()
        self.assertEqual((0, "in:pc:t250", ""), (face.folded, face._await_turn, face.answerId))  # the newer rows are not a new answer
        svc._publish({"turns": turns(251, "reply")})
        face.refresh()
        self.assertEqual((None, "reply:t250"), (face._await_turn, face.answerId))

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
        for _ in range(500 // min(STEP, port.WINDOW_ROWS["small"]) + 2):  # LONGFAST1: a small window steps by its rows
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
        face._await_turn = "in:pc:t250"
        for slot in (face.showOlder, face.showNewest, face.showOlder):
            slot()
            face.refresh()
            self.assertEqual(("in:pc:t250", ""), (face._await_turn, face.answerId))
        face.showNewest()
        face.refresh()
        svc._publish({"turns": turns(251, "reply")})
        face.refresh()
        self.assertEqual((None, "reply:t250"), (face._await_turn, face.answerId))  # a real new answer still spends it

    def test_f1_a_stale_pull_after_a_page_click_reads_no_old_answer(self):
        svc, face = self.rig()
        face._await_turn = "in:pc:t250"
        real, stale = svc.view, []
        svc.view = lambda *a, **k: stale.pop() if stale else real(*a, **k)
        for slot in (face.showOlder, face.showNewest):
            stale.append(real(LOCAL))  # the pull cached before the click lands first
            slot()
            face.refresh()
            face.refresh()
            self.assertEqual([], stale)
            self.assertEqual(("in:pc:t250", ""), (face._await_turn, face.answerId))
        self.assertEqual(0, face.folded)
        svc._publish({"turns": turns(251, "reply")})
        face.refresh()
        self.assertEqual((None, "reply:t250"), (face._await_turn, face.answerId))  # a real new answer still spends it

    def test_f2_a_service_reset_of_the_page_reads_no_old_answer(self):
        svc, face = self.rig()
        face.showOlder()
        face.refresh()
        self.assertGreater(face.folded, 0)
        face._await_turn = "in:pc:t250"
        with svc._vlock:
            svc._ends.clear()  # what a topic change or a feed topic change does to every device
        face.refresh()
        self.assertEqual((0, "in:pc:t250", ""), (face.folded, face._await_turn, face.answerId))
        svc._publish({"turns": turns(251, "reply")})
        face.refresh()
        self.assertEqual((None, "reply:t250"), (face._await_turn, face.answerId))

    def test_f5_faceview_clamps_an_oversize_folded(self):
        svc, face = self.rig()
        real, folded = svc.view, []
        svc.view = lambda *a, **k: fields(real(*a, **k), folded=folded[0])
        for value, want in ((2**31, 0), (2**53, 0), (2**31 - 1, 2**31 - 1)):
            folded[:] = [value]
            face.refresh()
            self.assertEqual(want, face.folded)


# ---- FACECILA4D: K72 newer field, K74 turn-keyed auto-read and answer strip, F3 idle clicks (view side) ----
from tests.test_face_speak_bind import Shared as _Shared, Device as _Device, row as _row, drain as _drain, window as _window  # noqa: E402

_SIZE = {"small": 30, "large": 200}
_R1, _R2 = "reply:t-000000001", "reply:t-000000002"


def _reply(n):
    """The reply row bound to this device's n-th turn on the fake (the fake's receipt is in:pc:t-<n>)."""
    return _row("reply:t-%09d" % n)


class _Paged(_Shared):
    """The fake service's page: the newest rows of the window, or rows[lo:hi] once paged, with folded and newer
    around it as the service sends them (K72: newer > 0 means paged)."""

    def __init__(self, rows=(), win="small", **kw):
        super().__init__(rows, **kw)
        self.win, self.page = win, None

    def vm(self, device):
        got = super().vm(device)
        n = len(self.rows)
        lo, hi = (max(0, n - _SIZE[self.win]), n) if self.page is None else self.page
        for name, value in (("rows", tuple(self.rows[lo:hi])), ("window", self.win), ("folded", lo),
                            ("newer", n - hi)):
            object.__setattr__(got, name, value)
        return got


class TurnKeyedReadTests(unittest.TestCase):
    """K74 (CLREV F1, CDX F1 F2 F3): only the reply row bound to the turn this device last sent is read, once."""

    def rig(self, n=0, win="small", mode="sesli"):
        rows = [_row("old-%04d" % i, "Salih" if i % 2 else "JARVIS") for i in range(n)]
        self.shared = _Paged(rows, win, mode=mode)
        self.face, self.factory, self.posted = _window(_Device(self.shared))
        self.pull()

    def pull(self):
        self.face.refresh()
        _drain(self.posted)

    def asked(self):
        return [d["entry_id"] for _, d in self.shared.sent if d.get("name") == "speak_request"]

    def ask(self):
        self.assertIsNone(self.face._send({"name": "send_text", "text": "merhaba"}))

    def test_a1_a_failure_reply_sets_no_refusal(self):
        """CLREV-FACECILA4DFIX F1 (FACECILA4E A1): the awaited row is a failure reply, no JARVIS answer; the automatic
        read skips it silently: no speak_request, no lastRefusal the user never caused, the turn spent."""
        self.rig(0)
        self.ask()
        self.shared.rows.append(_row(_R1, "Sistem"))
        self.pull()
        self.assertEqual(([], "", None, _R1),
                         (self.asked(), self.face.lastRefusal, self.face._await_turn, self.face.answerId))

    def test_a1_a_jarvis_row_marked_failed_is_never_read(self):
        """FACECILA4EC review break 1: a JARVIS row with failed=True is a failure reply too; it is not read."""
        self.rig(0)
        self.ask()
        r = _row(_R1, "JARVIS")
        self.shared.rows.append(type(r)(**{**{s: getattr(r, s) for s in type(r).__slots__}, "failed": True}))
        self.pull()
        self.assertEqual(([], "", None, _R1),
                         (self.asked(), self.face.lastRefusal, self.face._await_turn, self.face.answerId))

    def test_a3_a_hostile_window_never_raises_on_show_older(self):
        """CDX F6 (FACECILA4E A3): a window that is no str (unhashable included) never reaches the WINDOW_ROWS
        lookup; showOlder answers None, it never raises."""
        def check(value):
            self.rig(0)
            real = self.shared.vm
            self.shared.vm = lambda device: (lambda got: (object.__setattr__(got, "window", value), got)[1])(real(device))
            self.pull()
            self.assertIsNone(self.face.showOlder())
        each(self, [[], {}, set(), bytearray(b"small"), ["small"], None] + list(HOSTILE_NUMBERS), check)

    def test_a4_a_non_row_with_the_awaited_id_is_never_read(self):
        """CDX F7 (FACECILA4E A4): only a port.Row binds the awaited turn; a look-alike object with the reply id
        sets no answer and keeps the turn."""
        self.rig(0)
        self.ask()
        vm = self.face._service.view()
        object.__setattr__(vm, "rows", (NS(entry_id=_R1, who="JARVIS", kind="text", text="x"),))
        self.assertIsNone(self.face._auto(vm))
        self.assertEqual(("in:pc:t-000000001", "", []), (self.face._await_turn, self.face.answerId, self.asked()))

    def test_k77_a_reply_pushed_out_of_the_small_window_is_spent_unread(self):
        """K77 (FACECILA4E T5): rule - the awaited reply lands while paged and 31 newer rows follow it before
        showNewest; the small window holds 30 rows, so back at the newest the reply is not shown: no read, no strip
        (answerId stays empty), the turn is spent - more refreshes never read it; the next turn's reply is read."""
        self.rig(40, "small")
        self.ask()
        self.assertIsNone(self.face.showOlder())
        self.shared.page = (0, 30)
        self.pull()
        self.shared.rows += [_reply(1)] + [_row("new-%04d" % i, "Salih" if i % 2 else "JARVIS") for i in range(31)]
        self.pull()  # still paged: nothing is read
        self.shared.page = None
        self.assertIsNone(self.face.showNewest())
        self.pull()
        self.pull()
        self.assertEqual(([], "", None), (self.asked(), self.face.answerId, self.face._await_turn))  # CDX F2
        self.shared.win = "large"  # CDX F1: a wider window shows the old reply again; it is spent, never read
        self.pull()
        self.pull()
        self.assertIn(_R1, ids(self.face._vm))
        self.assertEqual(([], "", None), (self.asked(), self.face.answerId, self.face._await_turn))
        self.ask()
        self.shared.rows.append(_reply(2))
        self.pull()
        self.pull()
        self.assertEqual(([_R2], _R2), (self.asked(), self.face.answerId))

    def test_k77_negative_a_turn_whose_rows_are_shown_stays_armed(self):
        """FACECILA4ECFIX: the row before the turn is pushed out but the turn's input or note row is still on the
        full newest page (the reply is pending): the turn stays armed and its reply is read once it lands."""
        for own in ("in:pc:t-000000001", "note:t-000000001"):
            with self.subTest(own=own):
                self.rig(40, "small")
                self.ask()
                self.shared.rows += [_row(own, "Salih")] + [_row("new-%04d" % i) for i in range(29)]
                self.pull()
                self.assertNotIn("old-0039", ids(self.face._vm))
                self.assertEqual("in:pc:t-000000001", self.face._await_turn)
                self.shared.rows.append(_reply(1))
                self.pull()
                self.assertEqual(([_R1], _R1, None), (self.asked(), self.face.answerId, self.face._await_turn))

    def test_k77_negative_a_window_that_is_not_full_keeps_the_turn(self):
        """FACECILA4ECFIX: rows that leave a window that is not full were not pushed out by newer rows (a reset, a
        cleared log): the turn is kept and a reply that shows up later is read."""
        self.rig(5, "small")
        self.ask()
        del self.shared.rows[:]
        self.shared.rows += [_row("new-%04d" % i) for i in range(29)]
        self.pull()
        self.assertEqual("in:pc:t-000000001", self.face._await_turn)
        self.shared.rows.append(_reply(1))
        self.pull()
        self.assertEqual([_R1], self.asked())

    def test_k77_negative_a_stale_paged_or_hostile_snapshot_never_spends(self):
        """FACECILA4ECFIX: a snapshot with the turn's rows pushed out spends the turn only when it is a fresh newest
        page of a known window: a stale one, a paged one, a non-int newer or an unknown window keeps it, no raise."""
        self.rig(40, "small")
        self.ask()
        self.shared.rows += [_row("new-%04d" % i) for i in range(31)]
        vm = self.face._service.view()
        self.face._auto_stale = vm
        self.assertIsNone(self.face._auto(vm))
        self.face._auto_stale = None
        for name, values in (("newer", (1, True, False, "0", 0.0, None)), ("window", ("tiny", None, [], {}, 30))):
            for value in values:
                bad = self.face._service.view()
                object.__setattr__(bad, name, value)
                self.assertIsNone(self.face._auto(bad))
        self.assertEqual(("in:pc:t-000000001", []), (self.face._await_turn, self.asked()))
        self.assertIsNone(self.face._auto(self.face._service.view()))  # a fresh newest page of the same rows spends
        self.assertEqual((None, [], ""), (self.face._await_turn, self.asked(), self.face.answerId))

    def test_f1_limit_newer_rows_before_the_input_is_logged_spend_the_turn(self):
        """FACECILA4F F1 (K41 decision B, documented limit): a full window of newer rows lands before the input
        row is logged; the anchor is pushed out, which is the spend proof, so the turn is spent - its reply that
        shows up later is shown, not read."""
        self.rig(40, "small")
        self.ask()
        self.shared.rows += [_row("new-%04d" % i) for i in range(31)]
        self.pull()
        self.assertIsNone(self.face._await_turn)
        self.assertIn("Anchor eviction is the spend proof", face_view.FaceView._auto.__doc__)
        self.shared.rows += [_row("in:pc:t-000000001", "Salih"), _reply(1)]
        self.pull()
        self.pull()
        self.assertIn(_R1, ids(self.face._vm))
        self.assertEqual(([], "", None), (self.asked(), self.face.answerId, self.face._await_turn))

    def test_f2_a_turn_with_no_row_before_it_is_spent_once_its_own_row_left(self):
        """FACECILA4F F2: a send from an empty history or from an older page keeps no anchor; once a newest page
        showed the turn's input row, that row leaving a full window is the eviction proof - the reply that fell off
        is spent, a wider window never reads it."""
        for start in ("empty history", "older page"):
            with self.subTest(start=start):
                self.rig(0 if start == "empty history" else 40, "small")
                if start == "older page":
                    self.assertIsNone(self.face.showOlder())
                    self.shared.page = (0, 30)
                    self.pull()
                    self.ask()
                    self.shared.page = None
                    self.assertIsNone(self.face.showNewest())
                else:
                    self.ask()
                self.assertIsNone(self.face._await_anchor)
                self.shared.rows.append(_row("in:pc:t-000000001", "Salih"))
                self.pull()
                self.assertEqual("in:pc:t-000000001", self.face._await_turn)
                self.shared.rows += [_reply(1)] + [_row("new-%04d" % i) for i in range(30)]
                self.pull()
                self.shared.win = "large"
                self.pull()
                self.pull()
                self.assertIn(_R1, ids(self.face._vm))
                self.assertEqual(([], "", None), (self.asked(), self.face.answerId, self.face._await_turn))

    def test_f3_a_newest_snapshot_cached_before_show_older_reads_the_reply_once(self):
        """FACECILA4F F3 (documented): a newest-page snapshot taken before showOlder and delivered after it still
        carries the right reply; it is read once, never twice."""
        self.rig(40, "small")
        self.ask()
        self.shared.rows.append(_reply(1))
        cached = self.shared.vm(None)
        self.assertIsNone(self.face.showOlder())
        self.shared.vm = lambda device: cached
        self.pull()
        self.pull()
        self.assertEqual(([_R1], _R1, None), (self.asked(), self.face.answerId, self.face._await_turn))
        self.assertIn("showOlder", face_view.FaceView._auto.__doc__)

    def test_f4_only_an_exact_int_zero_newer_reads_the_reply(self):
        """FACECILA4F F4: a snapshot that shows the reply but whose newer is no exact int 0 (True, 1.0, 0.0, ...)
        reads nothing and keeps the turn; the fresh newest page then reads it."""
        self.rig(0)
        self.ask()
        self.shared.rows.append(_reply(1))
        self.face._vm = self.face._service.view()  # the service shows the reply, so a read would be accepted

        def check(value):
            bad = self.face._service.view()
            object.__setattr__(bad, "newer", value)
            self.assertIsNone(self.face._auto(bad))
            self.assertEqual(("in:pc:t-000000001", "", []), (self.face._await_turn, self.face.answerId, self.asked()))
        each(self, [True, False, 1.0, 0.0, "0", None] + [v for v in HOSTILE_NUMBERS if not (type(v) is int and v == 0)],
             check)
        self.pull()
        self.assertEqual(([_R1], _R1), (self.asked(), self.face.answerId))

    def test_f5_two_rows_with_the_reply_id_are_never_read(self):
        """FACECILA4F F5: the failed check and port._phone_entry must judge the same row; two rows with the reply id
        (one failed) are no single answer, so nothing is read and the turn is spent."""
        self.rig(0)
        self.ask()
        r = _reply(1)
        bad = type(r)(**{**{s: getattr(r, s) for s in type(r).__slots__}, "failed": True})
        for rows in ((r, bad), (bad, r), (r, r)):
            with self.subTest(rows=[x.failed for x in rows]):
                self.face._await_turn = "in:pc:t-000000001"
                vm = self.face._service.view()
                object.__setattr__(vm, "rows", rows)
                self.assertIsNone(self.face._auto(vm))
                self.assertEqual(([], None), (self.asked(), self.face._await_turn))

    def test_f6_a_reply_id_that_is_no_exact_str_is_never_read(self):
        """FACECILA4F F6: a port.Row whose entry_id is a str subclass equal to the reply id binds no turn; nothing
        is read and the turn is kept."""
        class Odd(str):
            pass
        self.rig(0)
        self.ask()
        r = _reply(1)
        odd = type(r)(**{s: getattr(r, s) for s in type(r).__slots__})
        object.__setattr__(odd, "entry_id", Odd(_R1))
        vm = self.face._service.view()
        object.__setattr__(vm, "rows", (odd,))
        self.assertIsNone(self.face._auto(vm))
        self.assertEqual(("in:pc:t-000000001", "", []), (self.face._await_turn, self.face.answerId, self.asked()))

    def test_f6_older_then_newest_before_a_refresh_sends_both(self):
        """ORCH-FACECILA4DFIX2 F6: showOlder then showNewest before the next refresh: both clicks are sent."""
        self.rig(40)
        self.assertEqual(10, self.face._folded)
        self.assertIsNone(self.face.showOlder())
        self.assertIsNone(self.face.showNewest())
        self.assertEqual([d["name"] for _, d in self.shared.sent], ["show_older", "show_newest"])
        self.assertIsNone(self.face.showNewest())  # the reset is sent: an idle click sends nothing again
        self.assertEqual(2, len(self.shared.sent))

    def test_f6_newest_then_older_before_a_refresh_sends_both(self):
        """ORCH-FACECILA4DFIX2 F6 variant: paged at the record start, showNewest then showOlder before a refresh."""
        self.rig(40)
        self.assertIsNone(self.face.showOlder())
        self.shared.page = (0, 30)  # the record start: a whole window, nothing folded
        self.pull()
        self.assertEqual((0, 10), (self.face._folded, self.face.newer))
        self.assertIsNone(self.face.showNewest())
        self.assertIsNone(self.face.showOlder())
        self.assertEqual([d["name"] for _, d in self.shared.sent], ["show_older", "show_newest", "show_older"])

    def test_a_stale_snapshot_reads_nothing_again(self):
        """CDX F2: a stale snapshot shows an answer already read; it is never read again, the next one once."""
        self.rig(40)
        self.ask()
        self.shared.rows.append(_reply(1))
        self.pull()
        self.assertEqual(self.asked(), [_R1])
        stale = list(self.shared.rows)
        self.ask()
        self.assertEqual(self.face.answerId, "")
        self.shared.page = (0, 20)
        self.pull()
        self.shared.page, self.shared.rows = None, stale  # a cached newest snapshot of before
        self.pull()
        self.shared.rows = stale + [_row("e-late")]
        self.pull()
        self.assertEqual((self.asked(), self.face.answerId), ([_R1], ""))
        self.shared.rows.append(_reply(2))
        self.pull()
        self.pull()
        self.assertEqual((self.asked(), self.face.answerId), ([_R1, _R2], _R2))

    def test_a_reply_landing_while_paged_is_read_once_on_the_newest(self):
        """CDX F3: the reply lands while this device pages; nothing is decided until newer returns to 0."""
        for win in ("small", "large"):
            with self.subTest(win=win):
                self.rig(100, win)
                self.ask()
                self.shared.page = (0, 30)
                self.pull()
                self.shared.rows += [_reply(1), _row("e-after", "Salih")]
                n = len(self.shared.rows)
                self.shared.page = (max(0, n - 1 - _SIZE[win]), n - 1)  # shows the reply, newer == 1
                self.pull()
                self.assertEqual((self.face.newer, self.asked(), self.face.answerId), (1, [], ""))
                self.shared.page = None
                self.pull()
                self.pull()
                self.assertEqual((self.face.newer, self.asked(), self.face.answerId), (0, [_R1], _R1))

    def test_a_failure_reply_reads_nothing_and_spends_the_turn(self):
        self.rig(0)
        self.ask()
        self.shared.rows.append(_row(_R1, "Sistem"))
        self.pull()
        self.shared.rows.append(_row("e-later"))
        self.pull()
        self.assertEqual((self.asked(), self.face.answerId, self.face._await_turn), ([], _R1, None))

    def test_yazili_shows_the_strip_reads_nothing(self):
        self.rig(0, mode="yazili")
        self.ask()
        self.shared.rows.append(_reply(1))
        self.pull()
        self.assertEqual((self.asked(), self.face.answerId), ([], _R1))
        self.ask()
        self.assertEqual(self.face.answerId, "")

    def test_a_new_link_clears_the_answer(self):
        self.rig(0)
        self.ask()
        self.shared.rows.append(_reply(1))
        self.pull()
        self.assertEqual(self.face.answerId, _R1)
        self.face.setConnection("remote", "10.0.0.2")
        self.pull()
        self.assertEqual((self.face.answerId, self.asked()), ("", [_R1]))

    def test_newer_reaches_the_window_clamped(self):
        self.rig(0)
        orig = self.shared.vm
        for raw, want in ((5, 5), (0, 0), (-1, 0), (True, 0), ("3", 0), (None, 0), (2**40, 2**31 - 1)):
            with self.subTest(raw=raw):
                def vm(device, raw=raw):
                    got = orig(device)
                    object.__setattr__(got, "newer", raw)
                    return got
                self.shared.vm = vm
                self.pull()
                self.assertEqual(self.face.newer, want)
        self.shared.vm = orig

    def test_f3_clicks_that_change_nothing_send_nothing(self):
        self.rig(2)  # fewer rows than the window on the newest page: nothing older, nothing newer
        self.ask()
        self.assertEqual((self.face.newer, self.face.folded), (0, 0))
        self.assertIsNone(self.face._page_click("show_newest"))
        self.assertIsNone(self.face._page_click("show_older"))
        self.assertEqual([d["name"] for _, d in self.shared.sent], ["send_text"])
        self.shared.rows.append(_reply(1))
        self.pull()
        self.assertEqual(self.asked(), [_R1])  # the idle clicks spent no state

    def test_f3_clicks_that_page_are_sent(self):
        self.rig(40)
        self.assertEqual((self.face.folded, self.face.newer), (10, 0))
        self.face._page_click("show_older")
        self.shared.page = (0, 10)
        self.pull()
        self.assertEqual(self.face.newer, 30)
        self.face._page_click("show_newest")
        self.assertEqual([d["name"] for _, d in self.shared.sent], ["show_older", "show_newest"])


class NewerServiceTests(Case):
    """FACECILA4D K72: `newer` = rows below this device's window, from the service; F4: no anchor for end 0."""
    rig = ShowOlderServiceTests.rig

    def test_k72_newer_counts_the_rows_below_the_window_at_small_and_large(self):
        for size in ("small", "large"):
            with self.subTest(size=size):
                svc = self.rig(turns(150, "reply"))
                self.assertIs(type(svc.send({"name": "resize", "size": size})), port.Command)
                n, w = len(ls._entries(svc._model, svc._notes)), port.WINDOW_ROWS[size]
                v0 = svc.view(LOCAL)
                self.assertEqual((0, 0, w), (v0.folded, v0.newer, len(v0.rows)))
                self.assertNotIn(b'"newer"', wire.encode_view("b1", 1, v0))  # the newest bytes carry no newer
                end, step = n, min(STEP, w)  # LONGFAST1: a step is what the window shows
                for _ in range(n // step + 2):
                    end = max(w, end - step)
                    self.assertIs(type(svc.send({"name": "show_older"}, LOCAL)), port.Command)
                    v = svc.view(LOCAL)
                    self.assertEqual((max(0, end - w), n - end, n), (v.folded, v.newer, v.folded + len(v.rows) + v.newer))
                    self.assertEqual(n - end, wire.decode_view(wire.encode_view("b1", 1, v))[2].newer)
                self.assertIs(type(svc.send({"name": "show_newest"}, LOCAL)), port.Command)
                self.assertEqual((0, 0), (svc.view(LOCAL).folded, svc.view(LOCAL).newer))
                self.assertEqual(0, svc.view(None).newer)  # another device never sees this page

    def test_f4_no_anchor_for_end_zero_and_no_cycle_at_the_record_start(self):
        svc = self.rig(turns(10, "reply"))
        self.assertEqual(20, len(ls._entries(svc._model, svc._notes)))
        sizes = [s for s in ("ring", "small", "large")
                 if type(svc.send({"name": "resize", "size": s})) is port.Command]
        self.assertTrue({"small", "large"} <= set(sizes))
        if "ring" in sizes:  # LONGFAST1: no row is shown there, a step is one entry, and end 0 is still no anchor
            sizes.remove("ring")
            self.assertIs(type(svc.send({"name": "resize", "size": "ring"})), port.Command)
            held = [e["id"] for e in ls._entries(svc._model, svc._notes)]
            for click in range(1, 23):
                self.assertIs(type(svc.send({"name": "show_older"}, LOCAL)), port.Command)
                self.assertEqual(held[max(1, 20 - click) - 1], svc._ends[LOCAL])
            self.assertIs(type(svc.send({"name": "show_newest"}, LOCAL)), port.Command)
        for size in sizes:
            with self.subTest(size=size):
                self.assertIs(type(svc.send({"name": "resize", "size": size})), port.Command)
                before = ids(svc.view(LOCAL))
                for _ in range(3):
                    self.assertIs(type(svc.send({"name": "show_older"}, LOCAL)), port.Command)
                    self.assertNotIn(LOCAL, svc._ends)  # end 0 or end >= n: never an anchor
                    v = svc.view(LOCAL)
                    self.assertEqual((before, 0, 0), (ids(v), v.folded, v.newer))
        big = self.rig(turns(250, "reply"))
        self.assertIs(type(big.send({"name": "resize", "size": "small"})), port.Command)
        for _ in range(500 // min(STEP, port.WINDOW_ROWS["small"]) + 2):
            big.send({"name": "show_older"}, LOCAL)
        start = big.view(LOCAL)
        self.assertEqual(0, start.folded)
        self.assertGreater(start.newer, 0)
        for _ in range(3):  # the record start: more clicks never wrap back to the newest
            self.assertIs(type(big.send({"name": "show_older"}, LOCAL)), port.Command)
            v = big.view(LOCAL)
            self.assertEqual((ids(start), 0, start.newer), (ids(v), v.folded, v.newer))

    def test_k72_newer_is_a_strict_optional_int_on_the_wire(self):
        vm = ShowOlderUnitTests.vm(self)
        body = wire.encode_view("a" * 16, 7, vm)
        self.assertEqual(FIXTURE, (len(body), hashlib.sha256(body).hexdigest()))
        self.assertEqual(0, wire.decode_view(body)[2].newer)  # absent means newest
        for good in (1, 100, 2**31 - 1):
            self.assertEqual(good, wire.decode_view(wire.encode_view("b1", 1, fields(vm, newer=good)))[2].newer)
        body5 = wire.encode_view("b1", 1, fields(vm, newer=5))
        self.assertRegex(body5, rb'"newer":\s*5')
        for bad in (True, False, 1.5, -1, "1", port.MAX_SIZE + 1):
            with self.subTest(bad=bad):
                self.assertTrue(refused(lambda: wire.encode_view("b1", 1, fields(vm, newer=bad))))
                self.assertTrue(refused(lambda: wire.decode_view(
                    re.sub(rb'"newer":\s*5', b'"newer":' + json.dumps(bad).encode(), body5))))


class TurnKeyedHostTests(HostCase):
    """FACECILA4D K69/K74, ORCH-FACECILA4DFIX2 F2: on the host-built service the local FaceView (port.LOCAL_DEVICE)
    and a remote FaceView over net_server both page with showOlder/showNewest; each reads only its own reply once."""
    boot = ShowOlderHostTests.boot

    def remote_face(self, run, bridge=None):
        """A FaceView over net_client.RemoteService; its requests reach the host's net_server in process."""
        from jarvis.face import net_client
        from tests.test_speak_canary import Bridge
        remote = net_client.RemoteService("100.64.0.1", 8765, key=run.key, opener=bridge or Bridge(
            NS(ask=lambda raw, peer=None: run.ask(raw)), self))
        self.addCleanup(remote.close)
        face = window(remote)[0]
        self.assertTrue(until(lambda: (face.refresh(), face._link == "ok" and face._c.mode == "sesli")[1]))
        return face

    def test_k69_both_slots_on_both_paths_read_only_their_own_reply_once(self):
        from tests.test_speak_canary import Bridge

        # HostCase has view_wait=0. Allow one GET per transition so the poller
        # cannot spin during seeding or contend with command POSTs on Bridge.lock.
        poll = threading.Semaphore(1)  # initial view

        class SteppedBridge(Bridge):
            def open(self, r, timeout=None):
                if r.get_method() == "GET" and r.selector.startswith("/view"):
                    if not poll.acquire(timeout=60):
                        raise TimeoutError("K69 view poll was not released")
                return super().open(r, timeout)

        n = 150
        run = self.boot(n)
        svc = run.svc
        real = svc.view
        svc.view = lambda *a, **k: fields(real(*a, **k), mode="sesli", speech_available=True)
        local = window(svc)[0]
        local.setConnection("local", "")
        local.refresh()
        bridge = SteppedBridge(NS(ask=lambda raw, peer=None: run.ask(raw)), self)
        self.addCleanup(poll.release)  # after RemoteService.close, before Bridge.close
        remote = self.remote_face(run, bridge)
        svc._speaker = FakeSpeaker(svc._said)  # FACECILA4E T2: the host accepts a read, no engine needed
        said = ([], [])
        for i, face in enumerate((local, remote)):  # record each read and what the host answered
            face.speakEntry = lambda eid, i=i, real=face.speakEntry: (said[i].append((eid, real(eid))), said[i][-1][1])[1]
        # FACECILA4EC: the long history goes into the talk log the core reads, so every model the worker
        # publishes carries it (a direct _publish is replaced by the worker's next step); older than any send
        raw = svc._core.p.log._raw
        with svc._writer.lock:  # Core.step must see the whole seed, never a partial turn
            for k in range(n):
                for key, kind in ((f"in:pc:k69h-{k}", "text"), (f"reply:k69h-{k}", "reply")):
                    self.assertEqual("ok", raw.append(key, {"key": key, "kind": kind, "text": f"h{k}", "time": k}))
        svc._wake.set()
        # TURNLANE1FIX2: boot()'s seed already holds n turns (t0..); wait for the worker's log model by id
        self.assertTrue(until(lambda: [t.get("id") for t in svc._model.get("turns", [])[-1:]] == [f"k69h-{n - 1}"]))
        poll.release()
        self.assertTrue(until(lambda: seeded((local, remote), n)))
        for size in ("small", "large"):
            with self.subTest(size=size):
                self.assertIs(type(svc.send({"name": "resize", "size": size})), port.Command)
                poll.release()
                full = port.WINDOW_ROWS[size]
                for face in (local, remote):  # both slots on both paths: a page older, then back to the newest
                    # CDX F3: a click on a snapshot older than the seeded log sends nothing; wait for a full page
                    self.assertTrue(until(lambda f=face: (f.refresh(), getattr(f._vm, "window", None) == size
                                                          and f.newer == 0 and len(f._vm.rows) >= full)[1]))
                    self.assertIsNone(face.showOlder())
                    if face is remote:
                        poll.release()
                    self.assertTrue(until(lambda f=face: (f.refresh(), f.newer > 0)[1]),
                                    (face is local, face._link, face._folded, face.newer))
                    self.assertIsNone(face.showNewest())
                    if face is remote:
                        poll.release()
                    self.assertTrue(until(lambda f=face: (f.refresh(), f.newer == 0)[1]))
                self.assertEqual(([], []), said)  # paging reads nothing
                for face in (local, remote):  # FACECILA4E T2: each device really sends its turn (K74)
                    self.assertIsNone(face._send({"name": "send_text", "text": f"k69 {size}"}))
                sent = [local._await_turn, remote._await_turn]
                self.assertTrue(all(type(t) is str and t.startswith("in:pc:") for t in sent) and sent[0] != sent[1],
                                sent)
                replies = ["reply:" + t[6:] for t in sent]
                for face in (local, remote):  # CDX F6: both replies are on both faces before any read is judged
                    if face is remote:
                        poll.release()  # the local view has confirmed both replies were published
                    self.assertTrue(until(lambda f=face: (f.refresh(), all(r in ids(f._vm) for r in replies))[1]))
                for i, face in enumerate((local, remote)):  # each reads only its own reply, once
                    self.assertTrue(until(lambda f=face, r=replies[i]: (f.refresh(), f.answerId == r)[1]))
                    face.refresh()
                self.assertEqual(([(replies[0], None)], [(replies[1], None)]), said)  # the host accepted each id
                self.assertEqual((None, None), (local._await_turn, remote._await_turn))
                said[0].clear()
                said[1].clear()

    def test_a2_remote_service_an_accepted_page_command_clears_the_stale_snapshot(self):
        """FACECILA4EC-PS F4: the A2 sequence over net_client.RemoteService. The poll is held so the cached
        snapshot keeps the reply on the newest page while the host pages this device: the read is refused and
        the turn kept; an accepted showNewest on the same cached object reads the reply once and spends the turn."""
        from tests.test_speak_canary import Bridge

        class Gate(Bridge):  # holds GET /view while closed; POST /command passes
            def __init__(self, *a):
                super().__init__(*a)
                self.go, self.held = threading.Event(), threading.Event()
                self.go.set()

            def open(self, r, timeout=None):
                if r.get_method() == "GET" and r.selector.startswith("/view") and not self.go.is_set():
                    self.held.set()
                    self.go.wait(60)  # safety bound only; the test opens the gate itself
                return super().open(r, timeout)

        n = 150
        run = self.boot(n)
        svc = run.svc
        real = svc.view
        svc.view = lambda *a, **k: fields(real(*a, **k), mode="sesli", speech_available=True)
        svc._speaker = FakeSpeaker(svc._said)
        raw = svc._core.p.log._raw
        for k in range(n):
            for key, kind in ((f"in:pc:a2r-{k}", "text"), (f"reply:a2r-{k}", "reply")):
                self.assertEqual("ok", raw.append(key, {"key": key, "kind": kind, "text": f"h{k}", "time": k}))
        svc._wake.set()
        gate = Gate(NS(ask=lambda raw, peer=None: run.ask(raw)), self)
        self.addCleanup(gate.go.set)  # runs before gate.close (LIFO): the poll thread is never left held
        face = self.remote_face(run, gate)
        remote = face._service
        full = port.WINDOW_ROWS["large"]
        self.assertTrue(until(lambda: (face.refresh(), getattr(face._vm, "window", None) == "large"
                                       and face.newer == 0 and len(face._vm.rows) >= full)[1]))
        asked = []
        face.speakEntry = lambda eid, real=face.speakEntry: (
            asked.append((eid, real(eid))), asked[-1][1])[1]
        self.assertIsNone(face._send({"name": "send_text", "text": "a2 remote"}))
        turn = face._await_turn
        self.assertTrue(type(turn) is str and turn.startswith("in:pc:"), turn)
        reply = "reply:" + turn[6:]
        # the reply reaches the remote cache; the face is not refreshed, so nothing is read yet
        self.assertTrue(until(lambda: reply in ids(remote.view())))
        gate.go.clear()
        self.assertTrue(until(gate.held.is_set))  # the poll is held: no fetch is in flight, the cache is fixed
        cached = remote.view()
        self.assertEqual((0, True), (cached.newer, reply in ids(cached)))
        self.assertEqual(([], turn), (asked, face._await_turn))
        self.assertIsNone(face.showOlder())  # accepted: the host pages this device
        face.refresh()  # the cached snapshot still shows the reply; the host refuses it: the turn is kept
        self.assertIs(remote.view(), cached)
        self.assertEqual(([(reply, "unknown_entry")], turn, ""),
                         ([(e, getattr(o, "reason", o)) for e, o in asked], face._await_turn, face.answerId))
        face.refresh()  # the same stale object again decides nothing
        self.assertEqual(1, len(asked))
        self.assertIsNone(face.showNewest())  # accepted: the next answer is a new decision on the same object
        face.refresh()
        self.assertIs(remote.view(), cached)
        self.assertEqual(([(reply, "unknown_entry"), (reply, None)], None, reply),
                         ([(e, getattr(o, "reason", o)) for e, o in asked], face._await_turn, face.answerId))
        gate.go.set()  # fresh snapshots arrive: the spent turn is never read again
        self.assertTrue(until(lambda: (face.refresh(), remote.view() is not cached)[1]))
        face.refresh()
        self.assertEqual(2, len(asked))
        self.assertEqual((None, reply, 0), (face._await_turn, face.answerId, face.newer))


class RealPagingTests(Case):
    """ORCH-FACECILA4DFIX2 F3/F4/F7: a FaceView in sesli on the real local service; every read goes through send."""
    rig = ShowOlderServiceTests.rig
    settle = ShowOlderServiceTests.settle

    def open_face(self, svc, stale):
        """The local FaceView; stale holds views a poll cached before a command, one per view call (the service's
        own speak check calls view too); a None entry passes that call to the real view."""
        real_view, real_send, asked = svc.view, svc.send, []
        svc.view = lambda *a, **k: (stale.pop(0) if stale else None) or fields(real_view(*a, **k), mode="sesli",
                                                                               speech_available=True)

        def spy(command, device=""):
            out = real_send(command, device)
            if type(command) is dict and command.get("name") == "speak_request":
                asked.append((command.get("entry_id"), type(out).__name__))
            return out
        svc.send = spy
        face = window(svc)[0]
        face.setConnection("local", "")
        face.refresh()
        self.assertEqual("ok", face._link)
        return face, asked, real_view

    def test_a_page_reset_reads_no_old_answer(self):
        """CLREV F1 / CDX F1 / ORCH-FACECILA4DFIX2 F3: n=40/100/150, small and large: showOlder pages the real
        service until nothing older is left, showNewest resets; no old answer is read, the awaited one once."""
        for n in (40, 100, 150):
            for size in ("small", "large"):
                with self.subTest(n=n, size=size):
                    svc = self.rig(turns(n, "reply"), speaker=True)
                    self.assertIs(type(svc.send({"name": "resize", "size": size})), port.Command)
                    face, asked, _ = self.open_face(svc, [])
                    model = turns(n + 1, "reply")
                    reply = "reply:" + model[-1]["id"]
                    face._await_turn = "in:pc:" + model[-1]["id"]  # this device sent the next turn (K74)
                    newest = ids(face._vm)
                    total, w = len(ls._entries(svc._model, svc._notes)), port.WINDOW_ROWS[size]
                    self.assertIsNone(face.showOlder())  # FACECILA4E T1: the first click really pages
                    face.refresh()
                    if total > w:  # CDX F5: the first step's effect, not only its None return
                        self.assertGreater(face.newer, 0)
                    else:  # every row fits the window: the click is an explicit no-op
                        self.assertEqual((0, newest), (face.newer, ids(face._vm)))
                    clicks = 1
                    while face.newer < max(0, total - w) and clicks < total // min(STEP, w) + 3:  # to the record start
                        self.assertIsNone(face.showOlder())
                        face.refresh()
                        clicks += 1
                    self.assertEqual((ShowOlderHostTests.expected(self, svc, min(total, w)), max(0, total - w)),
                                     (ids(face._vm), face.newer))  # the oldest row ids
                    self.assertIsNone(face.showNewest())
                    face.refresh()
                    self.assertEqual((face.newer, asked, face.answerId, ids(face._vm)), (0, [], "", newest))
                    svc._publish({"turns": model})
                    self.assertTrue(until(lambda f=face, r=reply: (f.refresh(), f.answerId == r)[1]))
                    face.refresh()
                    self.settle()
                    self.assertEqual([(reply, "Command")], asked)

    def test_f4_a_snapshot_older_than_the_page_command_keeps_the_turn(self):
        """ORCH-FACECILA4DFIX2 F4: a view cached just before showOlder holds the awaited reply with newer 0; the
        service refuses the paged-out row, the turn is kept and the reply is read once back at the newest."""
        svc = self.rig(turns(150, "reply"), speaker=True)
        stale = []
        face, asked, real_view = self.open_face(svc, stale)
        model = turns(151, "reply")
        reply, turn = "reply:" + model[-1]["id"], "in:pc:" + model[-1]["id"]
        face._await_turn = turn  # this device sent the last turn (K74)
        svc._publish({"turns": model})
        self.assertTrue(until(lambda: reply in ids(real_view(port.LOCAL_DEVICE))))
        snap = fields(real_view(port.LOCAL_DEVICE), mode="sesli", speech_available=True)
        # the poll caught the reply with newer 0; RemoteService hands the same object to two refreshes (FACECILA4E
        # T3); None lets the service's own speak check see its real, paged view
        stale += [snap, None, snap]
        self.assertEqual(0, stale[0].newer)
        self.assertIsNone(face.showOlder())  # ... just before the click
        face.refresh()  # decides on that snapshot: the service's page lacks the row
        face.refresh()  # the same cached object again asks nothing
        self.assertEqual(([(reply, "Refusal")], []), (asked, stale))
        self.assertEqual((turn, ""), (face._await_turn, face.answerId))
        self.assertTrue(until(lambda: (face.refresh(), face.newer > 0)[1]))
        self.assertEqual(1, len(asked))  # no read while paged
        self.assertIsNone(face.showNewest())
        self.assertTrue(until(lambda: (face.refresh(), face.answerId == reply)[1]))
        face.refresh()
        self.settle()
        self.assertEqual([(reply, "Refusal"), (reply, "Command")], asked)
        self.assertIsNone(face._await_turn)  # CDX F7: the retry spent the turn

    def test_a2_an_accepted_page_command_clears_the_stale_snapshot(self):
        """CDX F5 (FACECILA4E A2): RemoteService keeps one cached view object until its poll replaces it; after a
        refusal marks that object stale, an accepted showNewest clears the mark, so the same object (now the
        newest page again) reads the kept turn once. Emulated on the local service: the identical object is
        handed back as RemoteService.view would."""
        svc = self.rig(turns(150, "reply"), speaker=True)
        stale = []
        face, asked, real_view = self.open_face(svc, stale)
        model = turns(151, "reply")
        reply, turn = "reply:" + model[-1]["id"], "in:pc:" + model[-1]["id"]
        face._await_turn = turn
        svc._publish({"turns": model})
        self.assertTrue(until(lambda: reply in ids(real_view(port.LOCAL_DEVICE))))
        cached = fields(real_view(port.LOCAL_DEVICE), mode="sesli", speech_available=True)
        stale.append(cached)
        self.assertIsNone(face.showOlder())
        face.refresh()  # the paged service refuses: the turn is kept, cached is marked stale
        self.assertEqual(([(reply, "Refusal")], turn), (asked, face._await_turn))
        self.assertIsNone(face.showNewest())  # accepted: the service is back at the newest
        stale.append(cached)  # the poll has not replaced the object yet
        face.refresh()
        self.settle()
        self.assertEqual(([(reply, "Refusal"), (reply, "Command")], None, reply),
                         (asked, face._await_turn, face.answerId))

    def test_f7_the_view_docstring_says_a_device_view_can_wait_for_a_topic_open(self):
        """ORCH-FACECILA4DFIX2 F7 (CDX-FACECILA4CFIX2 F7): _topic_open holds _vlock across focus.apply."""
        self.assertIn("wait for a topic open", " ".join(ls.LocalService.view.__doc__.split()))
