"""LANEMAP1-PIN: today's face worker while a turn runs (fakes only, TEMP dirs only).

TURNLANE1: the turn lane thread asks the brain, one turn at a time; while that ask blocks, the
window's commands and views are served from other threads, and the worker keeps stepping intake,
so the Telegram raw inbox behind MergedInbox is read during the turn (re-pinned by TURNLANE1RB2;
before TURNLANE1 the one worker both asked and read, so Telegram waited for the turn to end).
"""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from jarvis import job_sources
from jarvis import job_stop as js
from jarvis.brain_port import Counters, Reply
from jarvis.face import local_service as ls
from jarvis.face import service_host
from jarvis.face.local_service import Inbox, KeyedFile, LocalService
from jarvis.face.port import LOCAL_DEVICE, Command, ViewModel
from jarvis.talk_tg_in import MergedInbox
from tests.test_face_local_service import Tick, until
from tests.test_job_stop import FakeStore

SECOND = 1.0  # every "returns within" bound below


class GatedPort:
    """BrainPort stand-in: the first ask signals `asked` and blocks on `release`; each returns a Reply."""

    def __init__(self):
        self.asked, self.release, self.questions = threading.Event(), threading.Event(), []

    def ask(self, packet, entry=""):
        self.questions.append(packet)
        self.asked.set()
        self.release.wait(30)  # bounded: a broken test fails, never hangs
        return Reply("yanıt:" + packet, False, Counters(1, 0.0, 0, 0))


class TgRaw:
    """Telegram raw port fake: counts take calls, holds nothing."""

    def __init__(self):
        self.takes, self._lock = 0, threading.Lock()

    def take(self, limit):
        with self._lock:
            self.takes += 1
        return []

    def ack(self, item_id):
        return None

    def count(self):
        with self._lock:
            return self.takes


def within(call):
    """(finished, result) of call() run on its own thread, waited on for at most SECOND."""
    box, done = [], threading.Event()

    def run():
        box.append(call())
        done.set()

    threading.Thread(target=run, daemon=True).start()
    finished = done.wait(SECOND)
    return finished, (box[0] if box else None)


class RunningTurnPins(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.port, self.tg = GatedPort(), TgRaw()
        self.sources = job_sources.Sources(js.make_engine(FakeStore(), 5.0, clock=lambda: 1.0), lambda: 1000.0)
        self.assertIsNone(self.sources.register("speech", lambda *_a, **_k: js.CONFIRMED))
        pc = Inbox()
        inbox = service_host._Inbox(pc, MergedInbox(pc, self.tg))  # the host's wiring when Telegram is on
        self.svc = LocalService(inbox, KeyedFile(Path(tmp.name) / "log.jsonl"), ls._PortBrain(self.port),
                                Tick(), jobs=self.sources)
        self.addCleanup(self.svc.stop)
        # cleanups run last-in first-out: release the blocked worker first, then stop it, then remove the temp dir
        self.addCleanup(self.port.release.set)

    def texts(self):
        return [row.text for row in self.svc.view().rows]

    def test_window_commands_answer_while_the_brain_blocks_and_tg_is_read_during_the_turn(self):
        job_id = self.sources.begin("speech", "t", stoppable=True)
        self.assertIsInstance(job_id, str)
        self.assertIsInstance(self.svc.send({"name": "resize", "size": "small"}), Command)  # view shows the job
        self.assertIsInstance(self.svc.send({"name": "send_text", "text": "bir"}), Command)
        self.assertTrue(self.port.asked.wait(5), "the worker never asked the brain")
        takes = self.tg.count()
        self.assertGreaterEqual(takes, 1)  # the worker read Telegram before it took the turn

        done, got = within(lambda: self.svc.send({"name": "send_text", "text": "iki"}))  # (1)
        self.assertTrue(done)
        self.assertIs(type(got), Command)
        done, got = within(lambda: self.svc.send({"name": "stop_job", "job_id": job_id}))  # (2)
        self.assertTrue(done)
        self.assertIs(type(got), Command)
        done, got = within(lambda: self.svc.view(LOCAL_DEVICE))  # (3)
        self.assertTrue(done)
        self.assertIs(type(got), ViewModel)
        self.assertEqual(got.ring, "thinking")
        self.assertEqual(self.port.questions, ["bir"])  # still the first turn: the brain is blocked
        # (4) TURNLANE1: the worker reads Telegram while the turn runs (within 1.5x its idle wait), yet the
        # brain still holds only the first ask: "iki" waits in the lane, not in the brain
        self.assertTrue(until(lambda: self.tg.count() > takes, rounds=int(ls.IDLE_SECONDS * 150)), self.tg.count())
        self.assertEqual(self.port.questions, ["bir"])

        self.port.release.set()
        self.assertTrue(until(lambda: self.texts() == ["bir", "yanıt:bir", "iki", "yanıt:iki"]), self.texts())  # (5)
        self.assertEqual(self.port.questions, ["bir", "iki"])
        self.assertTrue(until(lambda: self.tg.count() > takes))  # Telegram is read again once the turn ends


if __name__ == "__main__":
    unittest.main()
