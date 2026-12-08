"""UNKVIS2R2: the "unknown_outcome" job state, written only by startup recovery and shown as
"Sonuç bilinmiyor". Temp dirs and fakes only; no network, model or auth call."""

import inspect
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from jarvis import job_registry as jr
from jarvis import job_sources, talk_tg_out, turn_jobs
from jarvis.face import jobs_view, local_service, net_server, port, service_host, wire
from tests.adversarial import HOSTILE_TEXT
from tests.test_face_net_server import TAIL, DeviceFake, Harness, req
from tests.test_face_service_host import config, fakes

TURN = "in:pc:b1-1"
ROOT = "r1"
TEXT = "Sonuç bilinmiyor"


def hostile():
    return list(HOSTILE_TEXT) + [None, 1, 1.5, b"x", [], {}, object()]


def pane(jobs):
    return jobs_view.build(jr.build_view(list(jobs)))


class Crash:
    """A talk folder left by a crash: an unanswered turn whose root link is durable."""

    def __init__(self, case, state=None):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.state = state or self.dir / "state"
        self.state.mkdir(parents=True, exist_ok=True)
        self.log = local_service.KeyedFile(self.state.parent / local_service.LOG_NAME)
        case.assertEqual(self.log.append(TURN, {"key": TURN, "kind": "text", "text": "selam", "time": 1}), "ok")

    def link(self, root=ROOT):
        assert turn_jobs.FileTurnLinks(self.state).append(TURN, root) is None

    def corrupt_stops(self):
        with open(self.state / jr.STOPS_FILE, "ab") as handle:
            handle.write(b"{garbage\n")

    def recover(self, roots, live=False):
        return turn_jobs.recover_at_start(self.log, NS(put=lambda _item: None), self.state, live, roots=roots)


class StateTests(unittest.TestCase):
    def test_state_is_ended_and_not_stoppable(self):
        self.assertEqual(jr.STATES[-1], jr.UNKNOWN_OUTCOME)
        self.assertIn(jr.UNKNOWN_OUTCOME, jr.ENDED_STATES)
        job = jr.make_unknown_outcome(ROOT, "brain_turn", "Tur b1-1", 5, 6)
        self.assertIs(type(job), jr.Job)
        self.assertEqual((job.state, job.stoppable, job.parent, job.ended), (jr.UNKNOWN_OUTCOME, False, None, 6))
        self.assertIsInstance(jr._job_refusal(jr.Job(ROOT, "brain_turn", "t", jr.UNKNOWN_OUTCOME, None, True, 5, 6)),
                              jr.Refused)

    def test_make_job_refuses_it_typed(self):
        for stoppable in (False, True):
            got = jr.make_job(ROOT, "brain_turn", "t", jr.UNKNOWN_OUTCOME, None, stoppable, 5, 6)
            self.assertEqual(got, jr.Refused("recovery only"))
        for state in ("running", "done", "failed", "stopped"):  # the old states are made exactly as before
            ended = 6 if state in jr.ENDED_STATES else None
            self.assertIs(type(jr.make_job(ROOT, "brain_turn", "t", state, None, False, 5, ended)), jr.Job)

    def test_hostile_inputs_never_raise(self):
        for value in hostile():
            got = jr.make_unknown_outcome(value, value, value, value, value)
            self.assertIn(type(got), (jr.Job, jr.Refused))
            self.assertIn(type(jr.make_job(ROOT, "brain_turn", "t", value, None, False, 5, 6)), (jr.Job, jr.Refused))


class WriterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = job_sources.make(Path(tmp.name), clock=lambda: 1000.0)

    def test_recovered_adds_one_terminal_row(self):
        self.assertEqual(self.src.recovered({TURN: ROOT}), 1)
        (job,) = self.src.jobs()
        self.assertEqual((job.id, job.kind, job.state, job.stoppable, job.ended), (ROOT, "brain_turn", jr.UNKNOWN_OUTCOME,
                                                                                  False, 1_000_000))
        self.assertEqual(self.src.recovered({TURN: ROOT}), 0)  # an id already held is kept
        self.assertEqual(len(self.src.jobs()), 1)

    def test_other_writers_refuse_typed(self):
        self.src.recovered({TURN: ROOT})
        self.assertIsInstance(self.src.stop(ROOT), job_sources.Refused)
        self.src.end(ROOT, True)
        (job,) = self.src.jobs()
        self.assertEqual(job.state, jr.UNKNOWN_OUTCOME)  # end never rewrites an ended row
        made = self.src.begin("brain_turn", "x", stoppable=True)
        self.assertIs(type(made), str)
        running = [j for j in self.src.jobs() if j.id == made][0]
        self.src._set(running, jr.UNKNOWN_OUTCOME, 1)  # _set goes through make_job: refused, row unchanged
        self.assertEqual([j.state for j in self.src.jobs() if j.id == made], ["running"])

    def test_bad_roots_and_clock_are_refused(self):
        self.assertEqual(self.src.recovered(None), job_sources.Refused("bad roots"))
        for value in hostile():
            got = self.src.recovered({value: value, TURN: value} if isinstance(value, str) else value)
            self.assertTrue(type(got) is int or isinstance(got, job_sources.Refused))
            try:
                got = self.src.recovered({TURN: value})
            except TypeError:
                self.fail("raised")
        self.assertTrue(all(j.state == jr.UNKNOWN_OUTCOME for j in self.src.jobs()))
        self.src._now = lambda: None
        self.assertEqual(self.src.recovered({TURN: ROOT}), job_sources.Refused("clock_error"))

    def test_race_two_recoveries_one_row(self):
        gate, got = threading.Barrier(2), []

        def run():
            gate.wait()
            got.append(self.src.recovered({TURN: ROOT}))

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(sorted(got), [0, 1])
        self.assertEqual(len(self.src.jobs()), 1)


class RecoverTests(unittest.TestCase):
    def test_unknown_with_readable_link_gives_the_root(self):
        crash = Crash(self)
        crash.link()
        crash.corrupt_stops()
        roots = {}
        self.assertEqual(crash.recover(roots), [(TURN, turn_jobs.UNKNOWN)])
        self.assertEqual(roots, {TURN: ROOT})
        again = {}
        self.assertEqual(crash.recover(again), [])  # first-wins: a second start writes nothing
        self.assertEqual(again, {})

    def test_rootless_unknown_gets_no_entry(self):
        crash = Crash(self)
        with open(crash.state / turn_jobs.LINKS_FILE, "ab") as handle:
            handle.write(b'{"turn":"in:pc:b1-1","root":\n')  # a torn link: no guessed id
        roots = {}
        self.assertEqual(crash.recover(roots), [(TURN, turn_jobs.UNKNOWN)])
        self.assertEqual(roots, {})

    def test_half_and_stopped_get_no_entry(self):
        crash = Crash(self)
        crash.link()
        roots = {}
        self.assertEqual(crash.recover(roots), [(TURN, turn_jobs.HALF)])
        self.assertEqual(roots, {})
        stopped = Crash(self)
        stopped.link()
        self.assertIsNone(jr.FileStopMarkStore(stopped.state).append(ROOT))
        self.assertEqual(stopped.recover(roots), [(TURN, turn_jobs.STOPPED)])
        self.assertEqual(roots, {})

    def test_no_roots_dict_is_the_old_call(self):
        crash = Crash(self)
        crash.link()
        crash.corrupt_stops()
        self.assertEqual(turn_jobs.recover_at_start(crash.log, NS(put=None), crash.state, False),
                         [(TURN, turn_jobs.UNKNOWN)])
        self.assertIsNone(inspect.signature(turn_jobs.recover_at_start).parameters["roots"].default)

    def test_old_store_loads_unchanged(self):
        crash = Crash(self)
        crash.link()
        self.assertIsNone(jr.FileStopMarkStore(crash.state).append("r2"))
        self.assertEqual(turn_jobs.FileTurnLinks(crash.state).load(), ({TURN: ROOT}, 0))
        self.assertEqual(jr.FileStopMarkStore(crash.state).load_counted()[1], 0)
        self.assertEqual(job_sources.make(crash.state, clock=lambda: 1.0).jobs(), [])  # K41: no data, no row


class ViewTests(unittest.TestCase):
    def test_done_pane_text_and_old_rows_unchanged(self):
        rows = [jr.make_unknown_outcome(ROOT, "brain_turn", "Tur b1-1", 1, 4)]
        rows += [jr.make_job(f"j{n}", "brain_turn", "t", s, None, False, 0, n + 1)
                 for n, s in enumerate(("done", "failed", "stopped"))]
        got = pane(rows)
        self.assertEqual([i["state"] for i in got["done"]], [TEXT, "durduruldu", "başarısız", "bitti"])
        self.assertEqual(got["done"][0]["stoppable"], False)
        self.assertEqual(got["skipped"], 0)

    def test_phone_path_has_no_state_and_sends_nothing(self):
        source = inspect.getsource(talk_tg_out)
        self.assertNotIn("unknown_outcome", source)
        self.assertNotIn(TEXT, source)
        crash = Crash(self)
        crash.link()
        crash.corrupt_stops()
        crash.recover({})
        self.assertEqual(talk_tg_out._replies(crash.log.read()), {})  # no outbound line for the phone


class HostTests(unittest.TestCase):
    """Acceptance 5: crash -> service_host.build/start -> the face row reads "Sonuç bilinmiyor"."""

    def start(self, crashed=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        crash = Crash(self, root / "talk" / "state")
        if crashed:
            crash.link()
            crash.corrupt_stops()
        parts, _state = fakes([])
        host = service_host.build(root, config(), parts)
        host.start()
        self.addCleanup(host.stop, 5)
        return local_service.LocalService._job_pane(NS(_jobs=host._jobs, _stop_reasons={}))

    def test_restart_shows_the_row_locally_and_remotely(self):
        got = self.start()
        self.assertEqual([(i["id"], i["state"], i["stoppable"]) for i in got["done"]], [(ROOT, TEXT, False)])
        view = port.present([], {"ring": "idle"}, None, "yazili", "small", "ok", jobs=got)
        for local in (False, True):  # the remote phone device and port.LOCAL_DEVICE (the local window)
            h = Harness(self, local=local, service=DeviceFake((view,)))
            key, peer = (h.local[1], net_server.LOOPBACK) if local else (h.pair()[1], TAIL)
            status, body = h.ask(req("GET", "/view?since=0", key=key), peer)
            self.assertEqual(status, 200)
            self.assertIn(TEXT, repr(wire.decode_view(body)[2]))

    def test_clean_start_draws_nothing(self):
        got = self.start(crashed=False)
        self.assertEqual((got["running"], got["done"]), ([], []))


if __name__ == "__main__":
    unittest.main()
