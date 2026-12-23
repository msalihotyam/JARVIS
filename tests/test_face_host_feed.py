"""HOSTFEED1: the service host builds its service with local_service.default_feed and polls it."""
from __future__ import annotations

import inspect
import itertools
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import talk_topics, talk_topics_src
from jarvis.brain_port import BrainPort
from jarvis.face import local_service as ls
from jarvis.face import net_server, pane_feed, port, service_config, service_host, wire
from jarvis.face.port import Command, Refusal
from jarvis.talk_focus import Focus
from tests.adversarial import HOSTILE_JSON, HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each
from tests.test_face_local_service import Case, Port, Tick, until
from tests.test_face_net_server import TAIL, FakeConn, req
from tests.test_face_service_host import Brain, _no_home_dictation, _no_tts

FIXTURES = Path(__file__).resolve().parent / "fixtures"  # inside tests/: board.read's resolve check sees no 8.3 name
NOW = 1_800_000_000
FIRST_TOPICS = {"group": "", "topics": [  # TOPICWIRE1: a host over a new root starts with the one topic Genel
    {"id": talk_topics_src._topic_id("Genel"), "title": "Genel", "summary": "", "current": True,
     "needs_you": False}]}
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
    def start(self, root, brain=Brain):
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
        parts = {"store": lambda: store, "brain": brain, "clock": clock, "wall": lambda: NOW,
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
                self.assertEqual(FIRST_TOPICS, view.topics)
                self.assertIs(view.topic_switch, True)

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


class AskLog:
    """A real BrainPort over a fake runner: what each turn resumed and was told; a question with "bekle" waits."""

    def __init__(self):
        self.calls, self.gate, self.fail = [], threading.Event(), ""  # calls: (resumed session or "", stdin)

        def argv_for(session, *_):
            return "brain", session or ""

        argv_for.resumes = True
        self.port = BrainPort(self._run, argv_for, object(), {}, Tick().now, 30.0, 1000)

    def _run(self, argv, stdin, timeout):
        said = stdin.decode("utf-8")
        self.calls.append((argv[1], said))
        n = len(self.calls)
        if "bekle" in said.rsplit("\n", 2)[-2 if said.endswith("\n") else -1]:
            self.gate.wait(20)
        if self.fail and self.fail in said:
            return 1, b"", "s-%d" % n, False
        return 0, ("cevap%d" % n).encode(), "s-%d" % n, False


class TopicWireCase(HostCase):
    """TOPICWIRE1 / CK13: the host service_host.build makes, over a new temp root."""

    def topic_run(self, root=None):
        log = AskLog()
        run = self.start(root or make_root(self), lambda: log.port)
        self.addCleanup(log.gate.set)
        run.calls, run.log, run.store = log.calls, log, run.svc._focus
        return run

    def add_topics(self, run, *titles):
        for title in titles:
            self.assertIs(type(run.store.open(title)), Focus)
        self.assertIs(type(run.store.open("Genel")), Focus)
        self.assertTrue(until(lambda: self.titles(run) == {"Genel", *titles} and self.current(run) == "Genel"))

    def titles(self, run):
        return {t["title"] for t in run.svc.view(port.LOCAL_DEVICE).topics["topics"]}

    def current(self, run):
        return [t["title"] for t in run.svc.view(port.LOCAL_DEVICE).topics["topics"] if t["current"]][0]

    def do(self, run, side, name, **fields):
        if side == "remote":
            self.assertIsNone(self.remote(run, name, **fields))
        else:
            self.assertIs(type(run.svc.send({"name": name, **fields}, port.LOCAL_DEVICE)), Command)

    def remote(self, run, name, **fields):
        """The refusal a remote window gets for one command, None when it was taken."""
        status, body = run.ask(req("POST", "/command", wire.encode_command(Command(name, **fields)), run.key))
        self.assertEqual(200, status)
        return wire.decode_command_response(body, send_text=name == "send_text")[0]

    def switch(self, run, title, side="local"):
        if side == "remote":  # by voice; topic_open from there has its own tests below
            self.do(run, side, "send_text", text="yeni konu")
            self.do(run, side, "send_text", text=title)
        else:
            self.do(run, side, "topic_open", topic_id=talk_topics_src._topic_id(title))
        self.assertEqual(title, run.store.focus.topic)

    def say(self, run, question, side="local", wait=True):
        """Ask one question; returns (resumed session, what the brain was told)."""
        before = self.replies(run)
        self.do(run, side, "send_text", text=question)
        if wait:
            self.answered(run, before + 1)
            return run.calls[-1]
        return None

    def replies(self, run):
        return sum(1 for key in list(run.svc._core.lines) if key.startswith("reply:"))

    def answered(self, run, count):  # turns, not calls: a resumed turn that fails is asked once more
        self.assertTrue(until(lambda: self.replies(run) >= count), "%d of %d" % (self.replies(run), count))

    def entry(self, run, question):
        return next(line.key for line in list(run.svc._core.lines.values())
                    if line.key.startswith("in:pc:") and line.text == question)


class TopicWireTests(TopicWireCase):
    def test_other_topics_turns_never_reach_the_packet(self):
        for side in ("local", "remote"):
            with self.subTest(side=side):
                run = self.topic_run()
                self.add_topics(run, "Araba")
                self.say(run, "birinci soru", side)
                self.switch(run, "Araba", side)
                _session, said = self.say(run, "ikinci soru", side)
                self.assertNotIn("birinci soru", said)
                self.assertNotIn("cevap1", said)
                self.switch(run, "Genel", side)
                _session, said = self.say(run, "son soru", side)
                self.assertIn("birinci soru", said)  # its own topic's turn still rides along
                self.assertIn("cevap1", said)
                self.assertNotIn("ikinci soru", said)
                self.assertNotIn("cevap2", said)

    def test_switch_during_running_turn_keeps_that_turns_topic(self):
        run = self.topic_run()
        self.add_topics(run, "Araba")
        self.say(run, "birinci bekle", wait=False)
        self.assertTrue(until(lambda: len(run.calls) == 1))
        self.say(run, "sirada bir", wait=False)  # waits behind the running turn, asked in Genel
        self.switch(run, "Araba")
        self.say(run, "sirada iki", wait=False)  # asked in Araba
        run.log.gate.set()
        self.answered(run, 3)
        self.assertEqual(["Genel", "Genel", "Araba"], [run.store.topic_of(self.entry(run, q)) for q in (
            "birinci bekle", "sirada bir", "sirada iki")])
        (_, _), (second, told), (third, other) = run.calls
        self.assertEqual("", second)  # the switch dropped the session of the turn that was running
        self.assertIn("birinci bekle", told)
        self.assertEqual("", third)  # never s-2: that session belongs to a Genel turn that ran after the switch
        self.assertNotIn("birinci bekle", other)
        self.assertNotIn("sirada bir", other)

    def test_store_failure_keeps_chat_working(self):
        root = make_root(self)
        (root / "talk" / "state" / "topics.json").mkdir(parents=True)  # the file cannot be read
        run = self.topic_run(root)
        self.assertEqual(1, run.lines.count("konular: unavailable"))
        self.assertTrue(until(lambda: run.svc.feed_counters()["changes"] >= 1))
        for side, view in (("remote", run.remote_view()), ("local", run.svc.view(port.LOCAL_DEVICE))):
            self.assertEqual([], (view.topics or {}).get("topics", []))
            session, told = self.say(run, "soru " + side, side)
            self.assertEqual("", session)  # topic unknown: answered, without earlier turns
            self.assertIn("soru " + side, told)
        self.assertNotIn("soru remote", told)

    def test_a_refused_store_leaves_one_conversation(self):
        with mock.patch.object(talk_topics, "open_store", return_value=talk_topics.Refused("bad_path")):
            run = self.topic_run()
        self.assertEqual(1, run.lines.count("konular: unavailable"))
        self.assertIsNone(run.store)
        self.assertTrue(until(lambda: run.svc.feed_counters()["changes"] >= 1))
        for side, view in (("remote", run.remote_view()), ("local", run.svc.view(port.LOCAL_DEVICE))):
            self.assertIs(view.topic_switch, False)
            self.assertEqual([], (view.topics or {}).get("topics", []))
            self.assertIn("soru " + side, self.say(run, "soru " + side, side)[1])
        self.assertEqual("s-1", run.calls[1][0])  # one conversation, as before the store
        self.assertEqual([], self.pano_lines(run))

    def test_a_store_that_raises_or_refuses_later_keeps_chat_working(self):
        for name, broken in (("bind raises", {"bind": mock.Mock(side_effect=OSError("disk"))}),
                             ("bind refuses", {"bind": mock.Mock(return_value=talk_topics.Refused("full"))}),
                             ("read raises", {"topic_of": mock.Mock(side_effect=OSError("disk"))}),
                             ("read answers no title", {"topic_of": mock.Mock(return_value=7)})):
            with self.subTest(name), mock.patch.multiple(talk_topics._TopicStore, **broken):
                run = self.topic_run()
                first, second = self.say(run, "gizli bir"), self.say(run, "gizli iki")
                self.assertEqual(("", ""), (first[0], second[0]))  # unknown topic: nothing is resumed
                self.assertNotIn("gizli bir", second[1])  # and no other unknown turn is told

    def test_host_tests_use_temp_store_path(self):
        root, seen, real = make_root(self), [], talk_topics.open_store
        with mock.patch.object(talk_topics, "open_store", side_effect=lambda p: seen.append(p) or real(p)):
            run = self.topic_run(root)
        self.assertEqual([root / "talk" / "state" / "topics.json"], seen)  # under the root the host was given
        self.assertNotIn("konular: unavailable", run.lines)  # a usable store is not announced as broken
        self.say(run, "nerede")
        self.assertIn(self.entry(run, "nerede"), seen[0].read_text(encoding="utf-8"))  # the binding is on disk
        path = inspect.signature(real).parameters["path"]
        self.assertIs(path.default, inspect.Parameter.empty)

    def shown_id(self, run, title):
        """The id a remote window has for a topic: from the view it was sent, never computed."""
        return next(t["id"] for t in run.remote_view().topics["topics"] if t["title"] == title)

    def unmoved(self, run):
        """Nothing moved: the focus, the topics on disk and what both windows show."""
        self.assertEqual("Genel", run.store.focus.topic)
        self.assertEqual({"Genel", "Ev"}, {t["title"] for t in run.remote_view().topics["topics"]})
        for view in (run.remote_view(), run.svc.view(port.LOCAL_DEVICE)):
            self.assertEqual(["Genel"], [t["title"] for t in view.topics["topics"] if t["current"]])

    def raw(self, run, fields, key):
        body = json.dumps({"wire": 1, "name": "topic_open", "fields": fields}).encode("utf-8")
        return run.ask(req("POST", "/command", body, key))

    def test_remote_topic_open_works_on_built_service(self):
        run = self.topic_run()
        self.add_topics(run, "Araba", "Ev")
        for title in ("Ev", "Araba", "Araba"):  # the last one is current already: taken, as from the local window
            self.assertIsNone(self.remote(run, "topic_open", topic_id=self.shown_id(run, title)))
            self.assertEqual(title, run.store.focus.topic)
            for view in (run.remote_view(), run.svc.view(port.LOCAL_DEVICE)):
                self.assertEqual([title], [t["title"] for t in view.topics["topics"] if t["current"]])
        polls = run.svc.feed_counters()["polls"]
        self.assertTrue(until(lambda: run.svc.feed_counters()["polls"] >= polls + 2))
        self.assertEqual(("Araba", {"Genel", "Araba", "Ev"}), (self.current(run), self.titles(run)))  # the feed agrees
        self.say(run, "motor sesi", "remote")
        self.assertEqual("Araba", run.store.topic_of(self.entry(run, "motor sesi")))

    def test_neg_remote_topic_open_unknown_id_moves_nothing(self):
        run = self.topic_run()
        self.add_topics(run, "Ev")
        self.assertEqual(Refusal("unknown_topic"), self.remote(run, "topic_open", topic_id="tid-missing"))
        for bad in ("", "a/b", "x" * 65):
            with self.subTest(bad=bad[:5]):
                status, body = self.raw(run, {"topic_id": bad}, run.key)
                self.assertEqual((200, Refusal("topic id must be 1-64 of A-Za-z0-9._:-")),
                                 (status, wire.decode_command_response(body)[0]))
        for bad in (None, 7, True, [self.shown_id(run, "Ev")], {}):
            with self.subTest(bad=bad):
                self.assertEqual((400, b""), self.raw(run, {"topic_id": bad}, run.key))
        self.unmoved(run)

    def test_neg_remote_topic_open_needs_a_paired_device(self):
        run = self.topic_run()
        self.add_topics(run, "Ev")
        registry, target = run.host._registry, self.shown_id(run, "Ev")
        gone = registry.pair(registry.issue_code(NOW), "eski", NOW)
        registry.revoke(gone.device.id)
        for key in (None, "0" * len(run.key), gone.key):
            with self.subTest(key=key and key[:3]):
                self.assertEqual((401, b""), self.raw(run, {"topic_id": target}, key))
        self.unmoved(run)
        self.assertIsNone(self.remote(run, "topic_open", topic_id=target))  # the same bytes from the paired one switch
        self.assertEqual("Ev", run.store.focus.topic)

    def test_neg_remote_topic_open_takes_no_title(self):
        run = self.topic_run()
        self.add_topics(run, "Ev")
        target = self.shown_id(run, "Ev")
        for extra in ({"title": "Yeni"}, {"text": "Yeni"}, {"topic": "Ev"}):
            with self.subTest(extra=extra):
                self.assertEqual((400, b""), self.raw(run, {"topic_id": target, **extra}, run.key))
        self.assertEqual((400, b""), self.raw(run, {"title": "Ev"}, run.key))
        for title in ("Ev", "Yeni"):  # a title in the id's place is only an id nobody has: no switch, no new topic
            self.assertEqual(Refusal("unknown_topic"), self.remote(run, "topic_open", topic_id=title))
        self.unmoved(run)

    def test_remote_topic_switch_by_voice_works_on_built_service(self):
        run = self.topic_run()
        self.add_topics(run, "Araba", "Ev")
        self.assertIs(run.remote_view().topic_switch, True)
        self.switch(run, "Ev", "remote")
        for view in (run.remote_view(), run.svc.view(port.LOCAL_DEVICE)):
            self.assertEqual(["Ev"], [t["title"] for t in view.topics["topics"] if t["current"]])
        polls = run.svc.feed_counters()["polls"]
        self.assertTrue(until(lambda: run.svc.feed_counters()["polls"] >= polls + 2))
        self.assertEqual(("Ev", {"Genel", "Araba", "Ev"}), (self.current(run), self.titles(run)))  # the feed agrees

    def test_feed_and_service_share_one_store(self):
        given, real = [], ls.default_feed
        with mock.patch.object(ls, "default_feed", side_effect=lambda *a: given.append(a[2]) or real(*a)):
            run = self.topic_run()
        self.assertEqual(1, len(given))
        self.assertIs(type(run.store), talk_topics._TopicStore)
        self.assertIs(given[0], run.store)

    def test_switch_drops_brain_session(self):
        for side in ("local", "remote"):
            with self.subTest(side=side):
                run = self.topic_run()
                self.add_topics(run, "Araba")
                self.say(run, "bir", side)
                self.assertEqual("s-1", self.say(run, "iki", side)[0])  # the same topic resumes
                self.switch(run, "Araba", side)
                self.switch(run, "Genel", side)  # no turn between: only the switch itself can drop it
                self.assertEqual("", self.say(run, "uc", side)[0])
                self.assertEqual("s-3", self.say(run, "dort", side)[0])

    def test_a_brain_without_a_session_to_drop_still_switches(self):
        for name in ("no port", "drop raises"):
            with self.subTest(name):
                if name == "no port":
                    run = self.start(make_root(self))
                    run.store = run.svc._focus
                else:
                    run = self.topic_run()
                    patch = mock.patch.object(BrainPort, "drop_session", side_effect=OSError("gone"))
                    patch.start()
                    self.addCleanup(patch.stop)
                self.add_topics(run, "Araba")
                self.switch(run, "Araba")
        self.assertIn("nasil gidiyor", self.say(run, "nasil gidiyor")[1])  # the turn goes on too

    def test_a_retry_keeps_its_targets_topic(self):  # a retry asks its question alone (F4): only the session shows it
        run = self.topic_run()
        self.add_topics(run, "Araba")
        run.log.fail = "patlayan"
        self.say(run, "patlayan soru")
        run.log.fail = ""
        failed = self.entry(run, "patlayan soru")[len("in:pc:"):]

        def retry(name):
            before = self.replies(run)
            run.svc._inbox.put({"id": name, "kind": "retry", "text": failed})
            self.answered(run, before + 1)
            session, told = run.calls[-1]
            self.assertIn("patlayan soru", told)
            return session, told

        self.say(run, "evin isi")
        kept = "s-%d" % len(run.calls)
        self.assertEqual(kept, retry("tekrar1")[0])  # its own topic is still the one being talked about
        self.switch(run, "Araba")
        self.say(run, "motor sesi")
        session, told = retry("tekrar2")
        self.assertEqual("", session)  # Genel's question never lands in Araba's session
        self.assertNotIn("motor sesi", told)
        session, told = self.say(run, "motor yine")
        self.assertEqual("", session)  # nor Araba's in the one the retry made
        self.assertNotIn("patlayan soru", told)
        self.assertIn("motor sesi", told)

    def test_a_phone_turn_belongs_to_the_topic_that_was_current_when_it_came(self):  # C12: phone (Telegram)
        run = self.topic_run()
        self.add_topics(run, "Araba")
        self.say(run, "pc sorusu")
        self.switch(run, "Araba")
        item = {"id": "tg.7", "kind": "text", "text": "telefon sorusu"}
        run.svc._inbox.put(item)
        self.answered(run, 2)
        self.assertNotIn("pc sorusu", run.calls[1][1])
        self.assertEqual("Araba", run.store.topic_of(self.entry(run, "telefon sorusu")))

    def test_ck10_window_and_remote_switch_and_ask_together(self):
        run, errors = self.topic_run(), []
        self.add_topics(run, "Araba")

        def send(side, text):  # a full queue answers "busy": the window asks again
            def taken():
                got = (self.remote(run, "send_text", text=text) if side == "remote"
                       else run.svc.send({"name": "send_text", "text": text}, port.LOCAL_DEVICE))
                if type(got) is Refusal and got != Refusal("busy"):
                    raise AssertionError(got)
                return type(got) is not Refusal
            if not until(taken):
                raise AssertionError("busy: " + text)

        def side_work(side, title):
            try:
                for n in range(4):
                    if side == "local" or n % 2:  # the remote window switches both ways: by click and by voice
                        self.do(run, side, "topic_open", topic_id=talk_topics_src._topic_id(title))
                    else:
                        send(side, "yeni konu")
                        send(side, title)
                    send(side, "%s-%d!" % (side, n))
            except BaseException as exc:  # noqa: BLE001 - shown below
                errors.append(repr(exc)[:200])

        threads = [threading.Thread(target=side_work, args=a) for a in (("local", "Araba"), ("remote", "Genel"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual([], errors)
        self.answered(run, 8)
        asked = ["%s-%d!" % (side, n) for side in ("local", "remote") for n in range(4)]
        topic = {q: run.store.topic_of(self.entry(run, q)) for q in asked}
        self.assertLessEqual(set(topic.values()), {"Genel", "Araba"})
        told, known = {}, {}  # session chain: what a resumed session already knows counts as told
        for n, (resumed, said) in enumerate(run.calls, 1):
            known["s-%d" % n] = known.get(resumed, set()) | {q for q in asked if q in said}
            now = max((q for q in asked if q in said), key=said.rfind)
            told[now] = known["s-%d" % n]
        self.assertEqual(set(asked), set(told))
        for question, seen in told.items():
            self.assertEqual({topic[question]}, {topic[q] for q in seen}, question)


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
