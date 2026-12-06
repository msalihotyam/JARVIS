"""TURNJOBLINK1: turn -> job root links on disk and the per-turn recovery state (temp dirs only)."""

import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from jarvis import job_registry as jr
from jarvis import turn_jobs as tj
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
