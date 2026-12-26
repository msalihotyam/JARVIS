import dataclasses
import os
import random
import stat
import subprocess
import sys
import tempfile
import threading
import unicodedata
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import job_registry as jr
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]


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
        self.assertEqual(jr.KINDS, ("brain_turn", "speech", "dictation", "phone_media", "send_to_phone", "conveyor_slice", "work_run"))
        self.assertEqual(jr.STATES, ("running", "scheduled", "done", "failed", "stopping", "stopped", "stop_failed",
                                     "queued", "unknown_outcome"))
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

    def test_queued_job_is_never_in_running(self):  # AC2VIEW1
        waiting = [job("w2", state="queued", started=5), job("w3", state="queued", started=3),
                   job("w1", state="queued", started=5)]
        view = jr.build_view([job("r", started=1), *waiting, job("d", state="done", stoppable=False, ended=9)])
        self.assertEqual([j.id for j in view.running], ["r"])
        self.assertEqual([j.id for j in view.done], ["d"])
        self.assertEqual([j.id for j in view.queued], ["w3", "w1", "w2"])
        self.assertEqual((view.scheduled, view.scheduled_hidden), ((), True))
        self.assertEqual(jr.build_view([job("r")]).queued, ())

    def test_queued_job_has_no_end(self):  # AC2VIEW1
        self.assertIs(type(made(state="queued")), jr.Job)
        self.assertIs(type(made(state="queued", ended=5)), jr.Refused)

    def test_scheduled_is_empty_and_hidden(self):  # A5 Zamanlanmış (C6, K41)
        view = jr.build_view([job("a"), job("b", state="done", ended=2)])
        self.assertEqual(view.scheduled, ())
        self.assertIs(view.scheduled_hidden, True)

    def test_view_is_an_immutable_value_without_store(self):  # setups: windows only read
        view = jr.build_view([job("a")])
        with self.assertRaises(dataclasses.FrozenInstanceError):
            view.running = ()
        self.assertEqual([f.name for f in dataclasses.fields(view)], ["running", "done", "scheduled", "scheduled_hidden", "queued"])
        self.assertIsInstance(view.running, tuple)


class StopMarkTests(unittest.TestCase):
    TREE = [job("root", stoppable=True), job("kid", parent="root", stoppable=True, started=2),
            job("fixed", stoppable=False), job("old", state="done", ended=5)]

    def test_child_stop_marks_the_root(self):  # A6
        store = FakeStore()
        self.assertEqual(jr.request_stop(self.TREE, "kid", store), "root")
        self.assertEqual(store.load(), {"root"})

    def test_queued_job_can_be_cancelled(self):  # AC2VIEW1
        store = FakeStore()
        self.assertEqual(jr.request_stop([job("q", state="queued")], "q", store), "q")
        self.assertEqual(len(store.marks), 1)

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

    def test_concurrent_thread_appends_keep_every_mark(self):  # JOBREG1FIX F1 / V1
        want = {f"t{t}-{i}" for t in range(8) for i in range(40)}
        stores = [jr.FileStopMarkStore(self.dir) for _ in range(8)]
        results = []
        threads = [
            threading.Thread(target=lambda s=s, t=t: results.extend(s.append(f"t{t}-{i}") for i in range(40)))
            for t, s in enumerate(stores)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(results, [None] * 320)
        self.assertEqual(self.store.load(), want)
        self.assertEqual(self.store.corrupt, 0)

    def test_concurrent_process_appends_keep_every_mark(self):  # F1 / V2, V3 (all race to create the file)
        code = (
            "import sys\nfrom jarvis import job_registry as jr\n"
            "s = jr.FileStopMarkStore(sys.argv[1])\n"
            "sys.exit(sum(s.append(f'{sys.argv[2]}-{i}') is not None for i in range(30)))\n"
        )
        procs = [
            subprocess.Popen([sys.executable, "-c", code, str(self.dir), f"p{n}"], cwd=ROOT) for n in range(3)
        ]
        self.assertEqual([p.wait(timeout=120) for p in procs], [0, 0, 0])
        self.assertEqual(self.store.load(), {f"p{n}-{i}" for n in range(3) for i in range(30)})
        self.assertEqual(self.store.corrupt, 0)

    def test_hardlinked_file_is_refused(self):  # JOBREG1FIX F3 / V8
        victim = self.dir / "victim.txt"
        victim.write_bytes(b"keep\n")
        os.link(victim, self.file)
        self.assertEqual(self.store.append("hl"), jr.Refused("not a plain file"))
        self.assertEqual(self.store.load(), jr.Refused("not a plain file"))
        self.assertEqual(victim.read_bytes(), b"keep\n")

    def test_truncation_during_append_is_refused(self):  # JOBREG1FIX F1 / V9
        self.file.write_bytes(b'{"root":"a"}\n')
        real = os.fsync

        def truncate_then_fsync(fd):
            real(fd)
            os.ftruncate(fd, 5)  # a writer that ignores the lock

        with mock.patch.object(jr.os, "fsync", truncate_then_fsync):
            self.assertEqual(self.store.append("c"), jr.Refused("io"))

    def test_unlock_failure_keeps_a_durable_write(self):  # JOBREG1FIX F1 / V10
        if not jr.msvcrt:
            self.skipTest("Windows byte-range lock only")
        real = jr.msvcrt.locking

        def locking(fd, mode, n):
            if mode == jr.msvcrt.LK_UNLCK:
                raise OSError("unlock")
            return real(fd, mode, n)

        with mock.patch.object(jr.msvcrt, "locking", locking):
            self.assertIsNone(self.store.append("u1"))
        self.assertEqual(self.store.load(), {"u1"})

    def _sized(self, size, last):
        self.file.write_bytes(b"")
        os.truncate(self.file, size)  # sparse, never a real large write (C11)
        with open(self.file, "r+b") as f:
            f.seek(size - 1)
            f.write(last)

    def test_append_never_grows_past_the_cap(self):  # F2 / V4
        line = len(b'{"root":"b"}\n')
        self._sized(jr.FILE_CAP - line, b"\n")
        self.assertIsNone(self.store.append("b"))  # lands exactly on the cap
        self.assertEqual(self.file.stat().st_size, jr.FILE_CAP)
        self.assertIn("b", self.store.load())
        self.assertEqual(self.store.append("c"), jr.Refused("too large"))
        self.assertEqual(self.file.stat().st_size, jr.FILE_CAP)
        self._sized(jr.FILE_CAP - line, b"x")  # the torn-tail newline counts too
        self.assertEqual(self.store.append("b"), jr.Refused("too large"))
        self.assertEqual(self.file.stat().st_size, jr.FILE_CAP - line)
        self.assertNotIsInstance(self.store.load(), jr.Refused)

    def test_file_swapped_after_lstat_is_refused(self):  # F3 / V5
        self.file.write_bytes(b'{"root":"a"}\n')
        other = self.dir / "other"
        other.write_bytes(b"")
        real = os.lstat
        with mock.patch.object(jr.os, "lstat", side_effect=lambda p: real(other)):
            self.assertEqual(self.store.append("b"), jr.Refused("not a plain file"))
            self.assertEqual(self.store.load(), jr.Refused("not a plain file"))
        self.assertEqual(self.file.read_bytes(), b'{"root":"a"}\n')

    def test_link_planted_after_missing_lstat_is_not_followed(self):  # F3 / V6
        self.file.write_bytes(b'{"root":"a"}\n')  # stands in for a link created between lstat and open
        with mock.patch.object(jr.os, "lstat", side_effect=FileNotFoundError):
            self.assertEqual(self.store.append("b"), jr.Refused("io"))
        self.assertEqual(self.file.read_bytes(), b'{"root":"a"}\n')

    def test_non_plain_handle_is_refused(self):  # F3 / V7
        self.file.write_bytes(b'{"root":"a"}\n')
        real = os.lstat(self.file)
        fakes = [
            SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0, st_ino=real.st_ino, st_dev=real.st_dev),
            SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400, st_ino=real.st_ino, st_dev=real.st_dev),
        ]
        for fake in fakes:
            with mock.patch.object(jr.os, "fstat", return_value=fake):
                self.assertEqual(self.store.append("b"), jr.Refused("not a plain file"))
                self.assertEqual(self.store.load(), jr.Refused("not a plain file"))
        self.assertEqual(self.file.read_bytes(), b'{"root":"a"}\n')
        self.file.unlink()  # every refused handle was closed, or Windows refuses the delete


class JobRegHardTests(unittest.TestCase):
    """JOBREGHARD1: a torn tail never becomes a mark; marks and corruption come from one read."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.file = self.dir / "job_stops.jsonl"
        self.store = jr.FileStopMarkStore(self.dir)

    def test_torn_tail_without_newline_never_becomes_a_mark(self):  # A1 / N1
        self.file.write_bytes(b'{"root":"a"}')  # a complete-looking record whose newline was lost
        self.assertIsNone(self.store.append("b"))
        self.assertEqual(self.file.read_bytes(), b'{"root":"a"}\xff\n{"root":"b"}\n')
        self.assertEqual(self.store.load(), {"b"})
        self.assertEqual(self.store.corrupt, 1)
        self.assertEqual(self.store.load_counted(), ({"b"}, 1))

        def check(value):
            tail = value.encode("ascii", "replace").replace(b"\n", b"")
            if not tail:
                return
            self.file.write_bytes(b'{"root":"a"}\n' + tail)
            self.assertIsNone(self.store.append("b"))
            self.assertEqual(self.store.load_counted(), ({"a", "b"}, 1))
        each(self, [*HOSTILE_JSON, '{"root":"c"}'], check)

    def test_load_counted_reads_together_without_shared_counter(self):  # A2
        self.assertEqual(self.store.load_counted(), (set(), 0))  # absent file
        self.file.write_bytes(b'{"root":"a"}\ngarbage\n{"root":"b"}\n{"ro')
        self.store.corrupt = 7
        self.assertEqual(self.store.load_counted(), ({"a", "b"}, 2))
        self.assertEqual(self.store.corrupt, 7)  # load_counted never touches the shared counter
        self.assertEqual(self.store.load(), {"a", "b"})
        self.assertEqual(self.store.corrupt, 2)  # load() keeps its contract
        self.file.unlink()
        self.file.mkdir()
        self.assertEqual(self.store.load_counted(), jr.Refused("not a plain file"))
        self.assertEqual(self.store.load(), jr.Refused("not a plain file"))
        self.assertEqual(self.store.corrupt, 0)


class _FakeTime:
    """Injected clock: sleep() only advances monotonic(); nothing waits in real time."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if len(self.sleeps) > 100_000:
            raise AssertionError("no deadline: the lock loop never gives up")  # fail, never hang the suite


class LockDeadlineTests(unittest.TestCase):
    def test_after_the_block_the_thread_has_its_earlier_deadline_back(self):
        def end():
            return getattr(jr._waits, "end", None)
        self.assertIsNone(end())
        with jr._lock_deadline(9.0):
            with self.assertRaises(ValueError), jr._lock_deadline(5.0):
                self.assertEqual(end(), 5.0)
                raise ValueError("x")
            self.assertEqual(end(), 9.0)
        self.assertIsNone(end())


class LockWaitTests(unittest.TestCase):
    """JOBLOCKWAIT1: the Windows lock polls LK_NBLCK until LOCK_WAIT_S instead of LK_LOCK's 10 fixed tries."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.fd = os.open(self.dir / "lockfile", os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        self.addCleanup(os.close, self.fd)
        self.clock = _FakeTime()
        self.calls = []
        # replace jr's time binding only: the real time module stays untouched for every other user
        patcher = mock.patch.object(jr, "time", SimpleNamespace(monotonic=self.clock.monotonic, sleep=self.clock.sleep))
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_msvcrt(self, fails, error=lambda: PermissionError(13, "Permission denied")):
        """fails(call_index) -> True when that locking() call should fail (default: a lock violation)."""

        def locking(fd, mode, nbytes):
            self.calls.append((mode, os.lseek(fd, 0, os.SEEK_CUR), nbytes))
            if mode != 0 and fails(len(self.calls) - 1):
                raise error()

        fake = SimpleNamespace(LK_UNLCK=0, LK_LOCK=1, LK_NBLCK=2, LK_RLCK=3, LK_NBRLCK=4, locking=locking)
        return mock.patch.object(jr, "msvcrt", fake)

    def test_more_than_ten_failures_then_success_takes_the_lock(self):
        with self.fake_msvcrt(lambda i: i < 15):
            self.assertIsNone(jr._lock(self.fd))
        self.assertEqual(len(self.calls), 16)
        self.assertEqual(set(self.calls), {(2, jr._LOCK_AT, 1)})  # always LK_NBLCK, re-seeked to the lock byte
        self.assertEqual(len(self.clock.sleeps), 15)
        self.assertTrue(all(0.01 <= s <= 0.05 for s in self.clock.sleeps))

    def test_a_non_contention_error_fails_at_once_without_waiting(self):
        with self.fake_msvcrt(lambda i: True, error=lambda: OSError(22, "Invalid argument")):
            with self.assertRaises(OSError) as caught:
                jr._lock(self.fd)
        self.assertNotIsInstance(caught.exception, PermissionError)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.clock.sleeps, [])

    def test_a_lock_freed_just_before_the_deadline_is_still_taken(self):
        start = self.clock.now
        with self.fake_msvcrt(lambda i: self.clock.now < start + jr.LOCK_WAIT_S - 0.1):
            self.assertIsNone(jr._lock(self.fd))
        self.assertGreater(len(self.calls), 10)

    def test_always_failing_raises_oserror_at_the_deadline(self):
        start = self.clock.now
        with self.fake_msvcrt(lambda i: True):
            with self.assertRaises(OSError):
                jr._lock(self.fd)
        self.assertEqual(jr.LOCK_WAIT_S, 30)
        self.assertGreaterEqual(self.clock.now, start + jr.LOCK_WAIT_S)  # never gives up early
        self.assertLess(self.clock.now, start + jr.LOCK_WAIT_S + 0.05)  # nor long after
        self.assertEqual(len(self.calls), len(self.clock.sleeps) + 1)
        self.assertEqual({c[0] for c in self.calls}, {2})

    def test_append_maps_the_deadline_to_a_refusal_and_writes_nothing(self):
        store = jr.FileStopMarkStore(self.dir)
        with self.fake_msvcrt(lambda i: True):
            self.assertEqual(store.append("root-1"), jr.Refused("io"))
        self.assertEqual((self.dir / jr.STOPS_FILE).read_bytes(), b"")
        self.assertNotIn(0, {c[0] for c in self.calls})  # a lock never taken is never released
        with self.fake_msvcrt(lambda i: False):
            self.assertIsNone(store.append("root-1"))
        self.assertEqual(store.load(), {"root-1"})

    def test_lock_byte_and_unlock_are_unchanged(self):
        self.assertEqual(jr._LOCK_AT, jr.FILE_CAP + jr.LINE_CAP)
        with self.fake_msvcrt(lambda i: False):
            jr._unlock(self.fd)
        self.assertEqual(self.calls, [(0, jr._LOCK_AT, 1)])
        self.assertEqual(self.clock.sleeps, [])

    def test_posix_flock_path_is_unchanged(self):
        flock = mock.Mock()
        fcntl = SimpleNamespace(LOCK_EX=2, flock=flock)
        with mock.patch.object(jr, "msvcrt", None), mock.patch.object(jr, "fcntl", fcntl, create=True):
            jr._lock(self.fd)
        flock.assert_called_once_with(self.fd, 2)
        self.assertEqual(self.clock.sleeps, [])

    def test_four_processes_append_without_loss(self):
        code = ("import sys\nfrom jarvis import job_registry as jr\n"
                "s = jr.FileStopMarkStore(sys.argv[1])\n"
                "sys.exit(sum(s.append(f'{sys.argv[2]}-{i}') is not None for i in range(60)))\n")
        procs = [subprocess.Popen([sys.executable, "-c", code, str(self.dir), f"p{n}"], cwd=ROOT) for n in range(4)]
        self.assertEqual([p.wait(timeout=300) for p in procs], [0, 0, 0, 0])
        store = jr.FileStopMarkStore(self.dir)
        self.assertEqual(store.load(), {f"p{n}-{i}" for n in range(4) for i in range(60)})
        self.assertEqual(store.corrupt, 0)


# Prepended to every child: exit 97 on any network use, on any write outside the temp dir (argv[1]),
# and on any open of a jarvis.db, of <repo>/data or of a talk/state path. os._exit so nothing can swallow it.
# ctypes and sqlite3 are allowed only while jarvis is imported here; any later use exits 97.
_GUARD = (
    "import os, sys\nsys.dont_write_bytecode = True\n"
    "_T = os.path.realpath(sys.argv[1])\n_D = os.path.realpath(os.path.join(os.getcwd(), 'data'))\n"
    "def _no(why):\n    os.write(2, ('GUARD ' + why + '\\n').encode())\n    os._exit(97)\n"
    "_A = []\n"
    "def _hook(ev, a):\n"
    "    if ev == 'sqlite3.connect' and (_A or a[0] != ':memory:'):  # import: jarvis.memory's fts5 probe\n"
    "        _no(ev)\n"
    "    if _A and ev.startswith('ctypes.'):  # import: jarvis loads kernel32/ntdll\n"
    "        _no(ev)\n"
    "    if ev.startswith('socket.') or ev in ('subprocess.Popen', 'os.system', 'os.startfile',\n"
    "            'os.posix_spawn', 'os.spawn', 'os.exec', 'urllib.Request', 'os.chdir'):\n"
    "        _no(ev)\n"
    "    if ev in ('os.remove', 'os.rename', 'os.mkdir', 'os.rmdir', 'os.truncate', 'os.chmod', 'os.link',\n"
    "              'os.symlink', 'os.utime', 'os.chown', 'os.mknod', 'os.mkfifo', 'os.setxattr',\n"
    "              'os.removexattr', 'shutil.copyfile', 'shutil.move', 'shutil.rmtree'):\n"
    "        for x in a:\n"
    "            if isinstance(x, (str, bytes, os.PathLike)) and not os.path.realpath(os.fsdecode(x)).startswith(_T + os.sep):\n"
    "                _no(ev)\n"
    "    if ev != 'open' or not isinstance(a[0], (str, bytes, os.PathLike)):\n        return\n"
    "    p = os.path.realpath(os.fsdecode(a[0]))\n    parts = os.path.normcase(p).split(os.sep)\n"
    "    if parts[-1] == 'jarvis.db' or p == _D or p.startswith(_D + os.sep) or any(\n"
    "            parts[i:i + 2] == ['talk', 'state'] for i in range(len(parts))):\n        _no(p)\n"
    "    flags = a[2] if isinstance(a[2], int) else 0\n"
    "    write = any(c in a[1] for c in 'wax+') if isinstance(a[1], str) else False\n"
    "    write = write or bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC))\n"
    "    if write and not p.startswith(_T + os.sep):\n        _no(p)\n"
    "sys.addaudithook(_hook)\nfrom jarvis import job_registry\n_A.append(1)\n")
_HOLDER = (
    "import os, sys\nfrom jarvis import job_registry as jr\n"
    "fd = jr._open_plain(os.path.join(sys.argv[1], jr.STOPS_FILE), os.O_RDWR | os.O_APPEND | os.O_CREAT)\n"
    "jr._lock(fd)\nprint('held', flush=True)\nsys.stdin.readline()\n"
    "jr._unlock(fd)\nos.close(fd)\n")
_WAITER = (
    "import sys, time\nfrom jarvis import job_registry as jr\n"
    "s = jr.FileStopMarkStore(sys.argv[1])\nprint('go', flush=True)\n"
    "t = time.monotonic()\nr = s.append('w')\nprint(time.monotonic() - t, flush=True)\n"
    "sys.exit(r is not None)\n")


def _reap(p):
    if p.poll() is None:
        p.kill()
    p.wait()
    for stream in (p.stdin, p.stdout):
        if stream:
            stream.close()


class LockContentionTests(unittest.TestCase):
    """Real processes: one holds the job-file lock, a second must wait for it, not fail at once."""

    HOLD = 1.5
    SLACK = 0.5

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def _spawn(self, code):
        p = subprocess.Popen([sys.executable, "-c", _GUARD + code, self.dir], cwd=ROOT, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(_reap, p)  # LIFO: every child is killed and waited before the temp dir goes
        return p

    def _line(self, p):
        got = []
        t = threading.Thread(target=lambda: got.append(p.stdout.readline()), daemon=True)
        t.start()
        t.join(120)
        return got[0].strip() if got else ""

    def test_second_process_waits_for_the_held_lock_then_appends(self):
        holder = self._spawn(_HOLDER)
        self.assertEqual(self._line(holder), "held")
        waiter = self._spawn(_WAITER)
        self.assertEqual(self._line(waiter), "go")
        threading.Event().wait(self.HOLD)
        # The lock is still held: nothing may have been written and the waiter must not have given up.
        self.assertEqual(jr.FileStopMarkStore(self.dir).load(), set())
        self.assertIsNone(waiter.poll())
        holder.stdin.write("release\n")
        holder.stdin.flush()
        self.assertEqual(holder.wait(timeout=120), 0)
        out, _ = waiter.communicate(timeout=120)
        self.assertEqual(waiter.returncode, 0)
        self.assertGreaterEqual(float(out.strip()), self.HOLD - self.SLACK)  # lower bound only: load only adds
        self.assertEqual(jr.FileStopMarkStore(self.dir).load(), {"w"})

    def _guarded(self, code):
        p = self._spawn(code)
        p.stdin.close()
        return p.wait(timeout=120)

    def test_child_guard_stops_network_live_paths_and_writes_outside_the_temp_dir(self):
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        # Positive control: a write inside the temp dir passes the guard.
        self.assertEqual(self._guarded("open(os.path.join(sys.argv[1], 'ok'), 'w').close()\n"), 0)
        # A broken guard never reaches a live file here: every refused path is fake, missing or in a temp dir.
        for name, code in (
                ("socket", "import socket\nsocket.socket()\n"),
                ("getaddrinfo", "import socket\nsocket.getaddrinfo('localhost', 80)\n"),
                ("write elsewhere", "open(os.path.join(%r, 'x'), 'w')\n" % other.name),
                ("os.open elsewhere", "os.open(os.path.join(%r, 'x'), os.O_RDWR | os.O_CREAT)\n" % other.name),
                ("jarvis.db name", "open(os.path.join(sys.argv[1], 'jarvis.db'), 'a')\n"),
                ("data read", "open(os.path.join('data', 'joblocktest1-ps-missing'), 'rb')\n"),
                ("sqlite3", "import sqlite3\nsqlite3.connect(os.path.join(sys.argv[1], 'x.sqlite'))\n"),
                ("subprocess", "import subprocess\nsubprocess.Popen([sys.executable, '-c', 'pass']).wait()\n"),
                ("remove elsewhere", "os.remove(os.path.join(%r, 'missing'))\n" % other.name),
                ("talk/state", "os.open(os.path.join(sys.argv[1], 'talk', 'state', 'x'), os.O_RDONLY)\n"),
                ("sqlite3 :memory: after import (ATTACH/VACUUM INTO)", "import sqlite3\nsqlite3.connect(':memory:')\n"),
                ("ctypes", "import ctypes\nctypes.string_at(id(0), 1)\n"),
                ("utime elsewhere", "os.utime(os.path.join(%r, 'missing'))\n" % other.name),
                ("chdir", "os.chdir(sys.argv[1])\n"),
                ("O_TRUNC elsewhere", "os.open(os.path.join(%r, 'x'), os.O_RDONLY | os.O_TRUNC)\n" % other.name)):
            with self.subTest(name):
                self.assertEqual(self._guarded(code), 97)


class PosixFlockTests(unittest.TestCase):
    """The POSIX branch of _lock on every OS (CI is Windows): a blocking flock(LOCK_EX), released by close."""

    def test_append_blocks_in_flock_until_the_holder_releases(self):
        held = threading.Lock()
        held.acquire()  # another process holds the flock
        entered = threading.Event()
        ops = []

        def flock(fd, op):
            # the job file itself, still empty: nothing is read or written before the lock is taken
            st, path = os.fstat(fd), os.path.join(tmp.name, jr.STOPS_FILE)
            ops.append((op, os.path.samestat(st, os.stat(path)), st.st_size))
            entered.set()
            if not held.acquire(blocking=not op & fake.LOCK_NB):
                raise BlockingIOError(11, "Resource temporarily unavailable")
            held.release()

        fake = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=flock)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store, result = jr.FileStopMarkStore(tmp.name), []
        with mock.patch.object(jr, "msvcrt", None), mock.patch.object(jr, "fcntl", fake, create=True):
            t = threading.Thread(target=lambda: result.append(store.append("w")), daemon=True)
            t.start()
            self.assertTrue(entered.wait(120))
            self.assertEqual(jr.FileStopMarkStore(tmp.name).load(), set())
            self.assertTrue(t.is_alive())  # blocked inside flock, not refused
            held.release()
            t.join(120)
        self.assertFalse(t.is_alive())
        self.assertEqual(result, [None])
        self.assertEqual(ops, [(fake.LOCK_EX, True, 0)])  # blocking, and no LOCK_UN: close releases it
        self.assertEqual(jr.FileStopMarkStore(tmp.name).load(), {"w"})

    def test_flock_error_refuses_with_io_and_writes_nothing(self):
        def flock(fd, op):
            raise OSError(5, "Input/output error")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=flock)
        with mock.patch.object(jr, "msvcrt", None), mock.patch.object(jr, "fcntl", fake, create=True):
            self.assertEqual(jr.FileStopMarkStore(tmp.name).append("w"), jr.Refused("io"))
        self.assertEqual(jr.FileStopMarkStore(tmp.name).load(), set())


if __name__ == "__main__":
    unittest.main()
