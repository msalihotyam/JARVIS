"""TGMEDIAPOL2: media worker stop serialisation, ack persistence, take paging and the pending phone notice.

Fakes and temp dirs only: no network, no Telegram call, never data/jarvis.db or the real talk/ folder.
"""
import os
import threading
import unittest
from types import SimpleNamespace as NS

from jarvis import telegram_client, talk_tg_media_work as work, talk_tg_wire
from jarvis.face import local_service
from tests import adversarial, test_talk_tg_wire as tw
from tests.test_talk_tg_media_work import Base, Client, Cursor, doc

NOTICE = ("talk", "state", "tg_media_notice")


class Gate:
    """The worker's _gate, reporting when a caller has to wait for it."""

    def __init__(self):
        self.lock, self.contended = threading.Lock(), threading.Event()

    def acquire(self, blocking=True, timeout=-1):
        if self.lock.acquire(blocking=False):
            return True
        self.contended.set()
        return self.lock.acquire(blocking, timeout)

    def release(self):
        self.lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


class Proxy:
    """The real queue; on_move runs just before a move to failed."""

    def __init__(self, q, on_move):
        self._real, self._on_move = q, on_move

    def __getattr__(self, name):
        return getattr(self._real, name)

    def move(self, uid, state, **kw):
        if state == "failed":
            self._on_move()
        return self._real.move(uid, state, **kw)


class Raising(list):
    def append(self, line):
        raise RuntimeError("phone down")


class StopRaceTest(Base):
    def test_stop_waits_for_a_started_failed_move(self):  # P1 (F2)
        self.q.put(1, doc(1))
        w = self.worker(Client(down=telegram_client.Failed("timeout")))
        gate, seen, stopper = Gate(), [], []
        w._gate = gate

        def on_move():
            t = threading.Thread(target=w.stop, kwargs={"wait": 0})
            stopper.append(t)
            t.start()
            for _ in range(1000):  # until stop() waits on the gate (fixed) or has finished (unserialised)
                if gate.contended.wait(0.01) or not t.is_alive():
                    break
            seen.append(w._stop.is_set())

        w._q = Proxy(self.q, on_move)
        w.step()
        stopper[0].join(10)
        self.assertTrue(gate.contended.is_set())  # stop() really reached the gate while the move held it
        self.assertEqual(seen, [False])  # the stop flag could not flip between the check and the move
        self.assertTrue(w._stop.is_set())
        self.assertEqual(self.q.get(1).state, "failed")
        self.assertEqual(self.lines, [work.FILE_LINE])


class FakeQueue:
    """finished/pending/unfinished over fixed entries; uid 0 stays open."""

    def __init__(self, entries):
        self.entries = sorted(entries, key=lambda e: e.update_id)

    def finished(self, after, limit):
        return [e for e in self.entries if e.update_id > after][:limit]

    def pending(self, limit):
        return [NS(update_id=0)]

    def unfinished(self, limit):
        return []


def entry(uid, state="done"):
    return NS(update_id=uid, state=state, kind="document", reason=None,
              item={"id": "tg.%d" % uid, "kind": "text", "text": "x"})


class AckTest(unittest.TestCase):
    def test_an_ack_is_true_only_with_a_durable_record(self):  # P2 (F4)
        uids = [10 ** 15 + i for i in range(6)]
        cursor = Cursor()
        src = work.MediaSource(FakeQueue([entry(u) for u in uids]), cursor)
        items = src.take(10)
        self.assertEqual(len(items), 6)
        results = []
        for item, uid in zip(items, uids):
            ok = src.ack(item["id"])
            results.append(ok)
            if ok:
                self.assertIn(" %d" % uid, cursor.text)
            self.assertLessEqual(len(cursor.text), 64)
        self.assertIn(False, results)
        self.assertEqual(results, sorted(results, reverse=True))  # True until full, then refused
        again = work.MediaSource(FakeQueue([entry(u) for u in uids]), cursor).take(10)
        self.assertEqual([i["id"] for i in again], [i["id"] for i, ok in zip(items, results) if not ok])

    def test_hostile_cursor_files_start_from_the_beginning(self):  # CK09
        good = work.MediaSource(FakeQueue([]), NS(load=lambda: "5 7", close=lambda: None))
        self.assertEqual((good._after, good._acked), (5, {7}))

        def check(text):
            src = work.MediaSource(FakeQueue([]), NS(load=lambda: text, close=lambda: None))
            self.assertEqual((src._after, src._acked), (-1, set()))

        hostile = [5, b"5", "x" * 65, "1 " * 40, "٥", "+5", "05", "-2", "5 3", "5 5", "5  7", " 5", "5\n",
                   "5\x00", "9" * 20, "1 " + "9" * 19]
        adversarial.each(self, hostile + list(adversarial.HOSTILE_TEXT), check)


class Flaky(Cursor):
    """save raises once, then refuses once, then works."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    def save(self, text):
        self.calls += 1
        if self.calls == 1:
            raise OSError("disk")
        return False if self.calls == 2 else super().save(text)


class RefusedAckTest(unittest.TestCase):
    """A refused ack must not pin take() to the same lowest items (TGMEDIAPOL2RFIX)."""

    def rounds(self, src, n, limit=3):
        seen, results = [], []
        for _ in range(n):
            for item in src.take(limit):
                seen.append(item["id"])
                results.append(src.ack(item["id"]))
        return seen, results

    def test_newer_items_are_offered_past_a_full_cursor(self):  # V1 V4 V5 V6
        uids = [1234567890 + i for i in range(1, 31)]
        q, cursor = FakeQueue([entry(u) for u in uids]), Cursor()
        src = work.MediaSource(q, cursor)
        seen, results = self.rounds(src, 12)
        self.assertEqual(seen, ["tg.%d" % u for u in uids])  # each once, lowest first, none pinned
        self.assertIn(False, results)
        self.assertEqual(src.take(3), [])
        saved = cursor.text
        self.assertLessEqual(len(saved), 64)
        again = work.MediaSource(FakeQueue([entry(u) for u in uids]), cursor).take(30)
        self.assertEqual([i["id"] for i in again], [i for i, ok in zip(seen, results) if not ok])
        q.entries.insert(0, entry(0))  # the open entry finishes: the next ack folds every refused uid in
        q.pending = lambda limit: []
        self.assertEqual([i["id"] for i in src.take(3)], ["tg.0"])
        self.assertTrue(src.ack("tg.0"))
        self.assertEqual(cursor.text, str(uids[-1]))

    def test_a_refused_backlog_past_one_page_recovers(self):  # V7 (F2 probe hit)
        uids = [1234567890 + i for i in range(1, 251)]
        q, cursor = FakeQueue([entry(u) for u in uids]), Cursor()
        src = work.MediaSource(q, cursor)
        seen, _ = self.rounds(src, 1, limit=250)
        self.assertEqual(len(seen), 250)
        q.entries.insert(0, entry(0))
        q.pending = lambda limit: []
        self.assertEqual([i["id"] for i in src.take(3)], ["tg.0"])
        self.assertTrue(src.ack("tg.0"))
        self.assertEqual(cursor.text, str(uids[-1]))

    def test_a_failing_save_does_not_pin_take(self):  # V2 V3
        uids = [1234567890 + i for i in range(1, 7)]
        q, cursor = FakeQueue([entry(u) for u in uids]), Flaky()
        q.pending = lambda limit: []
        src = work.MediaSource(q, cursor)
        seen, results = self.rounds(src, 4, limit=2)
        self.assertEqual(seen, ["tg.%d" % u for u in uids])
        self.assertEqual(results, [False, False, True, True, True, True])
        self.assertEqual(cursor.text, str(uids[-1]))  # the refused ones rode along with the next save


class PagingTest(unittest.TestCase):
    def test_take_pages_past_skipped_entries_behind_an_open_one(self):  # P3 (F6)
        old = [entry(u, "failed") for u in range(1, 251)]
        src = work.MediaSource(FakeQueue(old + [entry(251)]), Cursor(), stopped=lambda uid: uid <= 250)
        self.assertEqual([i["id"] for i in src.take(5)], ["tg.251"])


class NoticeTest(Base):
    def fail_unsent(self, uid=1):
        self.q.put(uid, doc(uid))
        self.lines = Raising()
        w = self.worker(Client(down=telegram_client.Failed("timeout")))
        self.lines = []
        w.step()
        self.assertEqual(w.counts["line_errors"], 1)
        self.assertEqual(self.left(*NOTICE), [str(uid)])

    def test_an_unsent_line_is_sent_once_by_the_next_start(self):  # P4 (F9)
        self.fail_unsent()
        self.worker().step()
        self.assertEqual(self.lines, [work.FILE_LINE])
        self.assertEqual(self.left(*NOTICE), [])
        self.worker().step()
        self.assertEqual(self.lines, [work.FILE_LINE])

    def test_a_failed_replay_keeps_the_mark(self):
        self.fail_unsent()
        self.lines = Raising()
        self.worker().step()
        self.lines = []
        self.assertEqual(self.left(*NOTICE), ["1"])
        self.worker().step()
        self.assertEqual(self.lines, [work.FILE_LINE])

    def test_a_sent_line_leaves_no_mark(self):
        self.q.put(1, doc(1))
        self.worker(Client(down=telegram_client.Failed("timeout"))).step()
        self.assertEqual(self.lines, [work.FILE_LINE])
        self.assertEqual(self.left(*NOTICE), [])

    def test_two_starts_send_the_line_once(self):  # CK10: one root reached from two workers
        self.fail_unsent()
        a, b = self.worker(), self.worker()
        go = threading.Barrier(2)

        def run(w):
            go.wait(10)
            w.step()

        threads = [threading.Thread(target=run, args=(w,)) for w in (a, b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(self.lines, [work.FILE_LINE])

    def test_hostile_marks_are_left_alone(self):
        folder = self.root.joinpath(*NOTICE)
        folder.mkdir(parents=True)
        names = ["01", "5.txt", "٥", "1" * 20, "+5", "dir5", "full6"]
        for name in names[:5]:
            (folder / name).write_bytes(b"")
        (folder / "5").mkdir()
        (folder / "6").write_bytes(b"x")
        self.q.put(5, doc(5))
        self.q.put(6, doc(6))
        w = self.worker()
        w._next = lambda: None  # nothing is fetched: only the replay runs; queued 5 and 6 would clear a read mark
        w.step()
        self.assertEqual(self.lines, [])
        adversarial.each(self, ["01", "5.txt", "٥", "1" * 20, "+5", "5", "6"],
                         lambda name: self.assertTrue((folder / name).exists()))

    def test_junk_names_do_not_hide_a_mark(self):  # TGMEDIAPOL2RFIX2 F3: only valid names count toward the cap
        self.fail_unsent()
        folder = self.root.joinpath(*NOTICE)
        for i in range(250):  # padded names sort before "1" and are never marks
            (folder / ("0%03d" % i)).write_bytes(b"")
        self.worker().step()
        self.assertEqual(self.lines, [work.FILE_LINE])
        self.assertEqual(len(self.left(*NOTICE)), 250)

    def test_valid_names_of_the_wrong_type_do_not_hide_a_mark(self):  # F3: a folder or full file is not a mark
        self.fail_unsent(999)
        folder = self.root.joinpath(*NOTICE)
        for i in range(1, 201):  # "1".."200" list before "999"
            if i % 2:
                (folder / str(i)).mkdir()
            else:
                (folder / str(i)).write_bytes(b"x")
        self.worker().step()
        self.assertEqual(self.lines, [work.FILE_LINE])
        self.assertNotIn("999", self.left(*NOTICE))
        self.assertEqual(len(self.left(*NOTICE)), 200)


class WiredSendTest(Base):
    """The worker's send as talk_tg_wire builds it: a mark is cleared only when Telegram answered Ok (F1)."""

    def wired(self, answer, halted=False):
        made, halt, root = [], threading.Event(), self.root / "wired"
        (root / "talk" / "state").mkdir(parents=True)

        def client(getter, chat):
            made.append(tw.FakeClient(getter, chat, send=lambda: answer[0]))
            return made[-1]
        slot = talk_tg_wire.build(root, tw.cfg(), tw.Reader(), keyed=local_service.KeyedFile, clock=tw.NOW,
                                  client=client, halt=halt)["tg_inbox"]
        self.addCleanup(slot.close)
        if halted:
            halt.set()
        return slot._worker._send, made

    def fail(self, send):
        self.q.put(1, doc(1))
        w = self.worker(Client(down=telegram_client.Failed("timeout")))
        w._send = send
        w.step()
        return w

    def kept(self, answer):
        send, made = self.wired([answer])
        w = self.fail(send)
        self.assertEqual((w.counts["lines"], w.counts["line_errors"]), (0, 1))
        self.assertEqual(self.left(*NOTICE), ["1"])
        self.assertEqual(len(made[0].sends()), 1)

    def test_a_failed_answer_keeps_the_mark(self):
        self.kept(telegram_client.Failed("timeout"))

    def test_a_refused_answer_keeps_the_mark(self):
        self.kept(telegram_client.Refused("bad_request"))

    def test_a_stop_time_refusal_keeps_the_mark(self):
        send, made = self.wired([telegram_client.Ok({})], halted=True)
        w = self.fail(send)
        self.assertEqual(w.counts["line_errors"], 1)
        self.assertEqual(self.left(*NOTICE), ["1"])
        self.assertEqual(made[0].sends(), [])

    def test_an_ok_answer_clears_the_mark_and_replays_a_kept_one(self):
        answer = [telegram_client.Refused("bad_request")]
        send, made = self.wired(answer)
        self.fail(send)
        self.assertEqual(self.left(*NOTICE), ["1"])
        answer[0] = telegram_client.Ok({})
        w = self.worker()
        w._send = send
        w.step()
        self.assertEqual(w.counts["lines"], 1)
        self.assertEqual(self.left(*NOTICE), [])
        self.assertEqual(len(made[0].sends()), 2)


@unittest.skipUnless(os.name == "nt", "a junction is a Windows link")
class SwappedFolderTest(Base):
    """F2: a mark folder swapped for a junction after the lstat walk is never written or removed through."""

    def test_nothing_is_removed_or_written_through_a_swapped_folder(self):
        import _winapi
        outside, folder = self.root / "outside", self.root.joinpath(*NOTICE)
        outside.mkdir()
        (outside / "1").write_bytes(b"x")  # _mark would remove and recreate it
        (outside / "7").write_bytes(b"")  # _replay would remove it: entry 7 is not failed
        _winapi.CreateJunction(str(outside), str(folder))
        self.addCleanup(os.rmdir, folder)  # the junction only, before the temp root goes
        self.q.put(1, doc(1))
        self.q.put(7, doc(7))
        w = self.worker(Client(down=telegram_client.Failed("timeout")))
        w._real = lambda path, make=False: True  # the swap lands after the walk's check
        w.step()
        self.assertEqual(self.lines, [work.FILE_LINE])  # unmarked: the line is still sent now
        self.assertEqual(sorted(os.listdir(outside)), ["1", "7"])
        self.assertEqual((outside / "1").read_bytes(), b"x")


if __name__ == "__main__":
    unittest.main()
