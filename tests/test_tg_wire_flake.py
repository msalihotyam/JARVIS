"""TGWIREFLAKE1: the phone media queue lock is released before the wire close returns; temp dirs and fakes only."""
import itertools
import os
import tempfile
import threading
import unittest
from pathlib import Path

from jarvis import talk_tg_media_queue, talk_tg_media_work as work, telegram_client
from tests import test_talk_tg_media_work as tmw
from tests import test_talk_tg_wire as tw

WAIT = 30.0  # an upper bound that fails the test instead of hanging it; nothing below sleeps


def fresh_queue_opens(case, path):
    """A second MediaQueue on the same path gets the writer lock (K33: the first one let it go)."""
    second = talk_tg_media_queue.MediaQueue(path)
    try:
        case.assertIsInstance(second.pending(1), list)  # Refused("queue_busy") while the first still holds it
    finally:
        second.close()


class BuildCleanupTest(tw.Base):
    """The wire built by Base.build is closed before the temp dir goes, even while the test still holds it."""

    def test_the_lock_is_free_before_the_temp_dir_is_removed(self):
        path = self.root / "talk" / "state" / "telegram_media.jsonl"
        self.addCleanup(fresh_queue_opens, self, path)  # LIFO: after Base.build's close, before tmp.cleanup
        self.got, _ = self.build(broken=True)  # held by the case: no finalizer can close it for the test
        slot = self.got["tg_inbox"]
        self.assertEqual(slot.take(4), [])  # starts the fetch thread and the media worker, as FlowTest does
        tw.settle(slot)
        self.assertEqual(sum(t.name == "tg-media" for t in threading.enumerate()), 1)


class Parked:
    """get_file answers at once; download parks until the gate opens, then writes once through the sink."""

    def __init__(self, gate):
        self.gate, self.parked = gate, threading.Event()

    def get_file(self, plan):
        return telegram_client.Ok("files/%s" % plan.file_id)

    def download(self, value, sink):
        self.parked.set()
        if not self.gate.wait(WAIT):
            raise AssertionError("gate never opened")
        sink.write(b"12345")  # raises "stopped" once the worker is told to stop
        return telegram_client.Ok(None)


class ShutRaceTest(unittest.TestCase):
    """K33: shut() releases the queue lock before it returns, whether or not the worker thread has ended."""

    def setUp(self):
        tw.no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "talk" / "state").mkdir(parents=True)
        self.path = self.root / "talk" / "state" / "telegram_media.jsonl"
        self.q = talk_tg_media_queue.MediaQueue(self.path)
        self.addCleanup(self.q.close)
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)  # a failing test never leaves the worker parked
        self.client = Parked(self.gate)
        clock = itertools.count(0, 50)
        self.w = work.Worker(self.q, self.client, self.root, [].append, None, poll=0, clock=lambda: next(clock),
                             is_ok=tmw.IS_OK, **tmw.PLAN)
        self.addCleanup(self.w.stop)
        self.media = work.MediaSource(self.q, tmw.Cursor(), stopped=self.w.stopped)
        self.q.put(1, tmw.photo(1))
        self.w.start()
        self.assertTrue(self.client.parked.wait(WAIT))  # the worker is inside the download, between queue calls
        self.thread = self.w._thread

    def test_stop_then_close_ends_the_worker_and_frees_the_lock(self):
        stopper = threading.Thread(target=lambda: (self.w._stop.wait(WAIT), self.gate.set()))
        stopper.start()  # the download ends only once the worker is told to stop, as the real sink does
        work.shut(self.w, tmw.Cursor(), self.media, self.q)
        stopper.join(WAIT)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(self.q.pending(1), talk_tg_media_queue.Refused("closed"))
        fresh_queue_opens(self, self.path)
        os.remove(str(self.path) + ".lock")  # no handle left: WinError 32 here before the release

    def test_a_worker_left_running_cannot_write_through_the_closed_queue(self):
        before = self.q.get(1)
        work.shut(type("NoJoin", (), {"stop": lambda _: self.w.stop(wait=0)})(), tmw.Cursor(), self.media, self.q)
        self.assertTrue(self.thread.is_alive())  # the join gave up: the worker still holds its download
        second = talk_tg_media_queue.MediaQueue(self.path)  # the lock is free although the worker lives
        self.addCleanup(second.close)
        self.assertIsInstance(second.pending(1), list)
        self.gate.set()
        self.thread.join(WAIT)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(self.q.pending(1), talk_tg_media_queue.Refused("closed"))
        self.assertEqual(second.get(1), before)  # the old worker's late move never reached the file


if __name__ == "__main__":
    unittest.main()
