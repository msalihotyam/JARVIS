"""FACEJOBSPOL1: a hostile jobs value never breaks the whole window view.

F5: skipped is an int in 0..MAX_SIZE. F6: present() strips lone surrogates from the jobs value
like the sibling panes; a strip that breaks the JOBVIEW1 shape turns jobs into None.
"""
import copy
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from jarvis.face import port, wire
from tests import adversarial

REMAINING = {"v": 1, "title": "Kalan", "updated": 1700000000,
             "rows": [{"part": "Yuz", "work": "kapi", "status": "acik", "tone": "normal"}]}


def item(**over):
    base = {"id": "j1", "kind": "görev", "title": "Rapor", "state": "sürüyor", "stoppable": True, "parent": None}
    base.update(over)
    return base


def failed(**over):
    return item(**{"id": "j2", "state": "durdurulamadı", "stoppable": False, "reason": "izin yok", **over})


def jobs_value(running=None, done=None, skipped=0):
    return {"skipped": skipped, "running": [item()] if running is None else running,
            "done": [failed()] if done is None else done}


def view(jobs, remaining=None):
    return port.present([], {"ring": "idle"}, "Odak", "yazili", "small", "ok", remaining=remaining, jobs=jobs)


class _Dropped(unittest.TestCase):
    def setUp(self):
        saved = dict(port.DROPPED)
        self.addCleanup(lambda: (port.DROPPED.clear(), port.DROPPED.update(saved)))

    def dropped_by(self, jobs):
        before = port.DROPPED["jobs"]
        result = view(jobs)
        return result, port.DROPPED["jobs"] - before


class SkippedBoundTests(_Dropped):
    def test_huge_or_negative_skipped_is_not_canonical(self):
        def check(value):
            self.assertFalse(port.is_canonical_jobs(jobs_value(skipped=value)))
            result, delta = self.dropped_by(jobs_value(skipped=value))
            self.assertIsNone(result.jobs)
            self.assertEqual(delta, 1)
        adversarial.each(self, [10**100, port.MAX_SIZE + 1, -1, *adversarial.HOSTILE_NUMBERS], check)

    def test_bound_itself_passes(self):
        for value in (0, 7, port.MAX_SIZE):
            self.assertTrue(port.is_canonical_jobs(jobs_value(skipped=value)))


class SurrogateStripTests(_Dropped):
    def assert_encodes(self, result):
        self.assertIsInstance(wire.encode_view("b", 1, result), bytes)

    def test_surrogate_title_still_encodes_and_keeps_other_panes(self):
        jobs = jobs_value(running=[item(title="\ud800x")])
        result, delta = self.dropped_by(jobs)
        self.assert_encodes(result)
        self.assertEqual(result.jobs["running"][0]["title"], "x")
        self.assertEqual(delta, 0)
        with_pane = view(jobs, remaining=REMAINING)
        self.assertIsNotNone(with_pane.remaining)
        self.assertEqual(with_pane.remaining, view(None, remaining=REMAINING).remaining)
        self.assertEqual(with_pane.rows, view(None).rows)
        self.assert_encodes(with_pane)

    def test_surrogate_kind_or_reason_in_running_and_done(self):
        hostile = [t for t in adversarial.HOSTILE_TEXT if type(t) is str and not port._encodes(t)]
        self.assertTrue(hostile)

        def check(text):
            for jobs in (jobs_value(running=[item(kind=text)]), jobs_value(done=[failed(kind=text)]),
                         jobs_value(done=[failed(reason=text)]), jobs_value(done=[item(title=text, state="bitti")])):
                result = view(jobs)
                self.assert_encodes(result)
                self.assertIsNotNone(result.jobs)
                self.assertFalse(port._has_surrogate(result.jobs))
                self.assertTrue(port.is_canonical_jobs(result.jobs))
        adversarial.each(self, hostile, check)

    def test_strip_that_empties_a_kind_drops_jobs(self):
        for jobs in (jobs_value(running=[item(kind="\ud800")]), jobs_value(done=[failed(kind="\udfff")])):
            result, delta = self.dropped_by(jobs)
            self.assertIsNone(result.jobs)
            self.assertEqual(delta, 1)
            self.assert_encodes(result)

    def test_input_is_not_mutated(self):
        jobs = jobs_value(running=[item(title="a\ud800b")])
        kept = copy.deepcopy(jobs)
        view(jobs)
        self.assertEqual(jobs, kept)


class NormalValueTests(_Dropped):
    def test_normal_value_passes_byte_identical(self):
        jobs = jobs_value()
        result, delta = self.dropped_by(jobs)
        self.assertIs(result.jobs, jobs)  # placed as is, so the encoding is what it was before the strip
        self.assertEqual(delta, 0)
        encoded = wire.encode_view("b", 1, result)
        self.assertEqual(encoded, wire.encode_view("b", 1, view(copy.deepcopy(jobs))))
        self.assertIn("Rapor".encode(), encoded)
        self.assertIn("izin yok".encode(), encoded)


class TwoSetupRaceTests(_Dropped):
    def test_local_and_remote_windows_read_the_same_view(self):
        jobs = jobs_value(running=[item(title="\ud800x")], done=[failed(reason="b\udfff")])
        kept = copy.deepcopy(jobs)
        gate = threading.Barrier(2)

        def setup(_name):
            gate.wait(timeout=5)
            return wire.encode_view("b", 1, view(jobs))

        with ThreadPoolExecutor(max_workers=2) as pool:
            local, remote = pool.map(setup, ("predator-local", "nitro-remote"))
        self.assertEqual(local, remote)
        self.assertEqual(jobs, kept)


if __name__ == "__main__":
    unittest.main()
