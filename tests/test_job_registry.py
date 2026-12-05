import dataclasses
import os
import random
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from jarvis import job_registry as jr
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each


def job(id="a", kind="speech", title="t", state="running", parent=None, stoppable=True, started=1, ended=None):
    return jr.Job(id, kind, title, state, parent, stoppable, started, ended)


def made(**kw):
    base = dict(id="a", kind="speech", title="t", state="running", parent=None, stoppable=True, started=1, ended=None)
    base.update(kw)
    return jr.make_job(**base)


class FakeStore:
    def __init__(self, fail=None):
        self.marks, self.fail = [], fail

    def append(self, root_id):
        if self.fail == "raise":
            raise OSError("disk")
        if self.fail == "refuse":
            return jr.Refused("full")
        self.marks.append(root_id)
        return None

    def load(self):
        return set(self.marks)


class KindAndStateTests(unittest.TestCase):
    def test_enums_are_exact(self):  # A1, A2
        self.assertEqual(jr.KINDS, ("brain_turn", "speech", "dictation", "phone_media", "send_to_phone", "conveyor_slice"))
        self.assertEqual(jr.STATES, ("running", "scheduled", "done", "failed", "stopping", "stopped", "stop_failed"))
        for kind in jr.KINDS:
            self.assertIsInstance(made(kind=kind), jr.Job)

    def test_unknown_kind_is_refused(self):  # N1
        for kind in ("Speech", "speech ", "phone", "", None, 1, ["speech"]):
            self.assertEqual(made(kind=kind), jr.Refused("unknown kind"))
        each(self, HOSTILE_TEXT, lambda v: self.assertEqual(made(kind=v), jr.Refused("unknown kind")))

    def test_unknown_state_is_refused(self):
        for state in ("Running", "paused", None, 0):
            self.assertEqual(made(state=state), jr.Refused("unknown state"))

    def test_scheduled_refused_without_scheduling_source(self):  # A5 / K41
        self.assertEqual(jr.SCHEDULING_KINDS, frozenset())
        for kind in jr.KINDS:
            self.assertEqual(made(kind=kind, state="scheduled"), jr.Refused("no scheduling source"))


class JobRecordTests(unittest.TestCase):
    def test_record_is_frozen_with_spec_fields(self):  # A3
        self.assertEqual([f.name for f in dataclasses.fields(jr.Job)],
                         ["id", "kind", "title", "state", "parent", "stoppable", "started", "ended"])
        record = made(title="x" * 120)
        self.assertIsInstance(record, jr.Job)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            record.title = "y"
        self.assertTrue(dataclasses.is_dataclass(jr.Refused) and jr.Refused.__dataclass_params__.frozen)

    def test_title_bounds_and_controls(self):  # N3
        self.assertIsInstance(made(title="x" * 120), jr.Job)
        for title in ("x" * 121, "a\nb", "a\rb", "a\tb", "", None, b"t"):
            self.assertEqual(made(title=title), jr.Refused("bad title"))

    def test_hostile_titles_never_raise(self):
        def check(value):
            result = made(title=value)
            if any(unicodedata.category(ch)[0] == "C" for ch in value) or len(value) > 120:
                self.assertEqual(result, jr.Refused("bad title"))
            else:
                self.assertTrue(result == jr.Refused("bad title") or result.title == value)
        each(self, HOSTILE_TEXT, check)

    def test_invisible_titles_are_refused(self):
        for title in ("a\u202eb", "a\u200bb", "\ufeffa", "a\u034fb", "a\u180bb", "a\ufe0fb", "a\u3164b"):
            self.assertEqual(made(title=title), jr.Refused("bad title"))

    def test_hostile_times_are_refused(self):
        each(self, HOSTILE_NUMBERS, lambda v: self.assertEqual(made(started=v), jr.Refused("bad started")))
        each(self, HOSTILE_NUMBERS, lambda v: self.assertEqual(made(state="done", ended=v), jr.Refused("bad ended")))
        self.assertEqual(made(started=-1), jr.Refused("bad started"))

    def test_ended_matches_state(self):
        self.assertEqual(made(state="done", started=5, ended=4), jr.Refused("bad ended"))
        self.assertEqual(made(state="running", ended=9), jr.Refused("bad ended"))
        self.assertIsInstance(made(state="stopped", started=5, ended=5), jr.Job)

    def test_hostile_ids_and_flags_are_refused(self):
        each(self, HOSTILE_TEXT, lambda v: self.assertEqual(made(id=v), jr.Refused("bad id")))
        each(self, HOSTILE_TEXT, lambda v: self.assertEqual(made(parent=v), jr.Refused("bad parent")))
        self.assertEqual(made(id="x" * 65), jr.Refused("bad id"))
        for flag in (1, 0, None, "true"):
            self.assertEqual(made(stoppable=flag), jr.Refused("bad stoppable"))


class TreeTests(unittest.TestCase):
    def test_missing_parent_is_refused(self):  # A4
        self.assertEqual(jr.build_view([job("b", parent="ghost")]), jr.Refused("missing parent"))

    def test_own_ancestor_is_refused(self):  # N2
        self.assertEqual(made(id="a", parent="a"), jr.Refused("cycle"))
        self.assertEqual(jr.build_view([job("a", parent="a")]), jr.Refused("cycle"))
        ring = [job("a", parent="c"), job("b", parent="a"), job("c", parent="b")]
        self.assertEqual(jr.build_view(ring), jr.Refused("cycle"))
        self.assertEqual(jr.request_stop(ring, "a", FakeStore()), jr.Refused("cycle"))

    def test_duplicate_and_unvalidated_records_are_refused(self):
        self.assertEqual(jr.build_view([job("a"), job("a")]), jr.Refused("duplicate id"))
        self.assertEqual(jr.build_view([job(title="a\nb")]), jr.Refused("bad title"))
        self.assertEqual(jr.build_view(["a"]), jr.Refused("not a job"))
        self.assertEqual(jr.build_view(None), jr.Refused("not a job list"))
        each(self, HOSTILE_NUMBERS, lambda v: self.assertIsInstance(jr.build_view([v]), jr.Refused))


class ViewOrderTests(unittest.TestCase):
    def test_running_by_started_ascending(self):  # A5 Sürüyor
        jobs = [job("c", started=3), job("a", started=1, state="stopping"), job("b", started=2, state="stop_failed")]
        self.assertEqual([j.id for j in jr.build_view(jobs).running], ["a", "b", "c"])

    def test_done_is_last_twenty_by_ended_descending(self):  # A5 Bitti
        jobs = [job(f"j{i:02}", state=("done", "failed", "stopped")[i % 3], started=0, ended=i) for i in range(25)]
        done = jr.build_view(jobs).done
        self.assertEqual(len(done), 20)
        self.assertEqual([j.ended for j in done], list(range(24, 4, -1)))

    def test_order_is_deterministic_on_ties(self):
        jobs = [job(f"r{i}", started=7) for i in range(6)] + [job(f"d{i}", state="done", started=0, ended=3) for i in range(6)]
        first = jr.build_view(jobs)
        rng = random.Random(4)
        for _ in range(5):
            rng.shuffle(jobs)
            self.assertEqual(jr.build_view(jobs), first)
        self.assertEqual([j.id for j in first.running], [f"r{i}" for i in range(6)])

    def test_scheduled_is_empty_and_hidden(self):  # A5 Zamanlanmış (C6, K41)
        view = jr.build_view([job("a"), job("b", state="done", ended=2)])
        self.assertEqual(view.scheduled, ())
        self.assertIs(view.scheduled_hidden, True)

    def test_view_is_an_immutable_value_without_store(self):  # setups: windows only read
        view = jr.build_view([job("a")])
        with self.assertRaises(dataclasses.FrozenInstanceError):
            view.running = ()
        self.assertEqual([f.name for f in dataclasses.fields(view)], ["running", "done", "scheduled", "scheduled_hidden"])
        self.assertIsInstance(view.running, tuple)


class StopMarkTests(unittest.TestCase):
    TREE = [job("root", stoppable=True), job("kid", parent="root", stoppable=True, started=2),
            job("fixed", stoppable=False), job("old", state="done", ended=5)]

    def test_child_stop_marks_the_root(self):  # A6
        store = FakeStore()
        self.assertEqual(jr.request_stop(self.TREE, "kid", store), "root")
        self.assertEqual(store.load(), {"root"})

    def test_refusals_append_nothing(self):
        store = FakeStore()
        self.assertEqual(jr.request_stop(self.TREE, "fixed", store), jr.Refused("not stoppable"))
        self.assertEqual(jr.request_stop(self.TREE, "old", store), jr.Refused("not running"))
        self.assertEqual(jr.request_stop(self.TREE, "ghost", store), jr.Refused("unknown job"))
        each(self, HOSTILE_TEXT, lambda v: self.assertEqual(jr.request_stop(self.TREE, v, store), jr.Refused("unknown job")))
        self.assertEqual(store.marks, [])

    def test_store_failure_is_a_refusal(self):
        self.assertEqual(jr.request_stop(self.TREE, "root", FakeStore("raise")), jr.Refused("store failed"))
        self.assertEqual(jr.request_stop(self.TREE, "root", FakeStore("refuse")), jr.Refused("full"))


class FileStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.file = self.dir / "job_stops.jsonl"
        self.store = jr.FileStopMarkStore(self.dir)

    def test_append_fsyncs_and_round_trips(self):  # A7
        self.assertEqual(self.store.load(), set())
        with mock.patch.object(jr.os, "fsync", wraps=os.fsync) as fsync:
            self.assertIsNone(self.store.append("root"))
            self.assertIsNone(self.store.append("x" * 64))
        self.assertEqual(fsync.call_count, 2)
        self.assertEqual(self.store.load(), {"root", "x" * 64})
        self.assertEqual(self.store.corrupt, 0)
        self.assertTrue(all(len(line) <= 128 for line in self.file.read_bytes().splitlines(keepends=True)))

    def test_store_satisfies_the_interface(self):
        self.assertTrue(callable(jr.FileStopMarkStore.append) and callable(jr.FileStopMarkStore.load))
        self.assertEqual(jr.request_stop([job("r")], "r", self.store), "r")
        self.assertEqual(self.store.load(), {"r"})

    def test_corrupt_lines_keep_valid_marks(self):  # N4
        def check(value):
            self.file.write_bytes(b'{"root":"a"}\n' + value.encode("ascii", "replace") + b'\n{"root":"b"}\n')
            self.assertEqual(self.store.load(), {"a", "b"})
            self.assertEqual(self.store.corrupt, 1)
        each(self, HOSTILE_JSON, check)

    def test_byte_level_rejects(self):
        long_ok = b'{"root":"' + b"x" * 200 + b'"}'
        rows = [long_ok, b"\xff\xfe", b"", b'{"root":"a","x":1}', b'{"root":"a\\u202e"}', b'["a"]', '{"root":"İ"}'.encode()]
        self.file.write_bytes(b"\n".join(rows) + b'\n{"root":"ok"}\n{"root":"tor')
        self.assertEqual(self.store.load(), {"ok"})
        self.assertEqual(self.store.corrupt, len(rows) + 1)

    def test_torn_tail_does_not_swallow_next_mark(self):
        self.file.write_bytes(b'{"root":"a"}\n{"ro')
        self.assertIsNone(self.store.append("b"))
        self.assertEqual(self.store.load(), {"a", "b"})
        self.assertEqual(self.store.corrupt, 1)

    def test_bad_ids_and_paths_are_refused(self):
        each(self, HOSTILE_TEXT, lambda v: self.assertEqual(self.store.append(v), jr.Refused("bad id")))
        self.assertFalse(self.file.exists())
        self.file.mkdir()
        self.assertEqual(self.store.load(), jr.Refused("not a plain file"))
        self.assertEqual(self.store.append("a"), jr.Refused("not a plain file"))
        gone = jr.FileStopMarkStore(self.dir / "missing")
        self.assertEqual(gone.append("a"), jr.Refused("io"))
        self.assertEqual(jr.FileStopMarkStore(None).load(), jr.Refused("io"))

    def test_oversize_file_is_refused(self):
        self.file.write_bytes(b'{"root":"a"}\n')
        os.truncate(self.file, jr.FILE_CAP + 1)
        self.assertEqual(self.store.load(), jr.Refused("too large"))
        self.assertEqual(self.store.append("b"), jr.Refused("too large"))


if __name__ == "__main__":
    unittest.main()
