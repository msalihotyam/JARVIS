"""TGINRACE1: a producer thread feeds Telegram updates and PC puts while the worker takes and acks.

One fake-fed TgInbox inside a MergedInbox with a PC inbox (the local service's semantics: take
copies, only ack(id) removes). No network, no real client module, no wall clock, no sleep.
"""

import threading
import unittest

from jarvis import talk_tg_in as tti

CHAT = 4242
NOW = 1700000100
TOTAL = 1000


class Ok:
    def __init__(self, value):
        self.value = value


class Refused:
    pass


class Failed:
    pass


class Feed:
    """getUpdates over a list the producer appends to; returns ids at or above the offset."""

    def __init__(self):
        self.lock, self.updates = threading.Lock(), []

    def push(self, uid, body):
        msg = {"message_id": uid, "date": NOW - 10, "chat": {"id": CHAT, "type": "private"},
               "from": {"id": CHAT, "is_bot": False}, "text": body}
        with self.lock:
            self.updates.append({"update_id": uid, "message": msg})

    def call(self, method, body):
        with self.lock:
            got = [u for u in self.updates if u["update_id"] >= body["offset"]]
        return Ok(got[:body["limit"]])


class Store:
    def __init__(self):
        self.state = None

    def load(self):
        return self.state

    def save(self, state):
        self.state = state


class Clock:
    def now(self):
        return NOW


class PcInbox:
    """Same contract as the local service's PC inbox."""

    def __init__(self):
        self._lock, self._items = threading.Lock(), []

    def put(self, item):
        with self._lock:
            self._items.append(dict(item))

    def take(self, limit):
        with self._lock:
            return [dict(item) for item in self._items[:limit]]

    def ack(self, item_id):
        with self._lock:
            self._items = [item for item in self._items if item["id"] != item_id]


class PutAgainstTakeTest(unittest.TestCase):
    def test_every_item_taken_once_in_source_order(self):
        feed, pc = Feed(), PcInbox()
        tg = tti.TgInbox(feed, Store(), CHAT, Clock(), enabled=True, results=(Ok, Refused, Failed))
        merged = tti.MergedInbox(pc, tg)
        pc_sent, tg_sent, start, done = [], [], threading.Barrier(2), threading.Event()
        took = threading.Semaphore(0)  # one release per worker take: puts provably overlap takes

        def produce():  # plays tg-fetch for Telegram and the windows' put for the PC side
            start.wait()
            for i in range(TOTAL):
                if i % 25 == 0:
                    took.acquire()
                if i % 3:
                    uid = len(tg_sent) + 1
                    tg_sent.append("tg.%d" % uid)
                    feed.push(uid, "tg %d" % uid)
                else:
                    pid = "tg.%d" % i if i % 30 == 0 else "pc.%d" % i  # a PC id shaped like Telegram's
                    pc_sent.append("tg.." + pid[3:] if pid.startswith("tg.") else pid)
                    pc.put({"id": pid, "kind": "text", "text": "pc %d" % i})
            done.set()

        producer = threading.Thread(target=produce, name="tg-fetch")
        producer.start()
        start.wait()
        seen, idle, acks = [], 0, []
        while len(seen) < TOTAL and idle < 50:  # idle counts empty takes after the producer is done
            finished = done.is_set()
            items = merged.take(7)
            took.release()
            for item in items:
                seen.append(item["id"])
                acks.append(merged.ack(item["id"]))
            idle = idle + 1 if finished and not items else 0
        producer.join()

        self.assertEqual(len(seen), TOTAL)
        self.assertEqual(len(set(seen)), TOTAL)  # taken exactly once
        self.assertEqual([s for s in seen if s.startswith("tg.") and not s.startswith("tg..")], tg_sent)
        self.assertEqual([s for s in seen if s.startswith("pc.") or s.startswith("tg..")], pc_sent)
        tg_acks = [a for s, a in zip(seen, acks) if s.startswith("tg.") and not s.startswith("tg..")]
        self.assertEqual(tg_acks, [True] * len(tg_sent))  # each Telegram ack moved the offset
        self.assertEqual(merged.counts.get("bad_ack", 0), 0)
        self.assertEqual(tg.counts.get("bad_ack", 0), 0)
        self.assertEqual(merged.take(10), [])  # both sources drained


if __name__ == "__main__":
    unittest.main()
