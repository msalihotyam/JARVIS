"""TGINRACE1: a producer thread feeds Telegram updates and PC puts while the worker takes and acks.

One fake-fed TgInbox inside a MergedInbox with a PC inbox (the local service's semantics: take
copies, only ack(id) removes). No network, no real client module, no wall clock, no sleep.
"""

import ast
import pathlib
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


class StuckPcInbox(PcInbox):
    """Broken on purpose: ack never removes, so the worker takes the same PC items again."""

    def ack(self, item_id):
        pass


class LossyPcInbox(PcInbox):
    """Broken on purpose: drops the PC puts whose id is shaped like Telegram's."""

    def put(self, item):
        if not item["id"].startswith("tg."):
            super().put(item)


class RaisingPcInbox(PcInbox):
    """Broken on purpose: put raises mid-run, so the producer thread dies early."""

    def put(self, item):
        if item["id"] == "pc.501":
            raise RuntimeError("put failed")
        super().put(item)


def is_tg(item_id):
    return item_id.startswith("tg.") and not item_id.startswith("tg..")


def race(pc):
    """Producer (tg-fetch + windows' put) against the worker's take/ack over MergedInbox(pc, tg)."""
    feed = Feed()
    tg = tti.TgInbox(feed, Store(), CHAT, Clock(), enabled=True, results=(Ok, Refused, Failed))
    merged = tti.MergedInbox(pc, tg)
    pc_sent, tg_sent, start = [], [], threading.Barrier(2)
    took = threading.Semaphore(0)  # one release per worker take: puts provably overlap takes

    def produce():
        start.wait()
        for i in range(TOTAL):
            if i and i % 25 == 0:  # first chunk free, then each chunk waits for a take that returned items
                took.acquire()
            if i % 3:
                uid = len(tg_sent) + 1
                tg_sent.append("tg.%d" % uid)
                feed.push(uid, "tg %d" % uid)
            else:
                pid = "tg.%d" % i if i % 30 == 0 else "pc.%d" % i  # a PC id shaped like Telegram's
                pc_sent.append("tg.." + pid[3:] if pid.startswith("tg.") else pid)
                pc.put({"id": pid, "kind": "text", "text": "pc %d" % i})

    producer = threading.Thread(target=produce, name="tg-fetch", daemon=True)
    producer.start()
    start.wait()
    seen, idle, acks, takes = [], 0, [], 0
    try:  # idle counts empty takes after the producer ended; takes bounds a producer stuck inside put
        while len(seen) < TOTAL and idle < 50 and takes < 100 * TOTAL:
            finished = not producer.is_alive()  # not an Event: a producer that raised must not hang this loop
            items = merged.take(7)
            takes += 1
            if items:  # empty takes must not bank permits, or the producer runs ahead without overlap
                took.release()
            for item in items:
                seen.append(item["id"])
                acks.append(merged.ack(item["id"]))
            idle = idle + 1 if finished and not items else 0
    finally:
        took.release(TOTAL)  # a broken inbox or worker can end the loop early: never leave the producer blocked
        producer.join(10)
    assert not producer.is_alive(), "producer stuck"
    return seen, acks, pc_sent, tg_sent, merged, tg


def problems(seen, acks, pc_sent, tg_sent):
    """What the race invariant checker finds; [] means every item taken once in source order."""
    found = []
    if len(seen) != len(pc_sent) + len(tg_sent):
        found.append("count")
    if len(set(seen)) != len(seen):
        found.append("duplicate")
    if [s for s in seen if is_tg(s)] != tg_sent:
        found.append("tg order")
    if [s for s in seen if not is_tg(s)] != pc_sent:
        found.append("pc order")
    if len(acks) != len(seen):
        found.append("ack count")
    if any(a is not True for s, a in zip(seen, acks) if is_tg(s)):
        found.append("tg ack")
    return found


class PutAgainstTakeTest(unittest.TestCase):
    def test_every_item_taken_once_in_source_order(self):
        seen, acks, pc_sent, tg_sent, merged, tg = race(PcInbox())

        self.assertEqual(len(pc_sent) + len(tg_sent), TOTAL)
        self.assertEqual(len(seen), TOTAL)
        self.assertEqual(len(set(seen)), TOTAL)  # taken exactly once
        self.assertEqual([s for s in seen if is_tg(s)], tg_sent)
        self.assertEqual([s for s in seen if s.startswith("pc.") or s.startswith("tg..")], pc_sent)
        tg_acks = [a for s, a in zip(seen, acks) if is_tg(s)]
        self.assertEqual(tg_acks, [True] * len(tg_sent))  # each Telegram ack moved the offset
        self.assertEqual(problems(seen, acks, pc_sent, tg_sent), [])
        self.assertEqual(merged.counts, {"pc_tg_id": len([p for p in pc_sent if p.startswith("tg..")])})
        self.assertEqual(tg.counts, {"text": len(tg_sent)})  # no bad_ack, no failed ack, nothing dropped
        self.assertEqual(merged.take(10), [])  # both sources drained


class ExistingCoverageTest(unittest.TestCase):
    """Acceptance 1: the card test races phone take against pc_tap only, never put against take."""

    def test_same_moment_threads_does_not_drive_put_against_take(self):
        source = pathlib.Path(__file__).with_name("test_talk_tg_card_in.py").read_text(encoding="utf-8")
        found = [n for n in ast.walk(ast.parse(source))
                 if isinstance(n, ast.FunctionDef) and n.name == "test_same_moment_threads"]
        self.assertEqual(len(found), 1)  # the checked test still exists: the check is not vacuous
        names = {n.id for n in ast.walk(found[0]) if isinstance(n, ast.Name)}
        attrs = {n.attr for n in ast.walk(found[0]) if isinstance(n, ast.Attribute)}
        self.assertIn("take", attrs)  # it does race a take ...
        self.assertNotIn("MergedInbox", names | attrs)  # ... but not through the merged port
        self.assertNotIn("put", attrs)  # ... and nothing is put into a PC inbox
        self.assertNotIn("MergedInbox", source)  # whole file: no alias or helper reaches the merged port
        self.assertNotIn(".put(", source)


class RaceCanFailTest(unittest.TestCase):
    """Acceptance 3: a broken inbox makes the race check fail, so a real race would STOP the lane."""

    def test_stuck_pc_ack_is_caught_as_duplicate(self):
        seen, acks, pc_sent, tg_sent, _, _ = race(StuckPcInbox())
        self.assertEqual(len(pc_sent) + len(tg_sent), TOTAL)  # caught on a full run, not a dead producer
        self.assertIn("duplicate", problems(seen, acks, pc_sent, tg_sent))

    def test_lost_pc_put_is_caught_as_count(self):
        seen, acks, pc_sent, tg_sent, _, _ = race(LossyPcInbox())
        self.assertEqual(len(pc_sent) + len(tg_sent), TOTAL)
        self.assertIn("count", problems(seen, acks, pc_sent, tg_sent))

    def test_missing_ack_is_caught(self):
        self.assertEqual(problems(["pc.0", "tg.1"], [None], ["pc.0"], ["tg.1"]), ["ack count"])

    def test_dead_producer_ends_the_run_and_is_caught_as_count(self):
        hook, threading.excepthook = threading.excepthook, lambda args: None  # expected traceback, keep output clean
        try:
            seen, acks, pc_sent, tg_sent, _, _ = race(RaisingPcInbox())
        finally:
            threading.excepthook = hook
        self.assertLess(len(seen), TOTAL)
        self.assertIn("count", problems(seen, acks, pc_sent, tg_sent))  # pc.501 was recorded, never put

    def test_pc_reorder_is_caught(self):
        self.assertEqual(problems(["pc.3", "tg.1", "pc.0"], [None, True, None], ["pc.0", "pc.3"], ["tg.1"]),
                         ["pc order"])

    def test_tg_reorder_is_caught(self):
        self.assertEqual(problems(["tg.2", "pc.0", "tg.1"], [True, None, True], ["pc.0"], ["tg.1", "tg.2"]),
                         ["tg order"])

    def test_refused_tg_ack_is_caught(self):
        self.assertEqual(problems(["tg.1", "pc.0"], [False, None], ["pc.0"], ["tg.1"]), ["tg ack"])

    def test_escaped_pc_id_is_not_counted_as_telegram(self):
        self.assertEqual(problems(["tg..0", "tg.1"], [None, True], ["tg.0"], ["tg.1"]), ["pc order"])
        self.assertEqual(problems(["tg..0", "tg.1"], [None, True], ["tg..0"], ["tg.1"]), [])

    def test_empty_run_is_caught(self):
        self.assertEqual(problems([], [], ["pc.0"], ["tg.1"]), ["count", "tg order", "pc order"])


if __name__ == "__main__":
    unittest.main()
