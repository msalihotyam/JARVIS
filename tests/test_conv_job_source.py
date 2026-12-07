"""JOBSRCCONV1R: conveyor board slices as jobs on the face host (read-only, not stoppable)."""

import ast
import itertools
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import conv_job_source, conv_jobs, job_registry, job_sources, job_stop
from jarvis.face import local_service as ls
from jarvis.face import net_server, port, service_config, service_host, wire
from jarvis.face.port import Command
from tests.adversarial import HOSTILE_JSON, deep_json, each
from tests.test_conv_jobs import E0, event, lane, raw
from tests.test_face_local_service import until
from tests.test_face_net_server import TAIL, FakeConn, req
from tests.test_face_service_host import Brain, _no_home_dictation, _no_tts

FIXTURES = Path(__file__).resolve().parent / "fixtures"
NOW = 1_800_000_000
LATER = "2026-12-06T09:18:20+03:00"  # T0 + 200 s
BROKEN = (b"", b"\xff{", b"{", b"[]", b"null", deep_json().encode("ascii"), b" " * (conv_jobs.BOARD_CAP + 1),
          raw()[:-1], json.dumps({"lanes": {"id": "S1"}, "events": "x"}).encode("ascii")) + tuple(
    text.encode("utf-8") for text in HOSTILE_JSON)


def conv_ids(jobs):
    return [j.id for j in jobs if j.id.startswith("conv:")]


class SourceCase(unittest.TestCase):
    def make(self, board=None, clock=lambda: E0 + 100):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir=FIXTURES)))  # resolved root: the reader refuses links
        (tmp / "state").mkdir()
        path = tmp / "board.json"
        if board is not None:
            path.write_bytes(board)
        inner = job_sources.make(tmp / "state", clock=clock)
        self.assertIsInstance(inner, job_sources.Sources)
        return conv_job_source.attach(inner, path), path


class SourceTests(SourceCase):
    def test_lane_running_and_events_done_failed_in_ms_not_stoppable(self):
        src, _ = self.make(raw(lanes=[lane("S1")], events=[event("D1", "PASS"), event("F1", "BLOCKED")]))
        self.assertEqual(src.jobs(), [
            job_registry.Job("conv:S1", "conveyor_slice", "Slice one", "running", None, False, E0 * 1000, None),
            job_registry.Job("conv:D1", "conveyor_slice", "D1", "done", None, False, E0 * 1000, E0 * 1000),
            job_registry.Job("conv:F1", "conveyor_slice", "F1", "failed", None, False, E0 * 1000, E0 * 1000)])

    def test_ended_clamped_to_started(self):
        got = conv_job_source._ms(job_registry.Job("conv:S1", "conveyor_slice", "t", "done", None, False, E0, E0 - 5))
        self.assertEqual((got.started, got.ended), (E0 * 1000, E0 * 1000))

    def test_conveyor_done_job_sorts_among_other_jobs_by_time(self):
        src, _ = self.make(raw(events=[event("EARLY"), event("LATE", time=LATER)]))
        other = src.begin("send_to_phone", "notify", stoppable=True)  # host job at E0 + 100 s
        self.assertIsNone(src.end(other, True))
        view = job_registry.build_view(src.jobs())
        self.assertEqual([j.id for j in view.done], ["conv:LATE", other, "conv:EARLY"])

    def test_queue_items_are_not_jobs(self):
        src, _ = self.make(raw(queue=[{"id": "Q1", "title": "Queued"}, lane("Q2")]))
        self.assertEqual(src.jobs(), [])

    def test_vanished_slice_leaves_running_and_finish_event_ends_it(self):
        src, path = self.make(raw(lanes=[lane("S1")]))
        self.assertEqual([(j.id, j.state) for j in src.jobs()], [("conv:S1", "running")])
        path.write_bytes(raw())
        self.assertEqual(src.jobs(), [])
        path.write_bytes(raw(events=[event("S1", "BLOCKED")]))
        self.assertEqual([(j.id, j.state) for j in src.jobs()], [("conv:S1", "failed")])

    def test_ten_thousand_events_stay_bounded(self):
        board = raw(events=[event(f"S{i}") for i in range(10_000)])
        self.assertLess(len(board), conv_jobs.BOARD_CAP)
        src, _ = self.make(board)
        self.assertEqual(len(src.jobs()), conv_jobs.EVENT_LIMIT)
        self.assertEqual(len(job_registry.build_view(src.jobs()).done), conv_jobs.EVENT_LIMIT)

    def test_many_lanes_keep_the_first_16_and_never_refuse_or_crowd_host_jobs(self):
        board = raw(lanes=[lane(f"S{i}") for i in range(7_000)], events=[event("D1")])
        self.assertLess(len(board), conv_jobs.BOARD_CAP)
        src, _ = self.make(board)
        host = src.begin("send_to_phone", "notify", stoppable=True)
        with mock.patch.object(job_registry, "JOB_CAP", 5_000):  # fewer lanes than JOB_CAP fit in a 1 MiB board
            view = job_registry.build_view(src.jobs())
        self.assertIs(type(view), job_registry.View)
        self.assertEqual(set(conv_ids(view.running)), {f"conv:S{i}" for i in range(conv_job_source.RUNNING_LIMIT)})
        self.assertEqual(len(conv_ids(view.running)), 16)
        self.assertEqual(conv_job_source.RUNNING_LIMIT, 16)
        self.assertIn(host, [j.id for j in view.running])
        self.assertEqual([j.id for j in view.done], ["conv:D1"])

    def test_conveyor_rows_only_fill_the_room_host_jobs_leave(self):
        src, _ = self.make(raw(lanes=[lane("S1"), lane("S2")], events=[event("D1")]))
        hosts = [src.begin("send_to_phone", "notify", stoppable=True) for _ in range(2)]
        for cap, want in ((5, 3), (3, 1), (2, 0), (1, 0)):
            with self.subTest(cap=cap), mock.patch.object(job_registry, "JOB_CAP", cap):
                jobs = src.jobs()
                self.assertEqual([j.id for j in jobs][:2], hosts)  # host jobs are never dropped for conveyor rows
                self.assertEqual(conv_ids(jobs), ["conv:S1", "conv:S2", "conv:D1"][:want])

    def test_board_reader_refuses_links_and_odd_files(self):
        good = raw(lanes=[lane("S1")])
        src, path = self.make(good)
        self.assertEqual(conv_ids(src.jobs()), ["conv:S1"])
        os.link(path, path.with_name("twin.json"))  # hardlink: nlink 2
        self.assertEqual(src.jobs(), [])
        path.with_name("twin.json").unlink()
        self.assertEqual(conv_ids(src.jobs()), ["conv:S1"])
        with open(path, "r+b") as stream:  # sparse: no real 1 MiB write
            stream.truncate(conv_jobs.BOARD_CAP + 1)
        self.assertIsNone(conv_job_source._read(path))
        real = path.with_name("real.json")
        real.write_bytes(good)
        path.unlink()
        try:
            os.symlink(real, path)
        except OSError:
            pass  # no symlink privilege: the junction case below still covers reparse points
        else:
            self.assertEqual(src.jobs(), [])
            path.unlink()
        self.assertEqual(src.jobs(), [])  # missing
        _winapi = __import__("_winapi") if os.name == "nt" else None
        if _winapi is not None:
            pano, inner = path.parent / "pano", path.parent / "inner"
            inner.mkdir()
            (inner / "board.json").write_bytes(good)
            _winapi.CreateJunction(str(inner), str(pano))
            self.addCleanup(os.rmdir, pano)
            fresh = conv_job_source.attach(job_sources.make(path.parent / "state", clock=lambda: E0), pano / "board.json")
            self.assertEqual(fresh.jobs(), [])  # reparse point directory
            self.assertEqual(conv_ids(conv_job_source.attach(
                job_sources.make(path.parent / "state", clock=lambda: E0), inner / "board.json").jobs()), ["conv:S1"])

    def test_cache_compares_bytes_not_mtime_or_size(self):
        src, path = self.make(raw(lanes=[lane("S1")]))
        stat = path.stat()
        self.assertEqual(conv_ids(src.jobs()), ["conv:S1"])
        path.write_bytes(raw(lanes=[lane("S2")]))  # same size
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))  # same mtime
        self.assertEqual(path.stat().st_size, stat.st_size)
        self.assertEqual(conv_ids(src.jobs()), ["conv:S2"])
        with mock.patch.object(conv_jobs, "jobs_from_board", wraps=conv_jobs.jobs_from_board) as parse:
            self.assertEqual(conv_ids(src.jobs()), ["conv:S2"])
            self.assertEqual(conv_ids(src.jobs()), ["conv:S2"])
        self.assertEqual(parse.call_count, 0)  # unchanged bytes: parsed once, earlier

    def test_unreadable_board_gives_no_conveyor_jobs_and_never_raises(self):
        src, path = self.make()
        self.assertEqual(src.jobs(), [])  # missing
        def check(board):
            path.write_bytes(board)
            self.assertEqual(conv_ids(src.jobs()), [])
        each(self, BROKEN, check)
        path.unlink()
        path.mkdir()  # a directory in place of the file
        self.assertEqual(src.jobs(), [])

    def test_unreadable_board_keeps_host_jobs(self):
        src, path = self.make(b"\xff{")
        other = src.begin("send_to_phone", "notify", stoppable=True)
        self.assertEqual([j.id for j in src.jobs()], [other])
        with mock.patch.object(conv_job_source.ConvSources, "_conv_jobs", side_effect=RuntimeError("boom")):
            self.assertEqual([j.id for j in src.jobs()], [other])

    def test_stop_conveyor_job_is_not_stoppable_other_ids_reach_the_engine(self):
        src, _ = self.make(raw(lanes=[lane("S1")]))
        want = job_stop.StopResult("conv:S1", "stop_failed", "not_stoppable",
                                   (job_stop.Outcome("conv:S1", "stop_failed", "not_stoppable"),))
        with mock.patch.object(job_sources.Sources, "stop", return_value="engine") as engine:
            self.assertEqual(src.stop("conv:S1"), want)
            self.assertEqual(engine.call_count, 0)
            self.assertEqual(src.stop("send_to_phone:1"), "engine")
            self.assertEqual(src.stop(None), "engine")

    def test_attach_shares_state_and_leaves_non_sources_alone(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        inner = job_sources.make(tmp, clock=lambda: E0)
        outer = conv_job_source.attach(inner, tmp / "board.json")
        job = inner.begin("send_to_phone", "notify", stoppable=True)
        self.assertEqual([j.id for j in outer.jobs()], [job])
        self.assertIsInstance(outer, conv_job_source.ConvSources)
        for other in (None, job_sources.Refused("bad argument"), "x"):
            self.assertIs(conv_job_source.attach(other, tmp), other)
        for not_a_path in (0, 3, None, b"board.json", 1.5):  # an int would be read as a file descriptor
            with self.subTest(board_path=not_a_path):
                self.assertIs(conv_job_source.attach(inner, not_a_path), inner)
        self.assertIsInstance(conv_job_source.attach(inner, str(tmp / "board.json")), conv_job_source.ConvSources)


def imports_source(text):
    """True when the code imports conv_job_source in any form (last dotted part of every imported name)."""
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""] + [a.name for a in node.names]
        else:
            continue
        if any(name.split(".")[-1] == "conv_job_source" for name in names):
            return True
    return False


class StaticTests(unittest.TestCase):
    def test_guard_sees_every_import_form(self):
        for text in ("import jarvis.conv_job_source", "import jarvis.conv_job_source as c",
                     "from jarvis import conv_job_source", "from jarvis import conv_job_source as c",
                     "from jarvis.conv_job_source import attach", "from . import conv_job_source",
                     "from .conv_job_source import attach", "import conv_job_source"):
            with self.subTest(text=text):
                self.assertTrue(imports_source(text))
        for text in ("import jarvis.conv_jobs", "from jarvis import conv_jobs", "x = 'conv_job_source'"):
            with self.subTest(text=text):
                self.assertFalse(imports_source(text))

    def test_only_the_service_host_imports_the_source(self):
        jarvis = Path(conv_job_source.__file__).resolve().parent
        users = {path.relative_to(jarvis).as_posix() for path in jarvis.rglob("*.py")
                 if imports_source(path.read_text(encoding="utf-8"))}
        self.assertEqual(users, {"face/service_host.py"})  # never a Telegram or brain path


class HostCase(unittest.TestCase):
    def start(self, board):
        """The real host (service_host.build) over a temp root with the board; the host clock is frozen."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=FIXTURES)))
        (root / "build" / "pano").mkdir(parents=True)
        path = root / "build" / "pano" / ls.BOARD_NAME
        path.write_bytes(board)
        servers, ticks = [], itertools.repeat(1000.0)  # frozen: the pane feed polls once, then never again

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")

        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": Brain, "clock": lambda: next(ticks), "wall": lambda: NOW,
                 "dictation": _no_home_dictation, "tts": _no_tts, "serve": serve}
        host = service_host.build(root, service_config.ServiceConfig(port=47123), parts)
        self.assertIsNone(host.start(say=lambda _l: None))
        self.addCleanup(host.stop, 5.0)
        registry = host._registry
        key = registry.pair(registry.issue_code(NOW), "phone", NOW).key

        def ask(raw_request):
            conn = FakeConn(raw_request)
            servers[0].handle_connection(conn, TAIL)
            head, _, body = conn.sent.partition(b"\r\n\r\n")
            return int(head.split(b" ")[1]), body

        def remote_view():
            status, body = ask(req("GET", "/view?since=0", key=key))
            self.assertEqual(200, status)
            return wire.decode_view(body)[2]

        svc = host._service._inner
        return NS(svc=svc, ask=ask, key=key, remote_view=remote_view, root=root, path=path,
                  views=lambda: (("remote", remote_view()), ("local", svc.view(port.LOCAL_DEVICE))))

    @staticmethod
    def rows(view, pane):
        return {item["id"]: (item["kind"], item["state"], item["stoppable"])
                for item in view.jobs[pane] if item["id"].startswith("conv:")}

    def shown(self, run, running, done):
        return all(self.rows(v, "running") == running and self.rows(v, "done") == done for _, v in run.views())

    def requests(self, run):
        return list((run.root / "talk" / "state" / "conveyor_requests").glob("*"))


BOARD = raw(lanes=[lane("S1")], events=[event("D1", "PASS"), event("F1", "BLOCKED")],
            queue=[{"id": "Q1", "title": "Queued"}])
LOCAL_STOP = {"name": "stop_job", "job_id": "conv:S1"}  # the local window sends a mapping
RUNNING = {"conv:S1": ("conveyor_slice", "sürüyor", False)}
DONE = {"conv:D1": ("conveyor_slice", "bitti", False), "conv:F1": ("conveyor_slice", "başarısız", False)}


class HostTests(HostCase):
    def test_k69_remote_and_local_views_show_running_and_done_failed_slices(self):
        run = self.start(BOARD)
        self.assertTrue(until(lambda: self.shown(run, RUNNING, DONE)))
        for name, view in run.views():
            with self.subTest(view=name):
                ids = [item["id"] for pane in ("running", "done") for item in view.jobs[pane]]
                self.assertNotIn("conv:Q1", ids)  # queue items are not jobs

    def test_idle_host_shows_board_changes_within_one_worker_wake(self):
        run = self.start(raw(lanes=[lane("S1"), lane("S2")]))
        both = {"conv:S1": RUNNING["conv:S1"], "conv:S2": RUNNING["conv:S1"]}
        self.assertTrue(until(lambda: self.shown(run, both, {})))
        polls = run.svc.feed_counters()["polls"]
        run.path.write_bytes(raw(lanes=[lane("S2")], events=[event("S1", "PASS")]))  # no command, frozen clock
        self.assertTrue(until(lambda: self.shown(run, {"conv:S2": RUNNING["conv:S1"]},
                                                 {"conv:S1": DONE["conv:D1"]})))
        self.assertEqual(run.svc.feed_counters()["polls"], polls)  # a worker wake, not the pane feed: its clock is frozen
        run.path.write_bytes(raw())  # the slice vanishes from the board: its job leaves the list
        self.assertTrue(until(lambda: self.shown(run, {}, {})))

    def test_stop_job_on_a_conveyor_job_is_not_stoppable_and_writes_no_request(self):
        run = self.start(BOARD)
        self.assertTrue(until(lambda: self.shown(run, RUNNING, DONE)))
        command = Command("stop_job", job_id="conv:S1")
        with mock.patch.object(run.svc._requests, "submit", wraps=run.svc._requests.submit) as submit, \
                mock.patch.object(conv_job_source.ConvSources, "stop", wraps=run.svc._jobs.stop) as stop:
            self.assertEqual(run.svc.send(LOCAL_STOP, port.LOCAL_DEVICE), port.Refusal("not_stoppable"))
            _, body = run.ask(req("POST", "/command", wire.encode_command(command), run.key))
            refused, _ = wire.decode_command_response(body)
            self.assertEqual(refused.reason, "not_stoppable")
        self.assertEqual((submit.call_count, stop.call_count, self.requests(run)), (0, 0, []))
        self.assertTrue(self.shown(run, RUNNING, DONE))

    def test_race_concurrent_local_and_remote_stops_write_no_request(self):
        run = self.start(BOARD)
        self.assertTrue(until(lambda: self.shown(run, RUNNING, DONE)))
        command = Command("stop_job", job_id="conv:S1")
        gate, got = threading.Barrier(4), []

        def local():
            gate.wait(5)
            got.append(getattr(run.svc.send(LOCAL_STOP, port.LOCAL_DEVICE), "reason", None))

        def remote():
            gate.wait(5)
            _, body = run.ask(req("POST", "/command", wire.encode_command(command), run.key))
            got.append(getattr(wire.decode_command_response(body)[0], "reason", None))

        with mock.patch.object(run.svc._requests, "submit", wraps=run.svc._requests.submit) as submit:
            threads = [threading.Thread(target=t) for t in (local, local, remote, remote)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertEqual(got, ["not_stoppable"] * 4)
        self.assertEqual((submit.call_count, self.requests(run)), (0, []))

    def test_unreadable_board_gives_no_conveyor_jobs_and_the_service_stays_up(self):
        run = self.start(BOARD)
        for board in (b"\xff{", b" " * (conv_jobs.BOARD_CAP + 1), b"[]", raw(lanes={"id": "S1"})):
            with self.subTest(board=board[:8]):
                self.assertTrue(until(lambda: self.shown(run, RUNNING, DONE)))  # good board: rows shown
                run.path.write_bytes(board)
                self.assertTrue(until(lambda: self.shown(run, {}, {})))  # broken board: rows gone
                run.path.write_bytes(BOARD)  # recovers once the board is good again
        self.assertTrue(until(lambda: self.shown(run, RUNNING, DONE)))
        self.assertEqual(run.svc.counters()["errors"], 0)

    def test_many_lanes_never_push_a_host_job_out_of_either_pane(self):
        run = self.start(raw(lanes=[lane(f"S{i}") for i in range(300)]))
        host = run.svc._jobs.begin("send_to_phone", "notify", stoppable=True)
        first = {f"conv:S{i}": RUNNING["conv:S1"] for i in range(conv_job_source.RUNNING_LIMIT)}

        def ok():
            return all(self.rows(v, "running") == first and host in [i["id"] for i in v.jobs["running"]]
                       for _, v in run.views())
        self.assertTrue(until(ok))


if __name__ == "__main__":
    unittest.main()
