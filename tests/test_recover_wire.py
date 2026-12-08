"""RECOVERWIRE1R: half turns are recovered once at service start (temp dirs and fakes only)."""
import ast
import inspect
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import job_registry as jr
from jarvis import talk_recover, talk_tg_out, turn_jobs
from jarvis.face import local_service, service_host
from tests.test_face_service_host import config, fakes

TURN = "in:pc:b1-1"


class Box:
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


class RecoverTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.state.mkdir()
        self.log = local_service.KeyedFile(Path(tmp.name) / "talk.jsonl")
        self.box = Box()
        self.log.append(TURN, {"key": TURN, "kind": "text", "text": "selam", "time": 1})

    def run_(self, live=False):
        return turn_jobs.recover_at_start(self.log, self.box, self.state, live)

    def notes(self):
        return [line for line in self.log.read() if line.get("note") == "recover"]

    def stop(self, root="r1"):
        self.assertIsNone(turn_jobs.FileTurnLinks(self.state).append(TURN, root))
        self.assertIsNone(jr.FileStopMarkStore(self.state).append(root))

    def test_live_off_half_note_no_brain_and_second_start_writes_nothing(self):
        self.assertEqual(self.run_(), [(TURN, "half")])
        self.assertEqual(self.run_(), [])  # acceptance 1 / negative 4
        self.assertEqual(self.box.items, [])  # K14: no brain while live is off
        self.assertEqual([(n["who"], n["turn"], n["result"]) for n in self.notes()], [("jarvis", TURN, "half")])

    def test_live_on_requeues_the_same_id_without_a_note(self):
        self.assertEqual(self.run_(live=True), [])
        self.assertEqual(self.box.items, [{"id": "b1-1", "kind": "text", "text": "selam"}])
        self.assertEqual(self.notes(), [])

    def test_answered_and_phone_turns(self):
        self.log.append("reply:b1-1", {"key": "reply:b1-1", "kind": "reply", "text": "ok", "time": 2})
        tg = "in:pc:tg.7"
        self.log.append(tg, {"key": tg, "kind": "text", "text": "x", "time": 3})
        self.assertEqual(self.run_(live=True), [(tg, "half")])  # a phone turn is never resent
        self.assertEqual(self.box.items, [])

    def test_stopped_root_gets_one_note_and_no_answer(self):
        self.stop()
        self.assertEqual(self.run_(live=True), [(TURN, "stopped")])
        self.assertEqual(self.run_(live=True), [])
        self.assertEqual(self.box.items, [])
        self.assertFalse(any(line["key"].startswith("reply:") for line in self.log.read()))

    def test_bad_stop_file_is_unknown_and_not_resent(self):
        def corrupt():
            self.stop()
            with open(self.state / jr.STOPS_FILE, "ab") as handle:
                handle.write(b"{garbage\n")

        def huge():
            self.stop()
            with open(self.state / jr.STOPS_FILE, "ab") as handle:
                handle.write(b"x" * (jr.FILE_CAP + 1))

        def unreadable():
            self.assertIsNone(turn_jobs.FileTurnLinks(self.state).append(TURN, "r1"))
            os.mkdir(self.state / jr.STOPS_FILE)

        def bad_link():
            with open(self.state / turn_jobs.LINKS_FILE, "wb") as handle:
                handle.write(b'{"turn":"in:pc:b1-1","root":\n')

        for case in (corrupt, huge, unreadable, bad_link):
            with self.subTest(case.__name__):
                self.setUp()
                case()
                self.assertEqual(self.run_(live=True), [(TURN, "unknown")])
                self.assertEqual(self.box.items, [])

    def test_notes_never_reach_the_phone(self):
        self.run_()
        self.assertEqual(len(self.notes()), 1)
        self.assertEqual(talk_tg_out._replies(self.log.read()), {})  # step's own reply filter drops it

    def test_race_two_starts_one_note(self):
        gate, out = threading.Barrier(2), []

        def go():
            gate.wait()
            out.append(self.run_())

        threads = [threading.Thread(target=go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(len(self.notes()), 1)

    def test_raising_log_is_refused(self):
        bad = mock.Mock(read=mock.Mock(side_effect=OSError))
        self.assertIsInstance(turn_jobs.recover_at_start(bad, self.box, self.state, True), jr.Refused)

    def test_window_shows_the_note_text(self):
        turn = {"id": "b1-1", "kind": "text", "text": "selam", "state": "pending", "reply": None}
        self.run_()
        rows = local_service._entries({"turns": [turn]}, local_service._notes(self.log))
        self.assertEqual(rows[-1], {"id": "note:b1-1", "kind": "text", "who": "system",
                                    "text": "Bu tur yarım kaldı. Yeniden gönderebilirsin."})


class HostWireTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.events = Path(tmp.name), []

    def start(self, **patch):
        parts, _state = fakes(self.events)
        host = service_host.build(self.root, config(), parts)
        with mock.patch.object(turn_jobs, "recover_at_start", **patch) as called:
            got = host.start()
        self.addCleanup(host.stop, 5)
        return got, called

    def test_called_once_before_the_service_with_live_off(self):
        got, called = self.start(return_value=[])
        self.assertIsNone(got)
        self.assertEqual(called.call_count, 1)
        self.assertIs(called.call_args.args[3], False)

    def test_recover_failure_never_stops_the_start(self):
        for patch in ({"side_effect": RuntimeError("boom")}, {"return_value": jr.Refused("io")}):
            with self.subTest(patch=patch):
                got, _called = self.start(**patch)
                self.assertIsNone(got)
                self.assertIn("service", self.events)

    def test_skipped_recovery_says_the_exact_line(self):
        # RECOVERSAY1: the exact text service_host._make_service says; a good recovery says nothing
        for patch, want in (({"side_effect": RuntimeError("boom")}, ["kurtarma: atlandı"]),
                            ({"return_value": jr.Refused("io")}, ["kurtarma: atlandı"]),
                            ({"return_value": []}, [])):
            with self.subTest(patch=patch):
                events, lines = [], []
                parts, _state = fakes(events)
                host = service_host.build(self.root, config(), parts)
                with mock.patch.object(turn_jobs, "recover_at_start", **patch) as called:
                    got = host.start(say=lines.append)
                self.addCleanup(host.stop, 5)
                self.assertIsNone(got)  # the start still completes
                self.assertEqual(called.call_count, 1)
                self.assertIn("service", events)
                self.assertEqual([line for line in lines if line.startswith("kurtarma")], want)

    def test_start_path_imports(self):
        for module in (service_host, turn_jobs, talk_recover):
            names = set()
            for node in ast.walk(ast.parse(inspect.getsource(module))):
                if isinstance(node, ast.ImportFrom):
                    names |= {(node.module or "") + "." + a.name for a in node.names}
                elif isinstance(node, ast.Import):
                    names |= {a.name for a in node.names}
            with self.subTest(module.__name__):
                self.assertFalse([n for n in names if n.endswith(("talk_home", "_fs"))])


if __name__ == "__main__":
    unittest.main()
