"""HOSTFEED1: the service host builds its service with local_service.default_feed and polls it."""
from __future__ import annotations

import itertools
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis.face import local_service as ls
from jarvis.face import net_server, pane_feed, port, service_config, service_host, wire
from jarvis.face.port import Command
from tests.adversarial import HOSTILE_JSON, HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each
from tests.test_face_local_service import Case, Port, until
from tests.test_face_net_server import TAIL, FakeConn, req
from tests.test_face_service_host import Brain, _no_home_dictation, _no_tts

FIXTURES = Path(__file__).resolve().parent / "fixtures"  # inside tests/: board.read's resolve check sees no 8.3 name
NOW = 1_800_000_000
EMPTY_TOPICS = {"group": "", "topics": []}  # no focus is wired: the topics pane is always this
BOARD = {"v": 1, "updated": "2026-11-27T00:30:01+03:00",
         "conveyor": {"lanes_max": 8, "paused": False, "alive": True},
         "usage": {"pct": 63, "plan_pct": 60.0, "reset_at": "2026-12-03T22:00:00+03:00",
                   "projected_pct_at_reset": 105.5},
         "lanes": [{"id": "A1", "title": "Örnek iş", "activity": "Kontrol"}],
         "queue": [{"title": "Sonraki iş", "id": "S1"}],
         "today": {"finished": 1, "passed": 1}}
REMAINING = {"v": 1, "title": "Kalanlar", "updated": NOW,
             "rows": [{"part": "Beyin", "work": "Kalanlar dosyası", "status": "sürüyor", "tone": "normal"}]}
BROKEN = {"missing": None, "junk": b"\xff{", "truncated": b"{", "deep": deep_json().encode("ascii"),
          "too_big": b" " * (1024 * 1024 + 1)}


def make_root(case, board=BOARD, remaining=REMAINING):
    root = Path(case.enterContext(tempfile.TemporaryDirectory(dir=FIXTURES)))
    pano = root / "build" / "pano"
    pano.mkdir(parents=True)
    if board is not None:
        (pano / ls.BOARD_NAME).write_bytes(board if type(board) is bytes else json.dumps(board).encode("utf-8"))
    if remaining is not None:
        state = root / "talk" / "state"
        state.mkdir(parents=True)
        (state / "remaining.json").write_text(json.dumps(remaining), encoding="utf-8")
    return root


def lane_ids(board):
    return [row.get("id") for row in board.get("lanes", [])], [row.get("id") for row in board.get("queue_rows", [])]


class HostCase(unittest.TestCase):
    def start(self, root):
        """The real host over root, with in-process fakes for the store and the listener only (no feed factory)."""
        servers, lines, ticks = [], [], itertools.count(1000, 10)

        def clock():
            return float(next(ticks))

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")  # in-process: nothing binds

        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": Brain, "clock": clock, "wall": lambda: NOW,
                 "dictation": _no_home_dictation, "tts": _no_tts, "serve": serve}
        host = service_host.build(root, service_config.ServiceConfig(port=47123), parts)
        self.assertIsNone(host.start(say=lines.append))
        self.addCleanup(host.stop, 5.0)
        registry = host._registry
        key = registry.pair(registry.issue_code(NOW), "phone", NOW).key

        def ask(raw):
            conn = FakeConn(raw)
            servers[0].handle_connection(conn, TAIL)
            head, _, body = conn.sent.partition(b"\r\n\r\n")
            return int(head.split(b" ")[1]), body

        def remote_view():
            status, body = ask(req("GET", "/view?since=0", key=key))
            self.assertEqual(200, status)
            return wire.decode_view(body)[2]

        return NS(host=host, svc=host._service._inner, lines=lines, ask=ask, key=key, remote_view=remote_view,
                  clock=clock, root=root)

    def settled(self, run):
        """True once the first poll finished: "polls" counts at poll start, before the snapshot is published."""
        counts = run.svc.feed_counters()
        return counts["changes"] + counts["failures"] >= 1 or counts["polls"] >= 2

    def pano_lines(self, run):
        return [line for line in run.lines if line.startswith("pano:")]


class HostFeedTests(HostCase):
    def test_a1_remote_and_local_views_carry_board_remaining_and_topics(self):
        run = self.start(make_root(self))
        self.assertIs(type(run.svc._feed), pane_feed.Feed)
        self.assertTrue(until(lambda: run.svc.feed_counters()["changes"] >= 1))
        self.assertEqual([], self.pano_lines(run))
        for name, view in (("remote", run.remote_view()), ("local", run.svc.view(port.LOCAL_DEVICE))):
            with self.subTest(view=name):
                self.assertEqual((["A1"], ["S1"]), lane_ids(view.board))
                self.assertEqual(["Beyin"], [row["part"] for row in view.remaining["rows"]])
                self.assertEqual(EMPTY_TOPICS, view.topics)
                self.assertIs(view.topic_switch, False)

    def test_a1_remote_and_local_views_carry_the_remaining_row_ids(self):
        # REMAININGADD1QR2FIX F2: the real host feed attaches proposals.item_id per row; both setups receive it
        run = self.start(make_root(self))
        self.assertTrue(until(lambda: run.svc.feed_counters()["changes"] >= 1))
        expected = tuple(ls.face_proposals.item_id(row) for row in REMAINING["rows"])
        self.assertEqual(1, len(expected))
        for name, view in (("remote", run.remote_view()), ("local", run.svc.view(port.LOCAL_DEVICE))):
            with self.subTest(view=name):
                self.assertEqual(expected, view.remaining_ids)
                self.assertNotIn("ids", view.remaining)  # split off by present, never shown as pane data
                self.assertEqual(REMAINING["rows"], view.remaining["rows"])

    def test_negative_the_host_built_service_polls_its_feed_on_the_host_clock(self):
        run = self.start(make_root(self))
        self.assertTrue(until(lambda: run.svc.feed_counters()["polls"] > 0))
        self.assertIs(run.clock, run.svc._feed_clock)  # the host's injected clock, not a counter the worker also bumps

    def test_a2_a_broken_board_source_never_stops_the_host_and_says_nothing(self):
        for name, raw in BROKEN.items():
            with self.subTest(source=name):
                run = self.start(make_root(self, board=raw))
                self.assertTrue(until(lambda: self.settled(run)))
                self.assertEqual([], self.pano_lines(run))
                view = run.remote_view()
                self.assertEqual(["Beyin"], [row["part"] for row in view.remaining["rows"]])  # the poll published
                self.assertEqual(([], []), lane_ids(view.board))
                run.host.stop(5.0)

    def test_a2_a_directory_in_place_of_the_board_file_shows_no_board(self):
        root = make_root(self, board=None)
        (root / "build" / "pano" / ls.BOARD_NAME).mkdir()
        run = self.start(root)
        self.assertTrue(until(lambda: self.settled(run)))
        view = run.svc.view(port.LOCAL_DEVICE)
        self.assertEqual(["Beyin"], [row["part"] for row in view.remaining["rows"]])  # the poll published
        self.assertEqual(([], []), lane_ids(view.board))
        self.assertEqual([], self.pano_lines(run))

    def test_a2_no_feed_says_exactly_one_pano_line_and_the_service_still_starts(self):
        cases = {"refused": mock.patch.object(ls.pane_feed, "make", return_value=pane_feed.Refused("argument")),
                 "make_raises": mock.patch.object(ls.pane_feed, "make", side_effect=RuntimeError("x")),
                 "loader_raises": mock.patch.object(ls.board_src, "loader", side_effect=OSError("x"))}
        for name, patch in cases.items():
            with self.subTest(case=name):
                with patch:
                    run = self.start(make_root(self))
                self.assertEqual(["pano: unavailable"], self.pano_lines(run))
                self.assertIsNone(run.svc._feed)
                self.assertEqual({}, run.remote_view().board)
                self.assertEqual({"polls": 0, "changes": 0, "failures": 0}, run.svc.feed_counters())
                run.host.stop(5.0)

    def test_a4_one_remote_conveyor_control_reaches_the_writer_once(self):
        run = self.start(make_root(self))
        self.assertTrue(until(lambda: run.svc.feed_counters()["changes"] >= 1))
        with mock.patch.object(run.svc._requests, "submit", wraps=run.svc._requests.submit) as submit:
            click = wire.encode_command(Command("conveyor_control", action="hold_slice", slice="S1", n=0))
            status, body = run.ask(req("POST", "/command", click, run.key))
        self.assertEqual((200, (None, None)), (status, wire.decode_command_response(body)))
        self.assertEqual(1, submit.call_count)
        self.assertEqual(1, len(list((run.root / "talk" / "state" / "conveyor_requests").glob("*.json"))))
        self.assertEqual(["S1"], [r["slice"] for r in run.remote_view().conveyor_requests])

    def test_ck10_local_and_remote_views_read_together_while_the_feed_polls(self):
        run = self.start(make_root(self))
        self.assertTrue(until(lambda: run.svc.feed_counters()["changes"] >= 1))
        seen, problems = [], []

        def read(get):
            try:
                for _ in range(20):
                    seen.append(lane_ids(get().board))
            except Exception as exc:  # reported below, never swallowed
                problems.append(repr(exc))

        workers = [threading.Thread(target=read, args=(get,)) for get in
                   (run.remote_view, lambda: run.svc.view(port.LOCAL_DEVICE)) * 2]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(30)
        self.assertEqual([], problems)
        self.assertEqual([(["A1"], ["S1"])] * 80, seen)


class DefaultFeedTests(Case):
    def root(self, board=BOARD):
        return make_root(self, board=board)

    def test_a3_default_builds_the_same_feed_through_default_feed(self):
        root = self.root()
        with mock.patch.object(ls, "default_feed", wraps=ls.default_feed) as built:
            svc = self.default(root, Port())
        self.assertIs(type(svc), ls.LocalService)
        self.assertEqual(1, built.call_count)
        self.assertEqual(root, built.call_args.args[0])
        self.assertIs(type(svc._feed), pane_feed.Feed)
        self.assertTrue(until(lambda: svc.feed_counters()["changes"] >= 1))
        pano = root / "build" / "pano"
        before = pane_feed.make(ls.board_src.loader(pano / ls.BOARD_NAME, ls._no_time, pano_dir=pano),
                                ls.talk_topics_src.loader(ls._NoFocus()), root / "talk" / "state", lambda: 0.0,
                                item_id=ls.face_proposals.item_id)  # REMAININGADD1QR2FIX F1: rows carry their ids
        self.assertEqual(before.snapshot(), svc._feed.snapshot())  # the pre-HOSTFEED1 construction, inlined
        self.assertEqual((["A1"], ["S1"]), lane_ids(svc.view().board))

    def test_default_feed_builds_without_reading_and_never_raises(self):
        root = self.root()
        with mock.patch.object(ls.board_src.board, "read") as read:
            feed = ls.default_feed(root, lambda: 0.0)
        self.assertIs(type(feed), pane_feed.Feed)
        self.assertEqual(0, read.call_count)
        for bad in (None, 7, object(), "\x00"):
            with self.subTest(root=repr(bad)):
                self.assertIn(type(ls.default_feed(bad, lambda: 0.0)), (pane_feed.Feed, type(None)))
        self.assertIsNone(ls.default_feed(root, None))  # a non-callable clock: make refuses, no feed

    def test_default_feed_hostile_roots_build_or_refuse_without_raising(self):
        base = self.root(board=None)
        # Built only, never snapshotted: a UNC or absolute part must not be read.
        each(self, HOSTILE_PATH_PARTS, lambda part: self.assertIn(
            type(ls.default_feed(base / part, lambda: 0.0)), (pane_feed.Feed, type(None))))

    def test_default_feed_hostile_board_bytes_show_no_board(self):
        root = self.root(board=None)
        path = root / "build" / "pano" / ls.BOARD_NAME

        def check(raw):
            path.write_bytes(raw)
            feed = ls.default_feed(root, lambda: 0.0)
            self.assertIs(type(feed), pane_feed.Feed)
            self.assertEqual(([], []), lane_ids(feed.snapshot()["board"]))

        each(self, [text.encode("utf-8", "surrogatepass") for text in HOSTILE_TEXT + HOSTILE_JSON], check)
