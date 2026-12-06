"""FACEJOBS1D: the spec's negative tests for Durdur (stop_job) across both windows and the wire."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import job_sources
from jarvis import job_stop as js
from jarvis.face import port, wire
from jarvis.face.local_service import Inbox, KeyedFile, LocalService
from jarvis.face.port import Command, Refusal
from tests.adversarial import HOSTILE_TEXT, each
from tests.test_face_local_service import Brain, Tick, until
from tests.test_face_net_server import VIEW, Harness, cmd, req
from tests.test_job_stop import FakeStore

JARVIS = Path(job_sources.__file__).parent


class Spy:
    """The real StopEngine, counting stop() calls and keeping each result object."""

    def __init__(self, engine):
        self._engine, self.calls, self.results, self._lock = engine, 0, [], threading.Lock()

    def __getattr__(self, name):
        return getattr(self._engine, name)

    def stop(self, job_id):
        with self._lock:
            self.calls += 1
        result = self._engine.stop(job_id)
        with self._lock:
            self.results.append(result)
        return result


class Case(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.spy = Spy(js.make_engine(self.store, 5.0, clock=lambda: 1.0))  # a fixed clock never times out
        self.sources = job_sources.Sources(self.spy, lambda: 1000.0)
        self.gate, self.entered, self.stopped = threading.Event(), threading.Event(), []
        self.addCleanup(self.gate.set)
        self.assertIsNone(self.sources.register("speech", self.stopper))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.svc = LocalService(Inbox(), KeyedFile(Path(tmp.name) / "log.jsonl"), Brain(), Tick(), jobs=self.sources)
        self.addCleanup(self.svc.stop)

    def stopper(self, *_a, **_k):
        self.stopped.append(1)
        self.entered.set()
        self.gate.wait(30)  # bounded: a broken test fails, never hangs
        return js.CONFIRMED

    def begin(self):
        job_id = self.sources.begin("speech", "t", stoppable=True)
        self.assertIsInstance(job_id, str)
        return job_id

    def rebuild(self):
        self.assertIsInstance(self.svc.send({"name": "resize", "size": "small"}), Command)

    def ids(self, part):
        return [i["id"] for i in (self.svc.view().jobs or {}).get(part, ())]

    def stop(self, job_id):
        return self.svc.send({"name": "stop_job", "job_id": job_id})


class JobStopRaceTests(Case):
    def test_two_windows_at_once_make_one_mark_and_get_the_same_result(self):
        job_id = self.begin()
        self.rebuild()
        self.assertIn(job_id, self.ids("running"))
        waits, lock = [], threading.Lock()

        class Done(threading.Event):
            def wait(self, timeout=None):
                with lock:
                    waits.append(1)
                return super().wait(timeout)

        class Flight(js._Flight):
            def __init__(self):
                super().__init__()
                self.done = Done()

        got = [None, None]

        def window(i):
            got[i] = self.stop(job_id)

        with mock.patch.object(js, "_Flight", Flight):
            threads = [threading.Thread(target=window, args=(i,)) for i in (0, 1)]
            for t in threads:
                t.start()
            self.assertTrue(until(lambda: self.entered.is_set() and len(waits) == 1))  # one owner, one joiner
            self.gate.set()
            for t in threads:
                t.join(30)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertIsInstance(got[0], Command)
        self.assertEqual(got[0], got[1])
        self.assertEqual(self.spy.calls, 2)
        self.assertIs(self.spy.results[0], self.spy.results[1])
        self.assertEqual(self.store.marks, [job_id])
        self.assertEqual(self.stopped, [1])
        self.assertNotIn(job_id, self.ids("running"))
        self.assertIn(job_id, self.ids("done"))

    def test_a_stop_after_the_race_is_a_no_op(self):
        self.gate.set()
        job_id = self.begin()
        self.rebuild()
        self.assertIsInstance(self.stop(job_id), Command)
        self.assertIsInstance(self.stop(job_id), Command)
        self.assertEqual(self.store.marks, [job_id])
        self.assertEqual(self.stopped, [1])
        self.assertEqual(self.spy.calls, 1)


class JobStopRefusalTests(Case):
    def test_a_finished_job_is_a_no_op(self):
        job_id = self.begin()
        self.sources.end(job_id, True)
        self.rebuild()
        self.assertIn(job_id, self.ids("done"))
        got = self.stop(job_id)
        self.assertIsInstance(got, Command)
        self.assertEqual(got.job_id, job_id)
        self.assertEqual((self.store.marks, self.stopped, self.spy.calls), ([], [], 0))

    def test_an_id_the_view_does_not_show_is_unknown_job(self):
        self.rebuild()
        self.assertEqual(self.stop("speech-0000000000000000"), Refusal("unknown_job"))
        late = self.begin()  # started after the last rebuild: not in the current view
        self.assertEqual(self.stop(late), Refusal("unknown_job"))
        self.assertEqual((self.store.marks, self.stopped, self.spy.calls), ([], [], 0))

    def test_a_bad_id_is_refused_by_port_validation_before_the_engine(self):
        self.rebuild()
        each(self, list(HOSTILE_TEXT) + ["a" * 65, "_x", "", ".x", 5, None, True, ["x"]],
             lambda bad: self.assertIs(type(self.stop(bad)), Refusal))
        for bad in ("a" * 65, "_x", "", "a b"):
            self.assertEqual(port.validate({"name": "stop_job", "job_id": bad}, VIEW),
                             Refusal("job id must follow the job id rule"))
        self.assertEqual((self.store.marks, self.stopped, self.spy.calls), ([], [], 0))

    def test_no_source_is_not_available(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        svc = LocalService(Inbox(), KeyedFile(Path(tmp.name) / "log.jsonl"), Brain(), Tick())
        self.addCleanup(svc.stop)
        self.assertEqual(svc.send({"name": "stop_job", "job_id": "speech-1"}), Refusal("not_available"))

    def test_an_extra_wire_body_field_is_refused(self):
        good = json.loads(cmd("stop_job", job_id="speech-1"))
        extra_top = dict(good, extra=1)
        extra_field = dict(good, fields=dict(good["fields"], extra="x"))
        h = Harness(self)
        _device, key = h.pair()
        for body in (extra_top, extra_field):
            raw = json.dumps(body).encode()
            with self.assertRaises(wire.WireError):
                wire.decode_command(raw)
            self.assertEqual(h.ask(req("POST", "/command", raw, key=key))[0], 400)
        self.assertEqual(h.service.commands, [])
        self.assertEqual(h.ask(req("POST", "/command", cmd("stop_job", job_id="speech-1"), key=key))[0], 200)
        self.assertEqual(len(h.service.commands), 1)  # the same route takes the exact body

    def test_an_unpaired_device_gets_401(self):
        h = Harness(self)
        _device, key = h.pair()
        body = cmd("stop_job", job_id="speech-1")
        for i, k in enumerate((None, "0" * len(key), key[::-1])):
            self.assertEqual(h.ask(req("POST", "/command", body, key=k), f"100.64.3.{i}"), (401, b""), i)
        self.assertEqual(h.service.commands, [])


class JobStopBoundaryTests(unittest.TestCase):
    def test_telegram_and_brain_modules_never_reference_job_stop(self):
        prefixes = ("telegram", "talk" + "_tg", "brain")
        files = sorted(p for p in JARVIS.glob("*.py") if p.stem.startswith(prefixes))
        stems = {p.stem for p in files}
        self.assertIn("brain" + "_fs", stems)  # built indirectly (CK08)
        self.assertIn("talk" + "_tg_in", stems)
        self.assertIn("telegram_client", stems)
        for path in files:
            source = path.read_text(encoding="utf-8")
            for name in ("stop" + "_job", "job" + "_stop"):
                self.assertNotIn(name, source, path.name)

    def test_the_default_view_bytes_are_unchanged(self):
        plain = port.present([], {"ring": "idle"}, None, "yazili", "small", "ok")
        none = port.present([], {"ring": "idle"}, None, "yazili", "small", "ok", jobs=None)
        out = wire.encode_view("b", 1, none)
        self.assertEqual(out, wire.encode_view("b", 1, plain))
        self.assertNotIn(b'"jobs"', out)
        self.assertEqual(wire.encode_view(*wire.decode_view(out)), out)


if __name__ == "__main__":
    unittest.main()


class StaleStopReasonTests(Case):  # SPEAKPOL1: a full reason map of gone jobs never hides a new stop reason
    def stopper(self, *_a, **_k):
        self.stopped.append(1)
        return "nope"  # an unknown answer: stop_failed/unknown_answer

    def test_stale_reasons_are_pruned_against_the_snapshot(self):  # negative 5
        from jarvis.face import local_service
        stale = [f"speech-{i:016x}" for i in range(local_service._REASONS_CAP)]
        self.svc._stop_reasons.update(dict.fromkeys(stale, "timeout"))
        job_id = self.begin()
        self.rebuild()  # the build prunes every id the snapshot no longer has
        self.assertEqual(self.svc._stop_reasons, {})
        self.assertIsInstance(self.stop(job_id), Command)
        self.assertEqual(self.stopped, [1])
        self.assertEqual(self.svc._stop_reasons, {job_id: "unknown_answer"})
        items = [i for part in self.svc.view().jobs.values() if type(part) is list for i in part if i["id"] == job_id]
        self.assertEqual([i.get("reason") for i in items], ["unknown_answer"])  # the new reason is shown
