"""TURNJOBLINK1: turn -> job root links on disk and the per-turn recovery state (temp dirs only)."""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from jarvis import job_registry as jr
from jarvis import job_sources
from jarvis import turn_jobs as tj
from jarvis.face.local_service import KeyedFile
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = pathlib.Path(__file__).resolve().parents[1]
PC_TURN = "in:pc:0123456789abcdef-000000001"  # local_service: f"{boot hex}-{n:09d}" under talk_core "in:pc:"
TG_TURN = "in:pc:tg.5"  # talk_tg_in "tg.%d" through the same talk_core
LONG_TURN = "in:pc:" + "a" * 40  # 46 chars: with a 60-char root the line is exactly LINE_CAP


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.file = self.dir / tj.LINKS_FILE
        self.links = tj.FileTurnLinks(self.dir)

    def write(self, data):
        self.file.write_bytes(data)

    def state(self, turn):
        return tj.turn_state(self.dir, turn)


class AppendTest(Base):
    def test_append_is_one_fsynced_strict_line_and_reads_back(self):
        with mock.patch.object(tj.os, "fsync", wraps=os.fsync) as fsync:
            self.assertIsNone(self.links.append(PC_TURN, "brain_turn-00aa"))
            self.assertIsNone(self.links.append(TG_TURN, "brain_turn-00bb"))
        self.assertEqual(fsync.call_count, 2)
        self.assertEqual(self.file.read_bytes().splitlines()[0], b'{"turn":"' + PC_TURN.encode() + b'","root":"brain_turn-00aa"}')
        self.assertEqual(self.links.load(), ({PC_TURN: "brain_turn-00aa", TG_TURN: "brain_turn-00bb"}, 0))

    def test_128_byte_line_ok_and_129_byte_line_refused(self):
        self.assertEqual(self.links.append(LONG_TURN, "r" * 61), tj.Refused("line too long"))
        self.assertFalse(self.file.exists())
        self.assertIsNone(self.links.append(LONG_TURN, "r" * 60))
        self.assertEqual(len(self.file.read_bytes()), jr.LINE_CAP)

    def test_bad_turn_and_bad_root_refused_before_any_io(self):
        bad_turns = HOSTILE_TEXT + HOSTILE_JSON + HOSTILE_NUMBERS + (
            "", "in:pc:", "in:pc:A", "in:pc:" + "a" * 41, "in:tg:1", "x" + PC_TURN, PC_TURN + "\n", "in:pc:a b")
        each(self, bad_turns, lambda v: self.assertEqual(self.links.append(v, "root1"), tj.Refused("bad turn")))
        bad_roots = HOSTILE_TEXT + tuple(v for v in HOSTILE_NUMBERS if v != "1") + ("", "-a", "a" * 65, "a/b")
        each(self, bad_roots, lambda v: self.assertEqual(self.links.append(PC_TURN, v), tj.Refused("bad id")))
        self.assertFalse(self.file.exists())

    def test_file_that_is_not_plain_refuses(self):
        self.file.mkdir()
        self.assertEqual(self.links.append(PC_TURN, "root1"), tj.Refused("not a plain file"))
        self.assertEqual(self.links.load(), tj.Refused("not a plain file"))

    def test_hardlinked_file_refuses_and_the_victim_is_unchanged(self):
        victim = self.dir / "victim.txt"
        victim.write_bytes(b"keep\n")
        os.link(victim, self.file)
        self.assertEqual(self.links.append(PC_TURN, "root1"), tj.Refused("not a plain file"))
        self.assertEqual(victim.read_bytes(), b"keep\n")

    def test_missing_dir_refuses_io(self):
        gone = tj.FileTurnLinks(self.dir / "absent")
        self.assertEqual(gone.append(PC_TURN, "root1"), tj.Refused("io"))
        self.assertEqual(gone.load(), ({}, 0))

    def test_over_cap_refuses_append_and_read(self):
        self.write(b"")
        os.truncate(self.file, jr.FILE_CAP - 10)  # sparse; the next line would pass the cap
        self.assertEqual(self.links.append(PC_TURN, "root1"), tj.Refused("too large"))
        self.assertEqual(os.path.getsize(self.file), jr.FILE_CAP - 10)
        os.truncate(self.file, jr.FILE_CAP + 1)
        self.assertEqual(self.links.load(), tj.Refused("too large"))
        self.assertEqual(self.state(PC_TURN), tj.UNKNOWN)

    def test_torn_tail_is_closed_and_stays_corrupt(self):
        self.write(b'{"turn":"' + TG_TURN.encode() + b'","root":"old"}')  # no newline: torn
        self.assertEqual(self.links.load(), ({}, 1))  # parses, yet a torn tail is never a live link
        self.assertIsNone(self.links.append(PC_TURN, "root1"))
        self.assertEqual(self.links.load(), ({PC_TURN: "root1"}, 1))
        self.assertEqual(self.state(TG_TURN), tj.UNKNOWN)

    def test_truncation_during_fsync_refuses_io(self):
        def cut(fd):
            os.ftruncate(fd, 0)
        with mock.patch.object(tj.os, "fsync", side_effect=cut):
            self.assertEqual(self.links.append(PC_TURN, "root1"), tj.Refused("io"))

    def test_neg_the_file_itself_is_locked_while_a_line_is_written(self):
        real, tried = os.fsync, []  # an older build knows only this lock

        def fsync(fd):
            with self.file.open("r+b") as other, jr._lock_deadline(0):
                try:
                    jr._lock(other.fileno())
                    tried.append("free")
                except PermissionError:
                    tried.append("held")
            real(fd)

        with mock.patch.object(tj.os, "fsync", fsync):
            self.assertIsNone(self.links.append(PC_TURN, "root1"))
        self.assertEqual(tried, ["held"])

    def test_neg_a_line_written_in_part_is_a_short_write(self):
        real = os.write
        with mock.patch.object(tj.os, "write", lambda fd, data: real(fd, data[:-5])):
            self.assertEqual(self.links.append(PC_TURN, "root1"), tj.Refused("short write"))
        self.assertIsNone(self.links.append(TG_TURN, "root2"))  # the torn tail is closed, the next link is whole
        self.assertEqual(self.links.load(), ({TG_TURN: "root2"}, 1))


class ReadTest(Base):
    def test_last_line_of_a_turn_wins(self):
        self.assertIsNone(self.links.append(PC_TURN, "root1"))
        self.assertIsNone(self.links.append(PC_TURN, "root2"))
        self.assertEqual(self.links.load(), ({PC_TURN: "root2"}, 0))

    def test_corrupt_line_makes_only_its_turn_unknown(self):
        self.assertIsNone(self.links.append(PC_TURN, "root1"))
        self.assertIsNone(self.links.append(TG_TURN, "root2"))
        with open(self.file, "ab") as f:
            f.write(b'{"turn":"' + TG_TURN.encode() + b'","root":"bad root!"}\n')
        self.assertEqual(self.links.load(), ({PC_TURN: "root1"}, 1))
        self.assertEqual(self.state(TG_TURN), tj.UNKNOWN)
        self.assertEqual(self.state(PC_TURN), tj.NOT_STOPPED)
        self.assertEqual(self.state("in:pc:tg.9"), tj.NOT_STOPPED)  # unlinked: older than the link
        self.assertIsNone(self.links.append(TG_TURN, "root3"))  # a later good line wins again
        self.assertEqual(self.links.load(), ({PC_TURN: "root1", TG_TURN: "root3"}, 1))
        self.assertEqual(self.state(TG_TURN), tj.NOT_STOPPED)

    def test_raw_129_byte_line_on_disk_is_corrupt(self):
        line = b'{"turn":"' + LONG_TURN.encode() + b'","root":"' + b"r" * 61 + b'"}\n'
        self.assertEqual(len(line), jr.LINE_CAP + 1)
        self.write(line)
        self.assertEqual(self.links.load(), ({}, 1))
        self.assertEqual(self.state(LONG_TURN), tj.UNKNOWN)

    def test_hostile_lines_are_skipped_and_counted(self):
        good = b'{"turn":"' + PC_TURN.encode() + b'","root":"root1"}\n'

        def check(value):
            self.write(value.encode("utf-8", "surrogatepass")[:100] + b"\n" + good)
            self.assertEqual(self.links.load(), ({PC_TURN: "root1"}, 1))
        each(self, HOSTILE_JSON + tuple(t for t in HOSTILE_TEXT if "\n" not in t and "\r" not in t), check)
        strict = (
            b'{"turn":"in:pc:a","turn":"in:pc:b","root":"r"}',  # duplicate key
            b'{"turn":"in:pc:a","root":"r","x":1}',  # extra key
            b'{"turn":"in:pc:a"}',  # missing root
            b'["in:pc:a","r"]',  # not an object
            b'{"turn":"in:pc:\xc3\xa4","root":"r"}',  # non-ASCII
            b'{"turn":"in:pc:A","root":"r"}',  # upper case turn
            b'{"turn":"in:pc:a","root":NaN}',  # constant
        )
        each(self, strict, lambda v: (self.write(v + b"\n" + good), self.assertEqual(self.links.load(), ({PC_TURN: "root1"}, 1))))


class StateTest(Base):
    def test_states(self):
        stops = jr.FileStopMarkStore(self.dir)
        self.assertEqual(self.state(PC_TURN), tj.NOT_STOPPED)  # no file at all: old turn
        self.assertIsNone(self.links.append(PC_TURN, "root1"))
        self.assertIsNone(self.links.append(TG_TURN, "root2"))
        self.assertEqual(self.state(PC_TURN), tj.NOT_STOPPED)  # no stop file yet
        self.assertIsNone(stops.append("root1"))
        self.assertEqual((self.state(PC_TURN), self.state(TG_TURN)), (tj.STOPPED, tj.NOT_STOPPED))

    def test_unreadable_or_torn_stop_file(self):
        self.assertIsNone(self.links.append(PC_TURN, "root1"))
        self.assertIsNone(self.links.append(TG_TURN, "root2"))
        stops = self.dir / jr.STOPS_FILE
        stops.write_bytes(b'{"root":"root1"}\n{"root":\n')
        self.assertEqual(self.state(PC_TURN), tj.STOPPED)  # its own mark read clean
        self.assertEqual(self.state(TG_TURN), tj.UNKNOWN)  # unmarked while a mark is corrupt
        self.assertEqual(self.state("in:pc:tg.9"), tj.NOT_STOPPED)  # unlinked
        stops.unlink()
        stops.mkdir()
        self.assertEqual(self.state(PC_TURN), tj.UNKNOWN)
        self.assertEqual(self.state("in:pc:tg.9"), tj.NOT_STOPPED)

    def test_unreadable_link_file_is_unknown_and_bad_turn_refused(self):
        self.file.mkdir()
        self.assertEqual(self.state(PC_TURN), tj.UNKNOWN)
        each(self, HOSTILE_TEXT + HOSTILE_NUMBERS + ("", "tg.5"), lambda v: self.assertEqual(self.state(v), tj.Refused("bad turn")))
        with mock.patch.object(tj.FileTurnLinks, "_read", side_effect=RuntimeError("boom")):
            self.assertEqual(self.state(PC_TURN), tj.UNKNOWN)


class RaceTest(Base):
    def test_threads_and_processes_append_without_loss(self):
        results = []

        def worker(n):
            results.extend(self.links.append(f"in:pc:t{n}-{i}", f"root-{n}-{i}") for i in range(40))
        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        code = ("import sys; from jarvis import turn_jobs as tj\n"
                "l = tj.FileTurnLinks(sys.argv[1])\n"
                "sys.exit(any(l.append(f'in:pc:{sys.argv[2]}-{i}', f'root-{sys.argv[2]}-{i}') for i in range(40)))")
        procs = [subprocess.Popen([sys.executable, "-c", code, str(self.dir), f"p{n}"], cwd=ROOT) for n in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual([p.wait(60) for p in procs], [0, 0])
        self.assertEqual(results, [None] * 320)
        links, corrupt = self.links.load()
        self.assertEqual((len(links), corrupt), (400, 0))
        self.assertEqual(links["in:pc:p1-39"], "root-p1-39")


NOW = 1_800_000_000.0  # the injected clock, in seconds; the talk record keeps milliseconds
OLD, YOUNG = int((NOW - 31 * 86400) * 1000), int((NOW - 29 * 86400) * 1000)


def row(turn, root="job-1"):
    return json.dumps({"turn": turn, "root": root}, separators=(",", ":")).encode() + b"\n"


def reply(turn, time=OLD, key="reply:", kind="reply", **more):
    ident = turn[len("in:pc:"):]
    return json.dumps({"key": key + ident, "kind": kind, "text": "tamam", "time": time, **more}).encode() + b"\n"


class LongUse(unittest.TestCase):
    """<talk>/pc_keyed.jsonl and <talk>/state/turn_jobs.jsonl as the service lays them out, with a small cap."""

    CAP = 600

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name) / "talk" / "state"
        self.dir.mkdir(parents=True)
        self.file, self.new = self.dir / tj.LINKS_FILE, self.dir / tj.NEW_FILE
        self.record = self.dir.parent / tj.RECORD_FILE
        self.links = tj.FileTurnLinks(self.dir, clock=lambda: NOW)
        cap = mock.patch.object(jr, "FILE_CAP", self.CAP)
        cap.start()
        self.addCleanup(cap.stop)

    def fill(self, first=b"", ended=True):
        """first, then linked turns up to the cap, each with a reply older than KEEP_S; returns the file's bytes."""
        data, said = first, b""
        for i in range(self.CAP):
            line = row(f"in:pc:old-{i}")
            if len(data) + len(line) > self.CAP:
                break
            data, said = data + line, said + reply(f"in:pc:old-{i}")
        self.file.write_bytes(data)
        self.record.write_bytes(said if ended else b"")
        return data

    def say(self, *lines):
        with self.record.open("ab") as handle:
            handle.write(b"".join(lines))

    def room(self, rows):
        """A full file less its last rows: a long message does not fit, short rows of another writer do."""
        data = b"".join(self.fill().splitlines(True)[:-rows])
        self.file.write_bytes(data)
        return data

    def stays(self, first):
        """A message at the cap goes in, and of the old rows exactly first is still there."""
        self.assertIsNone(self.links.append("in:pc:now", "job-now"))
        self.assertEqual(self.file.read_bytes(), first + row("in:pc:now", "job-now"))
        self.assertFalse(self.new.exists())

    def refused(self, data):
        self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("too large"))
        self.assertEqual(self.file.read_bytes(), data)
        self.assertFalse(self.new.exists())


class RenewNegativeTest(LongUse):
    def test_neg_an_open_turn_is_never_dropped(self):
        first = row("in:pc:open") + row("in:pc:asked") + row("in:pc:young") + row("in:pc:twice") + row("in:pc:again")
        self.fill(first)
        self.say(reply("in:pc:asked", key="in:pc:", kind="text"),  # his message alone is no end
                 reply("in:pc:young", YOUNG),
                 reply("in:pc:twice", OLD), reply("in:pc:twice", YOUNG),  # the newest end counts, in either order
                 reply("in:pc:again", YOUNG), reply("in:pc:again", OLD))
        self.stays(first)

    def test_neg_a_turn_that_ended_exactly_at_the_limit_stays(self):
        first = row("in:pc:edge")
        self.fill(first)
        self.say(reply("in:pc:edge", int((NOW - tj.KEEP_S) * 1000)))
        self.stays(first)

    def test_neg_only_open_turns_at_the_cap_is_refused_and_nothing_is_written(self):
        data = self.fill(ended=False)
        with mock.patch.object(tj.os, "replace") as replace:
            self.refused(data)
        replace.assert_not_called()

    def test_neg_an_unreadable_clock_or_record_drops_nothing(self):
        data = self.fill()
        self.links._clock = lambda: float("nan")
        self.refused(data)
        self.links._clock = lambda: NOW
        with mock.patch.object(tj, "RECORD_CAP", self.record.stat().st_size - 1):
            self.refused(data)
        other = self.dir / "other"
        os.link(self.record, other)  # a hard link: not the service's own plain file
        self.refused(data)
        os.unlink(other)
        self.record.unlink()
        self.refused(data)

    def test_neg_a_damaged_record_row_ends_no_turn(self):
        names = ["in:pc:extra", "in:pc:float", "in:pc:kind", "in:pc:torn", "in:pc:dupe", "in:pc:deep"]
        first = b"".join(map(row, names))
        self.CAP = jr.FILE_CAP = 2000
        self.fill(first)
        self.say(reply("in:pc:extra", more=1), reply("in:pc:float", float(OLD)), reply("in:pc:kind", kind="note"),
                 reply("in:pc:torn")[:-3] + b"\n",
                 b'{"key":"reply:x","key":"reply:dupe","kind":"reply","text":"a","time":1}\n',
                 b"[" * 100_000 + b"\n", b"\xff\n", b"null\n", b"\n")
        self.stays(first)

    def test_neg_a_damaged_file_is_still_refused(self):
        torn = b'{"turn":"in:pc:old-0","root":\n'  # names an ended turn: all its rows stay with it
        first = torn + b"\xff\n" + row("in:pc:bad", "job/../1")
        self.fill(first)
        self.say(reply("in:pc:bad"))
        states = [tj.turn_state(self.dir, t) for t in ("in:pc:old-0", "in:pc:bad")]
        self.assertEqual(states, [tj.NOT_STOPPED, tj.UNKNOWN])  # the last row of a turn wins
        self.stays(first + row("in:pc:old-0"))
        self.assertEqual(self.links.load()[1], 3)
        self.assertEqual([tj.turn_state(self.dir, t) for t in ("in:pc:old-0", "in:pc:bad")], states)
        past = self.fill() + b"x" * jr.FILE_CAP
        self.file.write_bytes(past)
        self.refused(past)
        self.assertEqual(self.links.load(), tj.Refused("too large"))

    def test_neg_a_torn_tail_stays_and_its_turn_stays(self):
        self.fill()
        tail = b'{"turn":"in:pc:old-2"'
        self.file.write_bytes(self.file.read_bytes()[:-20] + tail)
        self.assertIsNone(self.links.append("in:pc:now", "job-now"))
        lines = self.file.read_bytes().split(b"\n")
        self.assertEqual(lines[0] + b"\n", row("in:pc:old-2"))
        self.assertTrue(lines[1].endswith(tail + b"\xff"))
        self.assertEqual((lines[2] + b"\n", lines[3:]), (row("in:pc:now", "job-now"), [b""]))

    def test_neg_a_cut_while_the_file_is_made_new_loses_nothing(self):
        """The process ends (or the disk refuses) at each step; the file is the old or the new one, then the next call."""
        class Cut(BaseException):
            pass
        real = tj.os.replace

        def after(*args):
            real(*args)
            raise Cut
        first = row("in:pc:open")
        for error in (Cut, OSError):
            for step, hit in (("fsync", mock.Mock(side_effect=error)), ("unlink", mock.Mock(side_effect=error)),
                              ("replace", mock.Mock(side_effect=error)), ("replace", after)):
                with self.subTest(step=step, error=error.__name__, after=hit is after):
                    data = self.fill(first)
                    with mock.patch.object(tj.os, step, hit):
                        if error is Cut or hit is after:
                            self.assertRaises(Cut, self.links.append, "in:pc:cut", "job-cut")
                        else:
                            self.assertEqual(self.links.append("in:pc:cut", "job-cut"), tj.Refused("io"))
                    self.assertEqual(self.file.read_bytes(), first if hit is after else data)
                    self.stays(first)

    def writer(self, times):
        """fsync after which another writer that does not know the lock file has added a row, that many times."""
        rows, real = iter([row(f"in:pc:{i}", "j") for i in range(times)]), os.fsync

        def fsync(fd):
            real(fd)
            line = next(rows, None)
            if line is not None:
                with self.file.open("ab") as handle:
                    handle.write(line)
        return mock.patch.object(tj.os, "fsync", fsync)

    def test_row_added_before_replace_is_kept(self):
        self.room(1)
        with self.writer(1):
            self.assertIsNone(self.links.append(LONG_TURN, "r" * 60))
        self.assertEqual(self.file.read_bytes(), row("in:pc:0", "j") + row(LONG_TURN, "r" * 60))
        self.assertFalse(self.new.exists())

    def test_neg_a_file_that_changes_every_time_is_refused_and_keeps_all(self):
        data = self.room(2)
        with self.writer(tj.RENEW_TRIES):
            self.assertEqual(self.links.append(LONG_TURN, "r" * 60), tj.Refused("too large"))
        self.assertEqual(self.file.read_bytes(),
                         data + b"".join(row(f"in:pc:{i}", "j") for i in range(tj.RENEW_TRIES)))
        self.assertFalse(self.new.exists())

    def test_overlong_line_is_refused(self):
        first = row("in:pc:pad") + row("in:pc:rest")
        self.fill(first)
        pad = reply("in:pc:pad")
        self.say(pad[:-1] + b" " * (tj.RECORD_LINE + 1 - len(pad)) + b"\n",  # one byte over the bound
                 b" " * (tj.RECORD_LINE + 1) + reply("in:pc:rest"),  # what is left of a line is no line
                 b" " * (3 * tj.RECORD_LINE))
        self.stays(first)
        self.fill(row("in:pc:pad"))
        self.say(pad[:-1] + b" " * (tj.RECORD_LINE - len(pad)) + b"\n")  # at the bound; the lines after it count too
        self.stays(b"")

    def test_record_above_cap_is_reported(self):
        data = self.fill()
        size = self.record.stat().st_size
        with mock.patch.object(tj, "RECORD_CAP", size - 1), self.assertLogs(tj.__name__, "WARNING") as logs:
            self.refused(data)
        self.assertEqual(len(logs.records), 1)
        with mock.patch.object(tj, "RECORD_CAP", size), self.assertNoLogs(tj.__name__, "WARNING"):
            self.stays(b"")

    def test_neg_a_record_that_ends_before_its_size_ends_no_turn(self):
        """The part not read may hold a newer reply of the same turn."""
        data = self.fill()
        real, size = os.fstat, self.record.stat().st_size

        def fstat(fd):
            got = real(fd)
            return mock.Mock(wraps=got, st_size=size + 1, st_mode=got.st_mode, st_ino=got.st_ino, st_dev=got.st_dev,
                             st_nlink=got.st_nlink, st_file_attributes=got.st_file_attributes,
                             st_reparse_tag=got.st_reparse_tag) if got.st_size == size else got
        self.assertNotEqual(size, len(data))
        with mock.patch.object(tj.os, "fstat", fstat), self.assertLogs(tj.__name__, "WARNING"):
            self.refused(data)

    def test_neg_a_half_written_new_file_never_takes_the_place(self):
        data = self.fill()
        self.new.write_bytes(b"left by a cut")
        real = tj.os.fsync

        def short(fd):
            os.ftruncate(fd, 0)
            real(fd)
        first = row("in:pc:open")
        data = self.fill(first)
        with mock.patch.object(tj.os, "fsync", short):
            self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("io"))
        self.assertEqual(self.file.read_bytes(), data)
        self.stays(first)

    def test_neg_a_lock_file_that_is_not_plain_is_refused(self):
        other = self.dir / "other"
        other.write_bytes(b"")
        os.link(other, self.dir / tj.LOCK_FILE)
        self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("not a plain file"))
        self.assertFalse(self.file.exists())

    def test_neg_no_file_to_make_new(self):
        self.assertFalse(self.links._renew())
        self.assertFalse(self.new.exists())

    def test_neg_the_lock_file_is_held_while_the_file_is_made_new(self):
        self.fill()
        real, tried = os.replace, []

        def replace(src, dst):
            with (self.dir / tj.LOCK_FILE).open("r+b") as other, jr._lock_deadline(0):  # another writer, no wait
                try:
                    jr._lock(other.fileno())
                    tried.append("free")
                except PermissionError:
                    tried.append("held")
            real(src, dst)

        with mock.patch.object(tj.os, "replace", replace):
            self.stays(b"")
        self.assertEqual(tried, ["held"])

    def test_neg_two_writers_at_the_cap_lose_no_row(self):
        """Threads here and two processes, each write at the cap: every open row and every new row is there once."""
        self.CAP = jr.FILE_CAP = 6000
        first = b"".join(row(f"in:pc:open-{i}") for i in range(5))
        self.fill(first)
        code = ("import sys; from jarvis import job_registry as jr, turn_jobs as tj\n"
                "jr.FILE_CAP = 6000\n"
                "l = tj.FileTurnLinks(sys.argv[1], clock=lambda: %r)\n"
                "sys.exit(any(l.append(f'in:pc:{sys.argv[2]}-{i}', 'job-1') for i in range(20)))" % NOW)
        results = []
        threads = [threading.Thread(target=lambda n=n: results.extend(
            self.links.append(f"in:pc:t{n}-{i}", "job-1") for i in range(20))) for n in range(2)]
        procs = [subprocess.Popen([sys.executable, "-c", code, str(self.dir), f"p{n}"], cwd=ROOT) for n in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual([p.wait(60) for p in procs], [0, 0])
        self.assertEqual(results, [None] * 40)
        got = self.file.read_bytes()
        self.assertTrue(got.startswith(first))
        self.assertEqual(sorted(got[len(first):].splitlines(True)),
                         sorted(row(f"in:pc:{who}-{i}") for who in ("p0", "p1", "t0", "t1") for i in range(20)))


class RenewTest(LongUse):
    def test_the_file_is_made_new_only_at_the_cap(self):
        self.fill()
        self.file.write_bytes(row("in:pc:old-0"))
        self.stays(row("in:pc:old-0"))

    def test_a_reader_holding_the_file_only_delays_it(self):
        self.fill()
        busy = mock.Mock(side_effect=[PermissionError(13, "busy"), None])
        with mock.patch("jarvis.talk_remaining.time.sleep") as sleep, mock.patch.object(tj.os, "replace", busy):
            self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("too large"))  # a replace in name only
        self.assertEqual((busy.call_count, sleep.call_count), (2, 1))

    def test_a_message_after_the_cap_is_answered(self):
        """Real size, the real talk record writer and the brain wrapper: PC and phone messages after 4 MiB."""
        mock.patch.stopall()
        self.assertEqual(jr.FILE_CAP, 4 * 1024 * 1024)
        turns = [f"in:pc:{i % 7:016x}-{i:09d}" for i in range(4 * 1024 * 1024 // len(row(PC_TURN, "0" * 32)))]
        self.file.write_bytes(b"".join(row(t, "0" * 32) for t in turns))
        self.record.write_bytes(b"".join(reply(t, 1_600_000_000_000 + i) for i, t in enumerate(turns[2:])))
        record = KeyedFile(self.record)
        line = {"key": "reply:" + turns[1][6:], "kind": "reply", "text": "g\u00fcnayd\u0131n \ud800",
                "time": 1_600_000_000_000}
        self.assertEqual(record.append(line["key"], line), "ok")
        before = self.record.read_bytes()

        class Port:
            def ask(self, text, entry=""):
                return "answer to " + text
        brain = job_sources.BrainTurns(Port(), job_sources.make(self.dir))
        self.assertEqual([brain.ask("a", entry=PC_TURN), brain.ask("b", entry=TG_TURN)], ["answer to a", "answer to b"])
        links, corrupt = tj.FileTurnLinks(self.dir).load()
        self.assertEqual((sorted(links), corrupt), (sorted([turns[0], PC_TURN, TG_TURN]), 0))
        self.assertEqual(self.record.read_bytes(), before)  # the talk itself is only read


class ShortReadTest(LongUse):
    def test_neg_a_read_that_stops_early_loses_no_link(self):
        data, real = self.fill(), os.read
        with mock.patch.object(tj.os, "read", lambda fd, n: real(fd, min(n, 7))):
            links, corrupt = self.links.load()
        self.assertEqual((len(links), corrupt), (data.count(b"\n"), 0))

    def test_neg_a_file_that_ends_before_its_size_is_refused(self):
        data, real = self.fill(ended=False), os.read
        for left in (0, len(row("in:pc:old-0"))):
            with self.subTest(left=left):
                parts = iter([left])
                with mock.patch.object(tj.os, "read", lambda fd, n: real(fd, min(n, next(parts, 0)))):
                    self.assertEqual(self.links.load(), tj.Refused("io"))
        self.assertEqual(self.file.read_bytes(), data)

    def test_neg_a_short_read_at_the_cap_drops_no_row(self):
        data, real = self.fill(row("in:pc:open")), os.read
        parts = iter([1, len(data) - len(row("in:pc:old-0"))])  # the last byte for the append, then not the whole file
        with mock.patch.object(tj.os, "read", lambda fd, n: real(fd, min(n, next(parts, 0)))):
            self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("io"))
        self.assertEqual(self.file.read_bytes(), data)
        self.assertFalse(self.new.exists())


class TwoWriters(LongUse):
    """A writer that does not hold the lock file (an older build) adds a row while the full file is made new."""

    def setUp(self):
        super().setUp()
        self.old = self.dir / tj.OLD_FILE

    def replaced(self, before):
        """os.replace with before() run right in front of the real one, the first time."""
        real, calls = os.replace, []

        def replace(src, dst):
            calls.append(dst)
            if len(calls) == 1:
                before()
            return real(src, dst)
        return mock.patch.object(tj.os, "replace", replace)

    def late(self, line):
        with self.file.open("ab") as handle:
            handle.write(line)

    def alone(self):
        self.assertEqual((self.new.exists(), self.old.exists()), (False, False))


class TwoWritersTest(TwoWriters):
    def test_two_writers_lose_no_row(self):
        self.room(1)
        with self.replaced(lambda: self.late(row("in:pc:late"))):
            self.assertIsNone(self.links.append(LONG_TURN, "r" * 60))
        self.assertEqual(self.file.read_bytes(), row("in:pc:late") + row(LONG_TURN, "r" * 60))
        self.alone()

    def test_neg_a_writer_that_comes_in_the_gap_is_refused_not_lost(self):
        self.fill()
        got = []
        with self.replaced(lambda: got.append(jr._open_plain(str(self.file), os.O_RDWR))):
            self.assertIsNone(self.links.append("in:pc:now", "job-now"))
        self.assertIs(type(got[0]), tj.Refused)
        self.assertEqual(self.file.read_bytes(), row("in:pc:now", "job-now"))
        self.alone()

    def test_neg_a_late_row_that_cannot_be_kept_is_told(self):
        self.room(1)
        write = self.links._write

        def refuse(line):
            return tj.Refused("io") if b"in:pc:late" in line else write(line)
        with self.replaced(lambda: self.late(row("in:pc:late"))), mock.patch.object(self.links, "_write", refuse):
            self.assertEqual(self.links.append(LONG_TURN, "r" * 60), tj.Refused("io"))
            self.assertNotIn(LONG_TURN.encode(), self.file.read_bytes())
            self.assertEqual(self.links.append(LONG_TURN, "r" * 60), tj.Refused("io"))  # and stays for one more
        self.assertIn(row("in:pc:late"), self.old.read_bytes())
        self.assertEqual(self.links.load()[0]["in:pc:late"], "job-1")
        self.assertIsNone(self.links.append(LONG_TURN, "r" * 60))
        self.assertEqual(self.file.read_bytes(), row("in:pc:late") + row(LONG_TURN, "r" * 60))
        self.alone()

    def test_neg_late_rows_past_the_cap_are_told_never_half_a_row(self):
        self.fill()
        with self.replaced(lambda: self.late(row("in:pc:late") * 2)):
            self.assertIsNone(self.links.append("in:pc:now", "job-now"))
        self.assertEqual(self.file.read_bytes(), row("in:pc:late") * 2 + row("in:pc:now", "job-now"))
        self.alone()

    def test_neg_late_rows_that_no_file_can_hold_stay_in_the_old_one(self):
        for much in (self.CAP + 100, 2 * self.CAP):  # they do not fit the link file; .old is past what is read
            with self.subTest(much=much):
                data, late = self.fill(), row("in:pc:late") * (much // len(row("in:pc:late")))
                with self.replaced(lambda: self.late(late)):
                    self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("io"))
                self.assertIsInstance(self.links.append("in:pc:now", "job-now"), tj.Refused)
                self.assertEqual((self.file.read_bytes(), self.old.read_bytes()), (b"", data + late))
                self.old.unlink()

    def test_neg_a_replace_that_fails_keeps_the_file_under_one_name(self):
        data = self.fill()
        with mock.patch.object(tj.os, "replace", side_effect=OSError):
            self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("io"))
        self.assertEqual((self.file.read_bytes(), self.old.exists(), os.stat(self.file).st_nlink), (data, False, 1))

    def test_a_cut_between_the_names_is_cleared_by_the_next_message(self):
        self.file.write_bytes(row("in:pc:open"))
        os.link(self.file, self.old)
        self.assertIsNone(self.links.append("in:pc:now", "job-now"))
        self.assertEqual(self.file.read_bytes(), row("in:pc:open") + row("in:pc:now", "job-now"))
        self.alone()

    def test_a_busy_file_is_tried_again_and_a_row_added_meanwhile_stays(self):
        self.room(1)

        def busy():
            self.late(row("in:pc:late"))
            raise PermissionError
        with self.replaced(busy), mock.patch("jarvis.talk_remaining.time.sleep"):
            self.assertIsNone(self.links.append(LONG_TURN, "r" * 60))
        self.assertEqual(self.file.read_bytes(), row("in:pc:late") + row(LONG_TURN, "r" * 60))
        self.alone()

    def test_a_file_busy_for_more_tries_than_renewals_is_still_replaced(self):
        self.room(1)
        real, calls = os.replace, []

        def replace(src, dst):
            calls.append(dst)
            if len(calls) <= tj.RENEW_TRIES:
                raise PermissionError
            return real(src, dst)
        with mock.patch.object(tj.os, "replace", replace), mock.patch("jarvis.talk_remaining.time.sleep"):
            self.assertIsNone(self.links.append(LONG_TURN, "r" * 60))
        self.assertEqual(self.file.read_bytes(), row(LONG_TURN, "r" * 60))
        self.alone()


class Cut(BaseException):
    """The process dies here."""


class CutSteps(TwoWriters):
    """The process dies between two steps of the replace; another writer's late row is in OLD_FILE alone."""

    LATE = row("in:pc:late", "job-late")
    NOW_ROW = row("in:pc:now", "job-now")

    def cut(self, late=LATE, first=b""):
        """A full file, late put behind it before the replace, and a kill right after the replace."""
        data, real = self.fill(first), os.replace

        def replace(src, dst):
            self.late(late)
            real(src, dst)
            raise Cut
        with mock.patch.object(tj.os, "replace", replace), self.assertRaises(Cut):
            self.links.append("in:pc:now", "job-now")
        self.assertEqual((self.file.read_bytes(), self.old.read_bytes()), (first, data + late))

    def next(self, want):
        self.assertIsNone(self.links.append("in:pc:now", "job-now"))
        self.assertEqual(self.file.read_bytes(), want + self.NOW_ROW)
        self.alone()

    def asked(self):
        """recover_at_start with the late turn as an unanswered message of the talk record."""
        log = KeyedFile(self.record)
        log.append("in:pc:late", {"key": "in:pc:late", "kind": "text", "text": "selam", "time": YOUNG})
        return tj.recover_at_start(log, mock.Mock(), self.dir, False)


class CutTest(CutSteps):
    def test_a_kill_after_the_replace_loses_no_late_row(self):
        self.cut(first=row("in:pc:open"))
        self.next(row("in:pc:open") + self.LATE)  # and no row of an ended turn comes back

    def test_a_reader_sees_the_late_row_before_any_writer_came(self):
        self.assertIsNone(jr.FileStopMarkStore(self.dir).append("job-late"))
        self.cut()
        self.assertEqual(self.links.load()[0]["in:pc:late"], "job-late")
        self.assertEqual(tj.turn_state(self.dir, "in:pc:late"), tj.STOPPED)
        self.assertEqual(self.asked(), [("in:pc:late", tj.STOPPED)])
        self.assertTrue(self.old.exists())  # a reader changes nothing

    def test_a_kill_between_the_names_leaves_a_file_that_is_read(self):
        self.file.write_bytes(self.LATE)
        os.link(self.file, self.old)
        self.assertEqual(self.links.load(), ({"in:pc:late": "job-late"}, 0))
        self.assertEqual(tj.turn_state(self.dir, "in:pc:late"), tj.NOT_STOPPED)
        self.assertEqual(self.asked(), [("in:pc:late", tj.HALF)])  # not a lasting "unknown"
        self.next(self.LATE)

    def test_neg_two_names_with_a_foreign_one_are_refused(self):
        self.file.write_bytes(self.LATE)
        os.link(self.file, self.dir / "victim")
        self.assertEqual(self.links.load(), tj.Refused("not a plain file"))
        os.link(self.file, self.old)  # three names
        self.assertEqual(self.links.load(), tj.Refused("not a plain file"))
        self.assertEqual((self.dir / "victim").read_bytes(), self.LATE)

    def test_a_kill_in_the_replay_is_finished_by_the_next_call(self):
        for wrote in (0, len(self.LATE), len(self.LATE) + 9):  # nothing, one row, one and a part of the next
            with self.subTest(wrote=wrote):
                more = row("in:pc:more")
                self.cut(self.LATE + more)
                part = (self.LATE + more)[:wrote]
                self.file.write_bytes(part)
                self.assertEqual(set(self.links.load()[0]) & {"in:pc:late", "in:pc:more"}, {"in:pc:late", "in:pc:more"})
                self.assertIsNone(self.links.append("in:pc:now", "job-now"))
                links, bad = self.links.load()
                self.assertEqual((links["in:pc:late"], links["in:pc:more"], links["in:pc:now"]), ("job-late", "job-1", "job-now"))
                self.assertEqual((bad, len(links)), (int(wrote > len(self.LATE)), 3))
                self.alone()

    def test_a_replay_that_is_done_is_not_done_twice(self):
        self.cut()
        with mock.patch.object(self.links, "_drop", side_effect=Cut), self.assertRaises(Cut):
            self.links.append("in:pc:now", "job-now")
        self.assertEqual(self.file.read_bytes(), self.LATE)
        self.next(self.LATE)

    def test_neg_an_old_copy_that_cannot_be_read_stays(self):
        self.cut()
        real = tj._whole

        def fail(fd, cap):
            if cap > jr.FILE_CAP:
                raise OSError
            return real(fd, cap)
        with mock.patch.object(tj, "_whole", fail):
            self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("io"))
            self.assertEqual(self.links.load(), tj.Refused("io"))  # never a file that lacks a row
            self.assertEqual(tj.turn_state(self.dir, "in:pc:late"), tj.UNKNOWN)
        self.next(self.LATE)

    def test_neg_a_newer_row_of_the_turn_is_not_undone_by_the_late_one(self):
        self.cut()
        newer = row("in:pc:late", "job-newer")
        self.file.write_bytes(newer)
        self.assertEqual(self.links.load()[0]["in:pc:late"], "job-newer")
        self.next(newer)
        self.assertEqual(self.links.load()[0]["in:pc:late"], "job-newer")

    def test_a_torn_tail_gets_one_junk_line_with_a_late_row(self):
        data = self.room(2)
        self.late(b'{"tur')
        with self.replaced(lambda: self.late(b"\xff\n" + self.LATE)):  # as an older build closes the tail
            self.assertIsNone(self.links.append(LONG_TURN, "r" * 60))
        self.assertLess(len(self.file.read_bytes()), len(data))
        self.assertEqual(self.file.read_bytes(), b'{"tur\xff\n' + self.LATE + row(LONG_TURN, "r" * 60))
        self.alone()

    def test_neg_a_new_file_that_was_swapped_never_goes_live(self):
        def other():
            bad = self.dir / "bad"
            bad.write_bytes(b"")  # the size of the real one
            os.replace(bad, self.new)
        for swap in (other, self.new_link, lambda: self.new.unlink()):
            with self.subTest(swap=swap):
                data, raw, calls = self.fill(), self.links._raw, []

                def read():
                    calls.append(1)
                    if len(calls) == 2:
                        swap()
                    return raw()
                with mock.patch.object(self.links, "_raw", read):
                    self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("io"))
                self.assertEqual((self.file.read_bytes(), self.old.exists()), (data, False))
                self.next(b"")

    def test_neg_a_new_file_that_is_gone_or_has_two_names_is_named_so(self):
        for swap in (self.new_link, lambda: self.new.unlink()):
            with self.subTest(swap=swap):
                data = self.fill()

                def read():
                    swap()
                    return data
                with mock.patch.object(self.links, "_raw", read), self.assertRaisesRegex(OSError, "gone or not plain"):
                    self.links._swap(data, b"", set())
                self.assertEqual((self.file.read_bytes(), self.old.exists()), (data, False))
                (self.dir / "second").unlink(missing_ok=True)

    def new_link(self):
        os.link(self.new, self.dir / "second")

    def test_neg_a_link_in_the_place_of_the_old_copy_is_not_followed(self):
        self.cut()
        victim = self.dir / "victim"
        victim.write_bytes(row("in:pc:evil"))
        self.old.unlink()
        os.link(victim, self.old)
        self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("not a plain file"))
        self.assertEqual(self.links.load(), tj.Refused("not a plain file"))
        self.assertEqual((self.file.read_bytes(), victim.read_bytes()), (b"", row("in:pc:evil")))

    def test_neg_a_read_between_two_replaces_is_done_again(self):
        self.fill(self.LATE)
        both, calls = self.links._both, []

        def read(names):
            got = both(names)
            calls.append(1)
            if len(calls) == 1:
                self.assertIsNone(tj.FileTurnLinks(self.dir, clock=lambda: NOW).append("in:pc:now", "job-now"))
            return got
        with mock.patch.object(self.links, "_both", read):
            self.assertEqual(self.links.load(), ({"in:pc:late": "job-late", "in:pc:now": "job-now"}, 0))
        self.assertEqual(len(calls), 2)

    def test_readers_beside_renewing_writers_miss_no_open_turn(self):
        self.fill(self.LATE)
        done, seen, wrote = threading.Event(), [], []

        def reader():
            links = tj.FileTurnLinks(self.dir)
            while not done.is_set():
                got = links.load()
                seen.append(got if isinstance(got, tj.Refused) else got[0].get("in:pc:late"))

        def writer():
            links = tj.FileTurnLinks(self.dir, clock=lambda: NOW)
            for i in range(30):
                self.say(reply(f"in:pc:w-{i}"))  # ended, so each full file is made new again
                wrote.append(links.append(f"in:pc:w-{i}", "job-w"))
        read, write = threading.Thread(target=reader), threading.Thread(target=writer)
        read.start()
        write.start()
        write.join(60)
        done.set()
        read.join(60)
        self.assertLessEqual({repr(s) for s in seen}, {"'job-late'", repr(tj.Refused("io")), repr(tj.Refused("not a plain file"))})
        self.assertLessEqual({repr(w) for w in wrote}, {"None", repr(tj.Refused("io"))})  # a reader may hold it open
        self.assertEqual(self.links.load()[0]["in:pc:late"], "job-late")


class CrashStateTest(CutSteps):
    """PK6JOBS1: what a turn's state is after a crash in the replay, and a replay that does not fit."""

    LATE_TURN = "in:pc:late"

    def both(self, old, live):
        self.old.write_bytes(old)
        self.file.write_bytes(live)

    def root(self):
        return self.links.load()[0].get(self.LATE_TURN)

    def test_neg_a_torn_replay_behind_a_complete_row_is_not_unknown(self):
        self.assertIsNone(jr.FileStopMarkStore(self.dir).append("job-late"))
        for size in range(1, len(self.LATE)):
            for end in (b"", b"\xff\n"):  # as the cut left it, and closed by a writer that was cut as well
                with self.subTest(size=size, end=end):
                    self.both(self.LATE, self.LATE[:size] + end)
                    self.assertEqual(self.links.load(), ({self.LATE_TURN: "job-late"}, 1))
                    self.assertEqual(tj.turn_state(self.dir, self.LATE_TURN), tj.STOPPED)
        self.assertEqual(self.asked(), [(self.LATE_TURN, tj.STOPPED)])
        self.both(self.LATE, self.LATE[:-1] + b"\xff\n" + self.LATE)  # replayed again, .old still there
        self.assertEqual(self.links.load(), ({self.LATE_TURN: "job-late"}, 1))

    def test_neg_a_torn_row_that_is_no_replay_stays_unknown(self):
        new = row(self.LATE_TURN, "job-new")[:-3]
        for live in (new, new + b"\xff\n", self.LATE + new, self.LATE[:-1] + b"!\n"):
            with self.subTest(live=live):
                self.both(self.LATE, live)
                self.assertEqual(tj.turn_state(self.dir, self.LATE_TURN), tj.UNKNOWN)
        bad = self.LATE[:-2] + b"\n"
        for old, live in ((self.LATE + bad, self.LATE), (self.LATE + bad, self.LATE + bad), (bad, b"")):
            with self.subTest(old=old, live=live):
                self.both(old, live)
                self.assertEqual(tj.turn_state(self.dir, self.LATE_TURN), tj.UNKNOWN)

    def test_neg_a_corrupt_row_before_the_rows_of_live_hides_no_late_row(self):
        a, b = row(self.LATE_TURN, "job-a"), row(self.LATE_TURN, "job-b")
        bad, other = row(self.LATE_TURN, "job-x")[:-2] + b"\n", row(self.LATE_TURN, "job-y")[:-2] + b"\n"
        for old, want in ((a + b, tj.NOT_STOPPED), (a + other, tj.UNKNOWN)):
            with self.subTest(old=old):
                self.both(old, bad + a)
                self.assertEqual(tj.turn_state(self.dir, self.LATE_TURN), tj.UNKNOWN)  # never job-a
                self.assertIsNone(self.links.append("in:pc:now", "job-now"))
                self.assertEqual(tj.turn_state(self.dir, self.LATE_TURN), want)
                self.assertEqual(self.root(), "job-b" if want == tj.NOT_STOPPED else None)

    def test_neg_a_link_file_that_is_not_plain_is_named_so(self):
        self.old.write_bytes(self.LATE)
        self.file.mkdir()
        want = jr._open_plain(self.file, os.O_RDWR | os.O_APPEND | os.O_CREAT)
        self.assertIsInstance(want, tj.Refused)
        self.assertEqual(self.links._recover(set()), want)
        self.assertEqual(self.old.read_bytes(), self.LATE)

    def test_neg_a_torn_replay_of_a_turn_that_ended_since_is_not_unknown(self):
        self.both(self.LATE, self.LATE[:-3])
        self.say(reply(self.LATE_TURN))
        self.assertIsNone(self.links.append("in:pc:now", "job-now"))
        self.assertEqual(self.root(), "job-late")
        self.alone()

    def test_neg_a_b_a_keeps_its_order(self):
        a, b, c = (row(self.LATE_TURN, "job-" + x) for x in "abc")
        for old, live, want in (
                (a + b + a, a, "job-a"), (a + b + a, a + b, "job-a"), (a + b + a, b"", "job-a"), (a, a + b + a, "job-a"),
                (a + b + a, a + b + b + a, "job-a"),  # b and a came after the replace
                (a + b, a + a + b, "job-b"), (a + b, a + c + b, "job-b"),
                (a + b + a, b, "job-b")):  # the first rows had been left out, b is new
            with self.subTest(old=old, live=live):
                self.both(old, live)
                self.assertEqual(self.root(), want)
                self.assertIsNone(self.links.append("in:pc:now", "job-now"))
                self.assertEqual(self.root(), want)
                self.alone()

    def test_neg_a_writer_between_the_two_reads_of_recovery_loses_no_row(self):
        newer, real = row(self.LATE_TURN, "job-newer"), tj._whole
        for cap in (self.CAP, 2 * self.CAP):  # behind the read of the link file, and of .old
            with self.subTest(cap=cap):
                self.both(self.LATE, b"")
                waits = []

                def older():
                    """An older build: it takes the lock of the link file only."""
                    with self.file.open("r+b") as handle:
                        try:
                            with jr._lock_deadline(0):
                                jr._lock(handle.fileno())
                        except OSError:
                            waits.append(1)
                            return
                        handle.seek(0, os.SEEK_END)
                        handle.write(newer)
                        handle.flush()
                        jr._unlock(handle.fileno())

                def read(fd, limit):
                    raw = real(fd, limit)
                    if limit == cap and not waits:
                        older()
                    return raw
                with mock.patch.object(tj, "_whole", read):
                    self.assertIsNone(self.links.append("in:pc:now", "job-now"))
                self.assertEqual(waits, [1])
                older()  # its turn comes
                self.assertEqual(self.file.read_bytes(), self.LATE + self.NOW_ROW + newer)
                self.assertEqual(self.root(), "job-newer")
                self.alone()

    def test_neg_the_old_copy_stays_when_the_sync_fails(self):
        for live in (self.LATE, b""):  # the row is there already; it is written now
            with self.subTest(live=live):
                self.both(self.LATE, live)
                with mock.patch.object(tj.os, "fsync", side_effect=OSError):
                    self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("io"))
                self.assertEqual(self.old.read_bytes(), self.LATE)
                self.next(self.LATE)

    def too_large(self, ended=True):
        """A link file that is full, and a row that only .old holds."""
        keep = row("in:pc:open") + row("in:pc:torn")[:-4] + b"\xff\n"
        data = self.fill(keep, ended)
        self.both(data + self.LATE, data)
        return keep, data

    def test_a_row_after_too_large_is_written(self):
        keep, _ = self.too_large()
        self.next(keep + self.LATE)

    def test_neg_a_replay_that_no_ended_turn_makes_room_for_stays_refused(self):
        _, data = self.too_large(ended=False)
        self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("too large"))
        self.assertEqual((self.file.read_bytes(), self.old.read_bytes(), self.new.exists()), (data, data + self.LATE, False))

    def test_neg_a_link_file_past_the_cap_is_refused(self):
        data = self.fill() + self.NOW_ROW * 2
        self.both(self.LATE, data)
        self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("too large"))
        self.assertEqual((self.file.read_bytes(), self.old.read_bytes()), (data, self.LATE))

    def test_neg_a_cut_at_each_step_of_making_room_loses_no_row(self):
        names = ("replace", "ftruncate", "write", "fsync", "unlink")
        for name in names:
            for after in (False, True):
                for error in (Cut, OSError):
                    with self.subTest(name=name, after=after, error=error):
                        keep, _ = self.too_large()
                        real = getattr(os, name)

                        def stop(*args):
                            if after:
                                real(*args)
                            raise error
                        with mock.patch.object(tj.os, name, stop):
                            if error is Cut:
                                with self.assertRaises(Cut):
                                    self.links.append("in:pc:now", "job-now")
                            else:
                                self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("io"))
                        links = self.links.load()[0]
                        self.assertEqual((links[self.LATE_TURN], links["in:pc:open"]), ("job-late", "job-1"))
                        self.assertEqual(tj.turn_state(self.dir, "in:pc:torn"), tj.UNKNOWN)
                        self.next(keep + self.LATE)

    def test_neg_a_swapped_new_file_never_takes_the_place_of_the_old_copy(self):
        _, data = self.too_large()
        make = self.links._make

        def made(raw):
            got = make(raw)
            self.new.unlink()
            self.new.write_bytes(b"")
            return got
        with mock.patch.object(self.links, "_make", made):
            self.assertEqual(self.links.append("in:pc:now", "job-now"), tj.Refused("io"))
        self.assertEqual((self.file.read_bytes(), self.old.read_bytes()), (data, data + self.LATE))


class LongReplyTest(LongUse):
    """A reply line past RECORD_LINE: its time is not read, so its turn is not taken for an ended one."""

    def test_overlong_reply_still_counts_for_the_age(self):
        first = row("in:pc:long") + row("in:pc:only")
        over = {"text": "x" * tj.RECORD_LINE}
        for order in (1, -1):
            with self.subTest(order=order):
                self.fill(first)
                self.say(*[reply("in:pc:long", OLD), reply("in:pc:long", YOUNG, **over)][::order],
                         reply("in:pc:only", YOUNG, **over))
                self.stays(first)

    def test_a_name_across_the_cut_of_a_long_line_is_found(self):
        first = row("in:pc:long")
        for back in range(1, 20, 6):
            with self.subTest(back=back):
                self.fill(first)
                head = b'{"text": "'
                line = head + b"x" * (tj.RECORD_LINE + 1 - back - len(head) - 3) + b'", "key": "reply:long"}\n'
                self.say(reply("in:pc:long", OLD), line)
                self.stays(first)

    def long(self, key, before=b""):
        """A reply line past RECORD_LINE with key (JSON source of a field) behind the long text."""
        return b'{' + before + b'"text": "' + b"x" * tj.RECORD_LINE + b'", ' + key + b', "kind": "reply"}\n'

    def test_a_reply_key_in_any_spelling_is_found(self):
        first = row("in:pc:long")
        name = "".join("\\u%04x" % ord(c) for c in "key").encode()
        ident = "".join("\\u%04X" % ord(c) for c in "reply:long").encode()
        for key in (b'"key"' + b" " * 5000 + b":" + b"\t" * 5000 + b'"reply:long"', b'"key": "reply:l\\u006fng"',
                    b'"key": "' + ident + b'"', b'"' + name + b'":"reply:long"', b'"a": "\\\\\\"", "key": "reply:long"',
                    b'"a": [{"b": "}]"}, "key"], "key": "reply:long"'):
            with self.subTest(key=key[:40]):
                self.fill(first)
                self.say(reply("in:pc:long", OLD), self.long(key))
                self.stays(first)

    def test_the_key_before_the_long_text_is_found(self):
        first = row("in:pc:long")
        self.fill(first)
        self.say(reply("in:pc:long", OLD), self.long(b'"a": 1', b'"key": "reply:long", '))
        self.stays(first)

    def test_neg_a_key_that_is_not_the_field_of_the_line_protects_nothing(self):
        for key in (b'"a": {"key": "reply:long"}', b'"a": [{"key": "reply:long"}]', b'"a": "\\"key\\": \\"reply:long\\""',
                    b'"key": "in:pc:long", "a": "reply:long"', b'"key": ["reply:long"]', b'"Key": "reply:long"',
                    b'"key": "reply:\\q"', b'"key": "reply:long' + b"x" * 2000 + b'"'):
            with self.subTest(key=key[:40]):
                self.fill(row("in:pc:long"))
                self.say(reply("in:pc:long", OLD), self.long(key))
                self.stays(b"")

    def test_the_scan_gives_the_same_for_every_cut_of_the_line(self):
        line = b'{"a": "\\\\", "\\u006bey" : "reply:l\\u006fng", "b": {"key": "reply:no"}}\n'
        for cut in range(len(line)):
            with self.subTest(cut=cut):
                scan = tj._KeyScan()
                scan.feed(line[:cut])
                scan.feed(line[cut:])
                self.assertEqual(scan.turns, {"in:pc:long"})


class StaticTest(unittest.TestCase):
    def test_no_brain_file_or_card_module_and_brain_tools_unchanged(self):
        banned = ("brain_" + "fs", "talk_" + "card", "brain_" + "tools", "telegram_" + "client", "project_folders",
                  "def heartbeat")
        for name in ("turn_jobs.py", "job_sources.py"):
            text = (ROOT / "jarvis" / name).read_text("utf-8")
            for word in banned:
                self.assertNotIn(word, text, name)
        tools = (ROOT / "jarvis" / ("brain_" + "tools.py")).read_text("utf-8")
        self.assertNotIn("turn_jobs", tools)
        self.assertNotIn("job_sources", tools)
        code = ("import sys; import jarvis.job_sources, jarvis.turn_jobs\n"
                "sys.exit(any(m in sys.modules for m in ('jarvis.brain_' + 'fs', 'jarvis.brain_' + 'tools', 'jarvis.talk_' + 'card')))")
        self.assertEqual(subprocess.run([sys.executable, "-c", code], cwd=ROOT, timeout=60).returncode, 0)


if __name__ == "__main__":
    unittest.main()
