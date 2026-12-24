"""AC3INBOX1: the per-run correction inbox. Temp files only."""

import json
import os
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

from jarvis import app_home
from jarvis import job_registry as jr
from jarvis import job_sources, work_inbox
from jarvis.work_inbox import Correction, Refused, ack, append, read
from tests.test_work_planner import NOT_PLAIN, generated_forms

RUN = "run-1"


class Str(str):
    pass


def add_row(cid, text="t", run=RUN, **extra):
    return json.dumps({"e": "add", "run": run, "id": cid, "text": text, **extra}).encode("ascii")


def ack_row(cid, run=RUN, **extra):
    return json.dumps({"e": "ack", "run": run, "id": cid, **extra}).encode("ascii")


class InboxCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)  # on Windows this also fails when a handle was left open
        self.tmp = tmp.name
        self.root = os.path.join(tmp.name, "inbox")
        os.mkdir(self.root)

    def path(self, run=RUN):
        return os.path.join(self.root, f"inbox-{run}.jsonl")

    def put(self, *lines, tail=b""):
        with open(self.path(), "ab") as f:
            f.write(b"".join(line + b"\n" for line in lines) + tail)

    def raw(self):
        with open(self.path(), "rb") as f:
            return f.read()

    def ids(self):
        got = read(self.root, RUN)
        self.assertIsInstance(got, tuple, got)
        return [c.id for c in got]


class RefusalTests(InboxCase):
    def test_bad_run_id_cannot_leave_the_root(self):
        bad = ("", ".", "..", "../x", "..\\x", "a/b", "a\\b", "/x", "C:x", "C:\\x", "\\\\host\\share", "x:ads",
               "a.b", "-a", "_a", "a\n", "a\x00", "ı", "a" * 65, None, 5, b"run", ["run"], Str("run"))
        for run in bad:
            with self.subTest(run=run):
                for got in (append(self.root, run, "c1", "t"), read(self.root, run), ack(self.root, run, "c1")):
                    self.assertEqual(got, Refused("bad run id"))
        self.assertEqual(os.listdir(self.tmp), ["inbox"])
        self.assertEqual(os.listdir(self.root), [])
        self.assertIsNone(append(self.root, "a" * 64, "c1", "t"))

    def test_run_id_rule_is_the_one_of_job_sources(self):
        self.assertEqual(work_inbox._RUN_ID.pattern, job_sources._RUN_ID.pattern)
        self.assertEqual(work_inbox._RUN_ID.flags, job_sources._RUN_ID.flags)

    def test_root_must_be_absolute(self):
        for root in ("", ".", "inbox"):
            with self.subTest(root=root):
                for got in (append(root, RUN, "c1", "t"), read(root, RUN), ack(root, RUN, "c1")):
                    self.assertEqual(got, Refused("bad root"))
        for root, why in ((None, "io"), (5, "io"), ("C:\\a\x00b", "bad root") if os.name == "nt" else ("/a\x00b", "io")):
            with self.subTest(root=root):
                for got in (append(root, RUN, "c1", "t"), read(root, RUN), ack(root, RUN, "c1")):
                    self.assertEqual(got, Refused(why))

    def refused_unopened(self, roots):
        """Each root is refused by its shape: nothing is opened, so no share is ever reached."""
        for root in roots:
            with self.subTest(root=root), mock.patch.object(jr, "_open_plain", side_effect=OSError) as opened:
                for got in (append(root, RUN, "c1", "t"), read(root, RUN), ack(root, RUN, "c1")):
                    self.assertEqual(got, Refused("bad root"))
                opened.assert_not_called()

    def test_unc_root_refused(self):
        self.refused_unopened(("\\\\host\\share", "\\\\host\\share\\inbox", "//host/share/inbox", "\\/host\\share\\inbox",
                               "/\\host/share", "\\\\?\\UNC\\host\\share\\inbox", "\\\\?\\" + self.root,
                               "\\\\.\\" + self.root, Path("//host/share/inbox")))

    def test_mapped_network_drive_refused(self):
        for kind in (4, 0, 1, 5, 6):  # a share; unknown, no such drive, a CD and a RAM disk are not trusted either
            with self.subTest(kind=kind), mock.patch.object(app_home, "_drive_type", return_value=kind) as asked:
                self.refused_unopened(("Z:\\inbox", "z:/inbox", "Z:\\", Path("Z:/inbox")))
                self.assertEqual({call.args for call in asked.call_args_list}, {("Z:\\",), ("z:\\",)})
        for kind in (2, 3):
            with self.subTest(kind=kind), mock.patch.object(app_home, "_drive_type", return_value=kind):
                self.assertEqual(read(self.root, RUN), ())

    def test_no_root_but_a_plain_local_one_reaches_a_file_call(self):  # PK3INTAKE1FIX F1
        touched = AssertionError("touched")
        with mock.patch.object(app_home, "_drive_type", return_value=3), \
                mock.patch.object(os, "stat", side_effect=touched), mock.patch.object(os, "lstat", side_effect=touched), \
                mock.patch.object(os.path, "realpath", side_effect=touched):
            self.refused_unopened((*NOT_PLAIN, *generated_forms(), self.root + ".", self.root + " "))

    def test_driveless_root_refused(self):
        roots = ("\\", "/", "\\inbox", "/inbox", Path("/inbox"), "C:", "C:inbox", "1:\\inbox")
        self.refused_unopened(roots)
        with mock.patch.object(os.path, "isabs", return_value=True):  # Python before 3.13 takes "\\inbox"
            self.refused_unopened(roots)

    def test_drive_root_is_accepted(self):
        for n, root in enumerate((self.root, Path(self.root), self.root.replace("\\", "/"), self.root + "\\")):
            with self.subTest(root=root):
                self.assertIsNone(append(root, RUN, f"c{n}", "t"))
        self.assertEqual(self.ids(), ["c0", "c1", "c2", "c3"])

    def append_peak(self, text):
        """(answer, bytes the call took at its peak); memory traced before the call does not count."""
        started = not tracemalloc.is_tracing()
        if started:
            tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            base = tracemalloc.get_traced_memory()[0]
            got = append(self.root, RUN, "c1", text)
            return got, tracemalloc.get_traced_memory()[1] - base
        finally:
            if started:
                tracemalloc.stop()

    def check_cap_before_encode(self):
        for name, text in {"wide": "é" * 1_000_000, "padded": " " + "a" * 1_000_000}.items():
            with self.subTest(name):  # memory, not time: a copy of the text would show in the peak
                got, peak = self.append_peak(text)
                self.assertEqual(got, Refused("bad text"))
                self.assertLess(peak, 500_000)

    def test_cap_before_encode_with_tracing_on(self):
        if not tracemalloc.is_tracing():
            tracemalloc.start()
            self.addCleanup(tracemalloc.stop)
        held = bytearray(2_000_000)  # traced and alive; the peak was higher still before the call
        bytearray(4_000_000)
        self.check_cap_before_encode()
        self.assertTrue(tracemalloc.is_tracing())  # the caller's tracing is left on
        self.assertEqual(len(held), 2_000_000)

    def test_cap_before_encode(self):
        self.check_cap_before_encode()
        self.assertIsNone(append(self.root, RUN, "c1", "a" * work_inbox.TEXT_CAP))
        self.assertEqual(append(self.root, RUN, "c2", "a" * (work_inbox.TEXT_CAP + 1)), Refused("bad text"))

    def test_bad_correction_id_is_refused(self):
        for cid in ("", "a b", "a\n", "a" * 65, None, 5, ["a"]):
            with self.subTest(cid=cid):
                self.assertEqual(append(self.root, RUN, cid, "t"), Refused("bad id"))
                self.assertEqual(ack(self.root, RUN, cid), Refused("bad id"))
        self.assertEqual(os.listdir(self.root), [])

    def test_bad_text_is_refused(self):
        bad = {"none": None, "bytes": b"t", "list": ["t"], "subclass": Str("t"), "empty": "", "blank": " \n\t",
               "surrogate": "a\ud800", "nul": "a\x00", "escape": "a\x1b[0m", "del": "a\x7f", "c1": "a\x9b"}
        for name, text in bad.items():
            with self.subTest(name):
                self.assertEqual(append(self.root, RUN, "c1", text), Refused("bad text"))
        self.assertEqual(os.listdir(self.root), [])

    def test_missing_root_or_file(self):
        gone = os.path.join(self.tmp, "gone")
        self.assertEqual(append(gone, RUN, "c1", "t"), Refused("io"))
        for root in (gone, self.root):
            self.assertEqual(read(root, RUN), ())
            self.assertEqual(ack(root, RUN, "c1"), Refused("unknown correction"))
        self.assertEqual(os.listdir(self.tmp), ["inbox"])
        self.assertEqual(os.listdir(self.root), [])

    def test_file_that_is_not_plain_is_refused(self):
        other = os.path.join(self.tmp, "other")
        with open(other, "wb") as f:
            f.write(add_row("c1") + b"\n")
        os.link(other, self.path())
        os.mkdir(self.path("run-dir"))
        for run in (RUN, "run-dir"):
            with self.subTest(run=run):
                for got in (append(self.root, run, "c2", "t"), read(self.root, run), ack(self.root, run, "c1")):
                    self.assertEqual(got, Refused("not a plain file"))
        with open(other, "rb") as f:
            self.assertEqual(f.read(), add_row("c1") + b"\n")

    def test_unreadable_file_is_not_an_empty_inbox(self):
        self.put(add_row("c1"))
        with mock.patch.object(jr, "_open_plain", side_effect=PermissionError):
            for got in (append(self.root, RUN, "c2", "t"), read(self.root, RUN), ack(self.root, RUN, "c1")):
                self.assertEqual(got, Refused("io"))
        self.assertEqual(self.raw(), add_row("c1") + b"\n")

    def test_oversize_and_over_cap_are_refused(self):
        # one correction: bytes count, not characters
        self.assertEqual(append(self.root, RUN, "big", "é" * 2048 + "a"), Refused("bad text"))
        self.assertIsNone(append(self.root, RUN, "c0", "é" * 2048))
        # corrections per run; acks and repeats still work when it is full
        self.put(*(add_row(f"c{n}") for n in range(1, 63)))
        self.assertIsNone(append(self.root, RUN, "c63", "t"))
        self.assertEqual(append(self.root, RUN, "c64", "t"), Refused("too many"))
        self.assertIsNone(append(self.root, RUN, "c63", "t"))
        self.assertIsNone(ack(self.root, RUN, "c63"))
        self.assertEqual(append(self.root, RUN, "c64", "t"), Refused("too many"))
        self.assertEqual(self.ids(), [f"c{n}" for n in range(63)])

    def test_file_cap(self):
        self.assertIsNone(append(self.root, RUN, "c1", "t"))
        row = len(self.raw())
        room = jr.FILE_CAP - 2 * row
        self.put(b"\xff" * room)  # with its newline one byte too many for one more row
        self.assertEqual(append(self.root, RUN, "c2", "t"), Refused("too large"))
        self.assertEqual(self.ids(), ["c1"])
        os.truncate(self.path(), row)
        self.put(b"\xff" * (room - 1))
        self.assertIsNone(append(self.root, RUN, "c2", "t"))
        self.assertEqual(os.path.getsize(self.path()), jr.FILE_CAP)
        self.assertEqual(self.ids(), ["c1", "c2"])
        self.assertEqual(ack(self.root, RUN, "c1"), Refused("too large"))
        os.truncate(self.path(), jr.FILE_CAP + 1)
        for got in (append(self.root, RUN, "c1", "t"), read(self.root, RUN), ack(self.root, RUN, "c1")):
            self.assertEqual(got, Refused("too large"))


class StoreTests(InboxCase):
    def test_correction_for_another_run_is_never_read(self):
        self.assertIsNone(append(self.root, "run-2", "c1", "other"))
        self.assertEqual(read(self.root, RUN), ())
        # foreign rows inside this run's file: not read, not deduped against, not ackable, not counted
        self.put(*(add_row(f"f{n}", run="run-2") for n in range(64)))
        self.assertEqual(self.ids(), [])
        self.assertEqual(ack(self.root, RUN, "f0"), Refused("unknown correction"))
        self.assertIsNone(append(self.root, RUN, "f0", "mine"))
        self.put(ack_row("f0", run="run-2"))
        self.assertEqual(read(self.root, RUN), (Correction("f0", "mine"),))

    def test_run_ids_that_differ_only_in_case_stay_apart(self):
        self.assertIsNone(append(self.root, "ABC", "c1", "upper"))
        self.assertEqual(read(self.root, "abc"), ())
        self.assertIsNone(append(self.root, "abc", "c1", "lower"))
        self.assertEqual(read(self.root, "ABC"), (Correction("c1", "upper"),))
        self.assertEqual(read(self.root, "abc"), (Correction("c1", "lower"),))

    def test_case_twin_run_ids_do_not_share(self):
        twins = ("abc", "Abc", "aBc", "abC", "ABc", "ABC")
        big = "a" * work_inbox.TEXT_CAP
        with mock.patch.object(jr, "FILE_CAP", 3 * work_inbox.TEXT_CAP):  # room for two of them in one file
            for run in twins:
                with self.subTest(run=run):
                    self.assertIsNone(append(self.root, run, "c1", big))
                    self.assertIsNone(append(self.root, run, "c2", big))
                    self.assertEqual([c.id for c in read(self.root, run)], ["c1", "c2"])
        names = os.listdir(self.root)
        self.assertEqual(len(names), len(twins))
        self.assertEqual(len({name.lower() for name in names}), len(twins))
        self.assertIn("inbox-abc.jsonl", names)  # an id without capitals keeps its plain name

    def test_same_id_twice_is_stored_once(self):
        self.assertIsNone(append(self.root, RUN, "c1", "t"))
        before = self.raw()
        self.assertIsNone(append(self.root, RUN, "c1", "t"))
        self.assertEqual(append(self.root, RUN, "c1", "other"), Refused("id taken"))
        self.assertEqual(self.raw(), before)
        self.assertEqual(read(self.root, RUN), (Correction("c1", "t"),))
        self.assertIsNone(ack(self.root, RUN, "c1"))
        before = self.raw()
        self.assertIsNone(ack(self.root, RUN, "c1"))
        self.assertIsNone(append(self.root, RUN, "c1", "t"))
        self.assertEqual(self.raw(), before)
        self.assertEqual(self.ids(), [])

    def test_first_stored_text_of_an_id_wins(self):
        self.put(add_row("c1", "first"), add_row("c1", "second"))
        self.assertEqual(read(self.root, RUN), (Correction("c1", "first"),))

    def test_ack_needs_its_correction_first(self):
        self.put(ack_row("c1"))
        self.assertEqual(ack(self.root, RUN, "c1"), Refused("unknown correction"))
        self.assertIsNone(append(self.root, RUN, "c1", "t"))
        self.assertEqual(self.ids(), ["c1"])

    def test_torn_line_is_skipped_not_fatal(self):
        self.put(add_row("c1"), b'{"e":"add","run":"run-1","id":"c', add_row("c2"), tail=add_row("c3", "torn"))
        self.assertEqual(self.ids(), ["c1", "c2"])  # a tail without its newline is torn even when it parses
        self.assertIsNone(append(self.root, RUN, "c4", "t"))
        self.assertEqual(self.ids(), ["c1", "c2", "c4"])
        self.assertIsNone(append(self.root, RUN, "c3", "whole"))
        self.assertEqual(read(self.root, RUN)[-1], Correction("c3", "whole"))
        self.put(tail=ack_row("c1"))
        self.assertEqual(self.ids(), ["c1", "c2", "c4", "c3"])
        self.assertIsNone(ack(self.root, RUN, "c2"))
        self.assertEqual(self.ids(), ["c1", "c4", "c3"])

    def test_corrupt_rows_are_skipped(self):
        bad = {
            "not ascii": b'\xff{"e":"add"}', "empty": b"", "too deep": b"[" * 100_000, "a list": b"[]", "null": b"null",
            "bad id": add_row("a b"), "id type": add_row(["x"]), "run type": add_row("x", run=["run-1"]),
            "no text": add_row("x").replace(b'"text"', b'"txet"'), "bad text": add_row("x", "a\x00"),
            "extra key": add_row("x", more=1), "extra ack key": ack_row("c1", more=1),
            "unknown event": ack_row("c1").replace(b'"ack"', b'"nak"'),
            "event type": ack_row("c1").replace(b'"ack"', b'["ack"]'),
            "twice the same key": b'{"e":"add","run":"run-1","id":"y","id":"x","text":"t"}',
        }
        self.put(add_row("c1"))
        for name, line in bad.items():
            with self.subTest(name):
                os.truncate(self.path(), len(add_row("c1")) + 1)
                self.put(line, add_row("c2"))
                self.assertEqual(self.ids(), ["c1", "c2"])

    def test_unacknowledged_correction_survives_a_restart(self):
        self.assertIsNone(append(self.root, RUN, "c1", "t"))
        self.assertIsNone(append(self.root, RUN, "c2", "t"))
        self.assertIsNone(ack(self.root, RUN, "c1"))
        before = self.raw()
        for _ in range(2):  # the module keeps no state: every read starts from the file
            self.assertEqual(self.ids(), ["c2"])
        self.assertEqual(self.raw(), before)
        self.put(tail=b'{"e":"ack","run":"run-1","id":"c2"')  # died while acknowledging
        self.assertEqual(self.ids(), ["c2"])
        self.assertIsNone(ack(self.root, RUN, "c2"))
        self.assertEqual(self.ids(), [])

    def test_append_read_ack_in_order(self):
        texts = {
            "msg.41:1": 'Rapor Türkçe olsun; "özet" en üste.\r\n\t- tablo yok 🙂',
            "a": "Use C:\\dev\\x, not the old path.",
            "Z-9": "ikinci satır\u2028 aynı kalsın",
        }
        for cid, text in texts.items():
            self.assertIsNone(append(self.root, "AC3-20261222-1", cid, text))
        want = [Correction(cid, text) for cid, text in texts.items()]
        self.assertEqual(read(self.root, "AC3-20261222-1"), tuple(want))
        self.assertIsNone(ack(self.root, "AC3-20261222-1", "a"))
        self.assertEqual(read(self.root, "AC3-20261222-1"), (want[0], want[2]))
        self.assertIsNone(ack(self.root, "AC3-20261222-1", "msg.41:1"))
        self.assertIsNone(ack(self.root, "AC3-20261222-1", "Z-9"))
        self.assertEqual(read(self.root, "AC3-20261222-1"), ())


class DurabilityTests(InboxCase):
    def test_the_file_is_replayed_and_written_under_the_lock(self):
        real_lock, real_unlock, real_write, events = jr._lock, jr._unlock, os.write, []

        def lock(fd):
            self.put(add_row("c1", "theirs"))  # another process got in before the lock was ours
            events.append("lock")
            real_lock(fd)

        def write(fd, data):
            events.append("write")
            return real_write(fd, data)

        def unlock(fd):
            events.append("unlock")
            real_unlock(fd)

        with mock.patch.object(jr, "_lock", lock), mock.patch.object(jr, "_unlock", unlock), \
                mock.patch.object(os, "write", write):
            self.assertEqual(append(self.root, RUN, "c1", "mine"), Refused("id taken"))
            self.assertIsNone(append(self.root, RUN, "c2", "t"))
        self.assertEqual(events, ["lock", "unlock", "lock", "write", "unlock"])
        self.assertEqual(self.ids(), ["c1", "c2"])

    def test_failed_sync_is_refused_until_a_retry_syncs(self):
        for call in (lambda: append(self.root, RUN, "c1", "t"), lambda: ack(self.root, RUN, "c1")):
            with mock.patch.object(os, "fsync", side_effect=OSError):
                self.assertEqual(call(), Refused("io"))
                self.assertEqual(call(), Refused("io"))  # the row is there, but not known to be durable
            self.assertIsNone(call())
        self.assertEqual(self.raw().count(b"\n"), 2)
        self.assertEqual(self.ids(), [])

    def test_short_write_is_refused_and_can_be_retried(self):
        real = os.write
        with mock.patch.object(os, "write", lambda fd, data: real(fd, data[:-5])):
            self.assertEqual(append(self.root, RUN, "c1", "t"), Refused("short write"))
        self.assertEqual(self.ids(), [])
        self.assertIsNone(append(self.root, RUN, "c1", "t"))
        self.assertEqual(self.ids(), ["c1"])


if __name__ == "__main__":
    unittest.main()
