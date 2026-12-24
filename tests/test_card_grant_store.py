"""CARDLEDGER1: the grant ledger on disk. Temp folders, fixed times and a fake spawn only."""

import contextlib
import functools
import inspect
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import threading
import tracemalloc
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import card_grant, card_grant_store, shell_card
from jarvis.card_grant import Refused
from tests import test_shell_card
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

DIGEST = "d" * 64
load, commit = card_grant_store.load, card_grant_store.commit


def issued(n=1):
    return card_grant.issue(f"card-{n:032x}", DIGEST, "APPROVED", 1000.0, 100.0, bytes([n]) * 16,
                            book=card_grant.EMPTY).record


def consumed(n=1, at=200.0):
    return {"event": "consumed", "grant_id": issued(n)["grant_id"], "digest": DIGEST, "at": at}


def settled(n=1):
    return {"event": "settled", "grant_id": issued(n)["grant_id"], "outcome": "done"}


def lines(*records):
    return b"".join(map(card_grant_store._line, records))


def restart():
    """What a new process knows: nothing but the files."""
    card_grant_store._SEEN.clear()


def marks(*records):
    return card_grant_store._marks([lines(record) for record in records])[1:]


def two_cut_slots(m, n, short=()):
    """Every slot one or two cut writes leave when mark n is whole in the other slot and line n + 1 landed.

    short: lengths of NUL files shorter than a slot to cut over as well.
    """
    return {m[n + 1][:last] + (m[n][:first] + old[first:])[last:]
            for old in (b"", b"\0" * 74, m[n - 1] if n > 1 else b"", *(b"\0" * size for size in short))
            for first in range(75) for last in range(75)}


def torn_before(slot, m):
    """What _torn said before PK3CARD1 (cd5f1d2): one cut, over nothing, NULs or a mark."""
    k = max(len(os.path.commonprefix([slot, mark])) for mark in m)
    return not slot[k:].strip(b"\0") or any(slot[k:] == mark[k:] for mark in m)


def link_folder(target, link):
    """A link to a folder that needs no extra rights."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.path = self.root / "ledger.jsonl"

    @property
    def lock(self):
        return Path(f"{self.path}.lock")

    def lstat_says(self, st):
        """os.lstat gives st for the ledger and the truth for every other path."""
        real = os.lstat
        return mock.patch.object(os, "lstat", side_effect=lambda p, **kw: st if str(p) == str(self.path)
                                 else real(p, **kw))

    def fstat_says(self, path=None, **change):
        """os.fstat with these fields changed for the ledger (or this path), the truth for every other file."""
        real, ino = os.fstat, os.stat(path or self.path).st_ino

        def fake(fd):
            st = real(fd)
            if st.st_ino != ino:
                return st
            keep = {k: getattr(st, k) for k in dir(st) if k.startswith("st_")}
            return SimpleNamespace(**{**keep, **change})
        return mock.patch.object(os, "fstat", side_effect=fake)

    def put(self, *records):
        for record in records:
            self.assertIs(commit(self.path, record), True)

    def states(self):
        book = load(self.path)
        self.assertIs(type(book), card_grant.Book, book)
        return [g.state for g in book.grants.values()]

    def refuses(self, reason, record=None):
        """Both functions give this exact reason and the file is left as it was."""
        before = self.path.read_bytes() if self.path.is_file() else None
        self.assertEqual(load(self.path), Refused(reason))
        self.assertEqual(commit(self.path, record or issued(9)), Refused(reason))
        self.assertEqual(self.path.read_bytes() if self.path.is_file() else None, before)


class RunTest(test_shell_card.Base):
    """The ledger under the real shell_card.run_card, with a fake spawn."""

    def setUp(self):
        super().setUp()
        self.path = self.root / "ledger.jsonl"
        self.durable = functools.partial(commit, self.path)
        done = card_grant.issue(test_shell_card.CARD_ID, self.card()["digest"], "APPROVED", 1000.0, 100.0,
                                b"\x01" * 16, book=card_grant.EMPTY)
        self.gid, self.stale = done.grant.grant_id, done.book
        self.assertIs(self.durable(done.record), True)

    def state(self):
        return load(self.path).grants[self.gid].state

    def refused_run(self, book, reason):
        out, spawn = self.run_card(self.gid, book, commit=self.durable)
        self.assertEqual((out.status, out.reason, spawn.calls), (shell_card.REFUSED, reason, []))

    def test_consumed_grant_stays_consumed_after_restart(self):
        out, spawn = self.run_card(self.gid, load(self.path), commit=self.durable)
        self.assertEqual((out.status, len(spawn.calls)), (shell_card.DONE, 1))
        self.assertEqual(self.state(), "consumed")  # stopped before the outcome was written
        self.refused_run(load(self.path), "grant:already_consumed")
        self.refused_run(self.stale, "grant:not_committed")  # memory says issued, the file says no
        self.assertEqual(self.durable(out.records[0]), Refused("already_consumed"))
        self.assertIs(self.durable(out.records[1]), True)
        self.assertEqual(self.state(), "done")
        self.refused_run(self.stale, "grant:not_committed")

    def test_write_failure_blocks_the_run(self):
        with mock.patch.object(os, "fsync", side_effect=OSError("disk")) as sync:
            self.refused_run(self.stale, "grant:not_committed")
        self.assertEqual(sync.call_count, 1)
        self.assertEqual(self.state(), "consumed")  # the line landed: spent, never a second try
        self.refused_run(self.stale, "grant:not_committed")

    def test_a_broken_ledger_blocks_the_run(self):
        with open(self.path, "ab") as fh:
            fh.write(b"{")
        self.refused_run(self.stale, "grant:not_committed")

    def test_a_lost_ledger_cannot_spend_an_old_grant(self):
        self.path.unlink()
        self.refused_run(self.stale, "grant:not_committed")
        self.assertFalse(self.path.exists())


class LedgerTest(_Base):
    def test_all_three_events_replay_and_the_bytes_only_grow(self):
        seen = b""
        for record in (issued(1), issued(2), consumed(1), settled(1)):
            self.put(record)
            raw = self.path.read_bytes()
            self.assertEqual(raw, seen + lines(record))
            seen = raw
        self.assertEqual(self.states(), ["done", "issued"])

    def test_load_of_an_absent_file_is_empty_and_writes_nothing(self):
        self.assertEqual(self.states(), [])
        self.assertEqual(os.listdir(self.root), [])

    def test_true_comes_only_after_the_line_is_fsynced(self):
        at_sync = []
        with mock.patch.object(os, "fsync", side_effect=lambda fd: at_sync.append(self.path.read_bytes())):
            self.put(issued())
        self.assertEqual(at_sync, [lines(issued())] * 2)  # the ledger, then the mark

    def test_the_rules_of_card_grant_come_back_as_they_are(self):
        self.assertEqual(commit(self.path, consumed()), Refused("unknown_grant"))
        self.assertFalse(self.path.exists())
        self.put(issued())
        self.assertEqual(commit(self.path, issued()), Refused("already_issued"))
        self.assertEqual(commit(self.path, consumed(at=1000.0)), Refused("expired"))
        self.assertEqual(commit(self.path, {**consumed(), "digest": "e" * 64}), Refused("action_changed"))
        self.assertEqual(commit(self.path, settled()), Refused("not_consumed"))
        self.put(consumed())
        self.assertEqual(commit(self.path, consumed()), Refused("already_consumed"))
        self.assertEqual(self.path.read_bytes(), lines(issued(), consumed()))

    def test_a_record_that_is_no_dict_is_malformed(self):
        class Sub(dict):
            pass

        for bad in (None, 1, "x", [], list(issued().items()), Sub(issued())):
            with self.subTest(bad=repr(bad)[:40]):
                self.assertEqual(commit(self.path, bad), Refused("malformed"))
        self.assertFalse(self.path.exists())

    def test_hostile_values_are_malformed_and_never_raise(self):
        def check(value):
            for record in ({}, {"event": value}, {**issued(), "grant_id": value}, {**issued(), "card_id": value},
                           {**issued(), "digest": value}, {**issued(), "extra": value}, {1: value}):
                self.assertEqual(commit(self.path, record), Refused("malformed"))

        each(self, (*HOSTILE_TEXT, *HOSTILE_NUMBERS, [], {}), check)
        self.assertFalse(self.path.exists())

    def test_a_wide_record_is_refused_before_it_is_copied(self):
        wide = dict.fromkeys(range(200_000))
        commit(self.path, {})  # first-use allocations are not the record's
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertEqual(commit(self.path, wide), Refused("malformed"))
        self.assertLess(tracemalloc.get_traced_memory()[1], sys.getsizeof(wide) // 10)

    def test_the_record_is_copied_before_it_is_checked(self):
        record, real = issued(), card_grant.rebuild

        def rebuild(records):
            out = real(records)
            record["extra"] = object()
            return out

        with mock.patch.object(card_grant, "rebuild", side_effect=rebuild):
            self.assertIs(commit(self.path, record), True)
        self.assertEqual(self.states(), ["issued"])

    def test_an_unexpected_error_is_a_refusal(self):
        self.put(issued())
        with mock.patch.object(card_grant, "rebuild", side_effect=RuntimeError("boom")):
            self.refuses("internal_error")


class PathTest(_Base):
    def test_path_has_no_default(self):
        public = [f for name, f in vars(card_grant_store).items()
                  if inspect.isfunction(f) and not name.startswith("_")]
        self.assertEqual({f.__name__ for f in public}, {"load", "commit"})
        for func in public:
            with self.subTest(func=func.__name__):
                for param in inspect.signature(func).parameters.values():
                    self.assertIs(param.default, inspect.Parameter.empty)

    def test_a_path_that_is_not_an_absolute_str_is_refused(self):
        class Raises:
            def __fspath__(self):
                raise RuntimeError("boom")

        for bad in (None, 1, "", "ledger.jsonl", os.path.join("a", "b"), os.fsencode(self.path), Raises()):
            with self.subTest(bad=repr(bad)[:40]):
                self.assertEqual(load(bad), Refused("bad_path"))
                self.assertEqual(commit(bad, issued()), Refused("bad_path"))

    @unittest.skipUnless(os.name == "nt", "drive letters")
    def test_only_a_drive_path_that_names_one_file_is_taken(self):
        no = mock.Mock(side_effect=AssertionError("touched"))
        for kind, paths in {
            "share": (r"\\server\share\l.jsonl", "//server/share/l.jsonl", r"\/server/share/l.jsonl"),
            "device": (r"\\?\C:\l.jsonl", r"\\.\C:\l.jsonl", r"\\?\UNC\server\share\l.jsonl", r"\??\C:\l.jsonl"),
            "no drive": (r"\l.jsonl", "/l.jsonl", "C:l.jsonl"),
            "second spelling": (r"C:\a\l.jsonl:x", r"C:\a\l.jsonl.", "C:\\a\\l.jsonl ", "C:\\a\\", "C:\\"),
        }.items():
            for path in paths:
                # isabs as 3.11 and 3.12 answer it; nothing may reach the disk or the network
                with (self.subTest(kind=kind, path=path), mock.patch.object(os.path, "isabs", return_value=True),
                      mock.patch.object(os, "open", no), mock.patch.object(os, "lstat", no),
                      mock.patch.object(os.path, "realpath", no)):
                    self.assertEqual(load(path), Refused("bad_path"))
                    self.assertEqual(commit(path, issued()), Refused("bad_path"))

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_a_junction_in_any_parent_is_refused(self):
        import _winapi
        target, link = self.root / "target", self.root / "link"
        (target / "sub").mkdir(parents=True)
        _winapi.CreateJunction(str(target), str(link))
        self.addCleanup(os.rmdir, link)
        for folder in (link, link / "sub"):
            with self.subTest(folder=folder.name):
                self.path = folder / "ledger.jsonl"
                self.assertEqual(commit(self.path, issued()), Refused("not_plain_file"))
                self.assertEqual(load(self.path), Refused("not_plain_file"))
        self.assertEqual([p.name for p in target.rglob("*")], ["sub"])

    def test_ledger_named_lock_refused(self):
        self.put(issued())
        before = self.lock.read_bytes()
        no = mock.Mock(side_effect=AssertionError("touched"))
        for name in ("ledger.jsonl.lock", "LEDGER.JSONL.LOCK", "x.Lock", "ledger.jsonl.lock.lock"):
            with (self.subTest(name=name), mock.patch.object(os, "open", no), mock.patch.object(os, "lstat", no),
                  mock.patch.object(os.path, "realpath", no)):
                self.assertEqual(load(self.root / name), Refused("bad_path"))
                self.assertEqual(commit(self.root / name, issued(2)), Refused("bad_path"))
        self.assertEqual(self.lock.read_bytes(), before)
        self.path = self.root / "ledger.lock.jsonl"  # only the ending counts
        self.put(issued())

    def test_linked_parent_refused_before_realpath(self):
        target, link = self.root / "target", self.root / "link"
        (target / "sub").mkdir(parents=True)
        link_folder(target, link)
        self.addCleanup(os.rmdir if os.name == "nt" else os.unlink, link)
        for folder in (link, link / "sub", self.root / "none" / ".." / "link"):
            path = folder / "ledger.jsonl"
            with (self.subTest(folder=str(folder)),
                  mock.patch.object(os.path, "realpath", side_effect=AssertionError("followed"))):
                self.assertEqual(load(path), Refused("not_plain_file"))
                self.assertEqual(commit(path, issued()), Refused("not_plain_file"))
        self.assertEqual([p.name for p in target.rglob("*")], ["sub"])

    def test_only_a_reparse_point_that_stands_for_another_name_is_a_link(self):
        folder = os.lstat(self.root).st_mode
        for want, st in ((True, SimpleNamespace(st_mode=folder, st_reparse_tag=0xA0000003)),  # junction, mount point
                         (True, SimpleNamespace(st_mode=0o120777)),  # symlink
                         (False, SimpleNamespace(st_mode=folder, st_reparse_tag=0x9000001A)),  # a synced folder
                         (False, SimpleNamespace(st_mode=folder))):
            with self.subTest(st=st):
                self.assertIs(card_grant_store._link(st), want)

    def test_a_missing_folder_is_not_created(self):
        self.path = self.root / "none" / "ledger.jsonl"
        self.assertEqual(commit(self.path, issued()), Refused("write_failed"))
        self.assertEqual(os.listdir(self.root), [])


class FileTest(_Base):
    def test_broken_line_refuses_all(self):
        good = lines(issued())
        broken = (b"garbage\n", good[:-1], b"\xff\n", good[:-1] + b"\r\n", b"\n", b"\t" + good, b"\0" * 8,
                  b'{"a":NaN}\n', b'{"a":-Infinity}\n', b'{"a": 1}\n', b'{"event":"issued",' + good[1:],
                  deep_json().encode() + b"\n")
        for prefix in (b"", lines(issued(2))):
            for raw in broken:
                with self.subTest(raw=raw[:40], after_good=bool(prefix)):
                    self.path.write_bytes(prefix + raw)
                    self.refuses("corrupt_file")
        for text in HOSTILE_JSON:
            with self.subTest(text=text[:40]):
                self.path.write_bytes(good + text.encode() + b"\n")
                self.assertIn(load(self.path), (Refused("corrupt_file"), Refused("corrupt_log")))

    def test_well_formed_lines_that_do_not_replay_refuse_all(self):
        one = issued()
        for raw in (b"{}\n", b"[]\n", lines(one, {}), lines(one, one), lines(consumed()), lines(consumed(), one),
                    lines(one, consumed(), consumed()), lines(one, settled()),
                    lines(one, {**consumed(), "digest": "e" * 64})):
            with self.subTest(raw=raw[:60]):
                self.path.write_bytes(raw)
                self.refuses("corrupt_log")

    def test_an_oversize_file_is_refused(self):
        self.put(issued())
        os.truncate(self.path, card_grant_store.MAX_BYTES + 1)
        self.assertEqual(load(self.path), Refused("too_large"))
        self.assertEqual(commit(self.path, consumed()), Refused("too_large"))

    def test_a_record_past_the_cap_is_store_full(self):
        self.put(issued())
        full = len(lines(issued(), consumed()))
        with mock.patch.object(card_grant_store, "MAX_BYTES", full - 1):
            self.assertEqual(commit(self.path, consumed()), Refused("store_full"))
            self.assertEqual(self.states(), ["issued"])
        with mock.patch.object(card_grant_store, "MAX_BYTES", full):
            self.put(consumed())
            self.assertEqual(self.states(), ["consumed"])

    def test_a_folder_or_a_second_name_is_not_a_plain_file(self):
        self.path.mkdir()
        self.refuses("not_plain_file")
        self.path.rmdir()
        self.put(issued())
        os.link(self.path, self.root / "other")
        self.refuses("not_plain_file")

    def test_a_reparse_point_is_not_a_plain_file(self):
        self.put(issued())
        real = os.lstat(self.path)
        fake = SimpleNamespace(st_mode=real.st_mode, st_nlink=1, st_dev=real.st_dev, st_ino=real.st_ino,
                               st_file_attributes=card_grant_store._REPARSE)
        with self.lstat_says(fake):
            self.assertEqual(load(self.path), Refused("not_plain_file"))

    def test_a_file_swapped_before_the_open_is_refused(self):
        self.put(issued())
        other = self.root / "other"
        other.write_bytes(self.path.read_bytes())
        with self.lstat_says(os.lstat(other)):
            self.assertEqual(load(self.path), Refused("not_plain_file"))

    def opened_as(self, **change):
        """Read and append both refuse a ledger whose open handle says this."""
        raw, seen = self.path.read_bytes(), os.lstat(self.path)
        with self.subTest(**change), self.fstat_says(**change):
            self.assertEqual(load(self.path), Refused("not_plain_file"))
            self.assertEqual(card_grant_store._append(self.path, b"x", len(raw), seen), Refused("file_changed"))
        self.assertEqual(self.path.read_bytes(), raw)

    def test_an_open_file_that_is_not_plain_is_refused(self):
        self.put(issued())
        self.opened_as(st_nlink=2)
        self.opened_as(st_file_attributes=card_grant_store._REPARSE)

    def test_same_needs_plain_time(self):
        """The identity alone is not enough: the file must be plain at the time it is looked at again."""
        self.put(issued())
        seen = os.lstat(self.path)
        self.assertTrue(card_grant_store._same(seen, seen))
        for change in ({"st_nlink": 2}, {"st_file_attributes": card_grant_store._REPARSE},
                       {"st_mode": os.lstat(self.root).st_mode}):
            for path in (self.path, self.lock):
                with self.subTest(path=path.name, **change), self.fstat_says(path, **change):
                    fd = os.open(path, os.O_RDONLY)
                    self.addCleanup(os.close, fd)
                    self.assertFalse(card_grant_store._same(os.lstat(path), os.fstat(fd)))
                    self.refuses("not_plain_file")

    def test_the_same_inode_on_another_device_is_refused(self):
        self.put(issued())
        self.opened_as(st_dev=os.lstat(self.path).st_dev + 1)

    def test_no_more_than_the_cap_plus_one_is_read(self):
        self.put(issued())
        sizes = []

        class Spy(io.BufferedReader):
            def read(self, n=-1):
                sizes.append(n)
                return super().read(n)

        with mock.patch.object(card_grant_store, "open", create=True,
                               side_effect=lambda fd, mode: Spy(io.FileIO(fd, mode))):
            self.assertEqual(self.states(), ["issued"])
        self.assertEqual(sizes, [card_grant_store.MAX_BYTES + 1])

    def test_new_files_are_for_the_owner_only(self):
        real, modes = os.open, {}

        def spy(path, flags, mode=0o777):
            if flags & os.O_CREAT:
                modes[os.path.basename(path)] = mode
            return real(path, flags, mode)

        with mock.patch.object(os, "open", side_effect=spy):
            self.put(issued())
        self.assertEqual(modes, {"ledger.jsonl": 0o600, "ledger.jsonl.lock": 0o600})

    def test_a_file_that_cannot_be_read_is_not_an_empty_one(self):
        self.put(issued())
        for name in ("lstat", "open"):
            with self.subTest(name=name), mock.patch.object(os, name, side_effect=PermissionError("no")):
                self.assertEqual(load(self.path), Refused("unreadable"))
                self.assertEqual(commit(self.path, consumed()), Refused("unreadable"))
        self.assertEqual(load(str(self.path) + "\0"), Refused("unreadable"))


class MarkTest(_Base):
    """A ledger that lost lines is refused, whatever is left of it."""

    def test_a_ledger_behind_its_mark_is_refused(self):
        for name, left in {"last line cut": lines(issued()), "emptied": b"", "deleted": None,
                           "replaced": lines(issued(2), consumed(2))}.items():
            for fresh in (False, True):
                with self.subTest(left=name, fresh=fresh):
                    self.path = self.root / f"{name}-{fresh}.jsonl"
                    self.put(issued(), consumed())
                    self.path.unlink()
                    if left is not None:
                        self.path.write_bytes(left)
                    if fresh:
                        restart()
                    self.refuses("corrupt_log")

    def test_the_process_remembers_when_the_lock_file_is_gone(self):
        for left in (lines(issued()), None):
            with self.subTest(left=left):
                self.path = self.root / f"{left is None}.jsonl"
                self.put(issued(), consumed())
                self.lock.unlink()
                self.path.unlink()
                if left is not None:
                    self.path.write_bytes(left)
                self.refuses("corrupt_log")

    def test_a_mark_that_is_not_one_is_refused(self):
        self.put(issued())
        good = self.lock.read_bytes()
        for bad in (b"x", b"\0" * len(good), good[:-1], good + b"x", b"-0000001" + good[8:], b"00000000" + good[8:]):
            with self.subTest(bad=bad[:12]):
                self.lock.write_bytes(bad)
                self.refuses("corrupt_log")
        self.lock.write_bytes(good)
        self.assertEqual(self.states(), ["issued"])

    def test_torn_mark_write_keeps_old_mark(self):
        real = os.write
        records = (issued(1), issued(2), issued(3), consumed(1))
        for before in (1, 2, 3):  # the slot written next: absent, then holding an older mark
            for cut in (0, 1, 8, 9, 40, 73):
                with self.subTest(before=before, cut=cut):
                    self.path = self.root / f"{before}-{cut}.jsonl"
                    self.put(*records[:before])
                    with mock.patch.object(os, "write", side_effect=lambda fd, data, n=cut: real(fd, data[:n])):
                        self.assertEqual(commit(self.path, records[before]), Refused("unknown"))
                    self.assertIn(marks(*records[:before])[-1], self.lock.read_bytes())
                    restart()
                    self.assertEqual(len(self.states()), min(before + 1, 3))  # the line landed and counts
                    self.assertIn(marks(*records[:before + 1])[-1], self.lock.read_bytes())
                    self.put(issued(5))

    def test_a_cut_write_that_left_nuls_keeps_the_old_mark(self):
        self.put(issued(1), issued(2))
        one, two = marks(issued(1), issued(2))
        for torn in (b"\0" * 74, two[:20] + b"\0" * 54):
            for whole in (torn + two, two + torn):
                with self.subTest(whole=whole):
                    self.lock.write_bytes(whole)
                    restart()
                    self.assertEqual(self.states(), ["issued"] * 2)

    def test_a_slot_that_no_cut_write_leaves_is_refused(self):
        self.put(issued(1), issued(2))
        one, two = marks(issued(1), issued(2))
        longer, other = marks(issued(1), issued(2), issued(3))[-1], marks(issued(1), consumed(1))[-1]
        for name, slot in {"longer": longer, "other line": other, "junk": b"x" * 74, "short junk": b"x",
                           "junk after a start": two[:20] + b"x" * 54, "junk after nuls": b"\0" * 73 + b"x"}.items():
            for whole in (two + slot, slot.ljust(74, b"x") + two):
                with self.subTest(slot=name, whole=whole):
                    self.lock.write_bytes(whole)
                    restart()
                    self.refuses("corrupt_log")
        for more in (b"\0", b"x", one):
            with self.subTest(more=more):
                self.lock.write_bytes(one + two + more)
                restart()
                self.refuses("corrupt_log")

    def test_no_write_goes_over_the_newest_mark(self):
        records = (issued(1), issued(2), issued(3), issued(4))
        m = marks(*records)
        for record, want in zip(records, (m[0], m[0] + m[1], m[2] + m[1], m[2] + m[3]), strict=True):
            self.put(record)
            self.assertEqual(self.lock.read_bytes(), want)

    def test_a_write_after_a_repaired_mark_goes_to_the_other_slot(self):
        records = (issued(1), issued(2), issued(3))
        m = marks(*records)
        self.put(records[0])
        with open(self.path, "ab") as fh:
            fh.write(lines(records[1]))
        restart()
        self.put(records[2])
        self.assertEqual(self.lock.read_bytes(), m[2] + m[1])

    def test_a_lock_file_with_one_mark_is_still_read(self):
        self.put(issued(1), issued(2))
        self.lock.write_bytes(marks(issued(1), issued(2))[-1])  # as written before there were two slots
        restart()
        self.put(issued(3))
        self.assertEqual(self.states(), ["issued"] * 3)

    def test_a_line_past_the_mark_counts_and_moves_the_mark(self):
        self.put(issued())
        with mock.patch.object(os, "fsync", side_effect=OSError("disk")):
            self.assertEqual(commit(self.path, consumed()), Refused("unknown"))
        restart()
        self.assertEqual(self.states(), ["consumed"])
        restart()
        self.path.write_bytes(lines(issued()))
        self.refuses("corrupt_log")

    def test_the_ledger_is_durable_before_its_mark_moves(self):
        self.put(issued())
        with mock.patch.object(os, "fsync", side_effect=OSError("disk")):
            self.assertEqual(commit(self.path, consumed()), Refused("unknown"))
        restart()
        synced = []
        with mock.patch.object(os, "fsync", side_effect=lambda fd: synced.append(os.fstat(fd).st_ino)):
            self.assertEqual(self.states(), ["consumed"])
        self.assertEqual(synced, [os.stat(self.path).st_ino, os.stat(self.lock).st_ino])

    def test_a_ledger_swapped_before_its_sync_does_not_move_the_mark(self):
        self.put(issued())
        restart()
        self.lock.write_bytes(b"")
        other = self.root / "other"
        other.write_bytes(self.path.read_bytes())
        real = card_grant_store._sync
        with mock.patch.object(card_grant_store, "_sync", side_effect=lambda path, _: real(path, os.lstat(other))):
            self.assertEqual(load(self.path), Refused("write_failed"))
        self.assertEqual(self.lock.read_bytes(), b"")
        self.assertEqual(self.states(), ["issued"])

    def test_a_ledger_made_during_a_load_is_not_a_lost_one(self):
        real = card_grant_store._take

        def take(path, create):
            fd = real(path, create)
            if not create:
                self.put(issued())  # another thread's first commit
            return fd

        with mock.patch.object(card_grant_store, "_take", side_effect=take):
            self.assertEqual(load(self.path), card_grant.EMPTY)
        self.assertEqual(self.states(), ["issued"])

    def test_a_mark_that_cannot_be_moved_is_a_refusal(self):
        self.put(issued())
        with open(self.path, "ab") as fh:
            fh.write(lines(consumed()))
        with mock.patch.object(os, "fsync", side_effect=OSError("disk")):
            self.refuses("write_failed")
        with mock.patch.object(os, "write", return_value=1):
            self.lock.write_bytes(b"")
            self.refuses("write_failed")

    def test_no_true_without_the_mark(self):
        for error in (OSError("disk"), RuntimeError("boom")):
            with self.subTest(error=repr(error)):
                self.path = self.root / f"{type(error).__name__}.jsonl"
                with mock.patch.object(os, "fsync", side_effect=[None, error]):
                    self.assertEqual(commit(self.path, issued()), Refused("unknown"))
                self.assertEqual(self.states(), ["issued"])


class TornMarkTest(_Base):
    """PK3CARD1: two cut mark writes into one slot, the newest whole mark in the other one."""

    RECORDS = (issued(1), issued(2), issued(3))

    def two_cuts(self, before, record, first=40, second=20):
        """Another process is cut while it writes the known mark again, then this one while it writes the next mark."""
        self.put(*before)
        real, mine = os.write, dict(card_grant_store._SEEN)
        restart()
        with mock.patch.object(os, "write", side_effect=lambda fd, data: real(fd, data[:first])):
            self.assertEqual(load(self.path), Refused("write_failed"))
        card_grant_store._SEEN.update(mine)
        with mock.patch.object(os, "write", side_effect=lambda fd, data: real(fd, data[:second])):
            self.assertEqual(commit(self.path, record), Refused("unknown"))
        restart()

    def locked(self, *slots):
        """The three records with these slots in the lock file, seen by a new process."""
        self.path.write_bytes(lines(*self.RECORDS))
        self.lock.write_bytes(b"".join(slots))
        restart()

    def test_no_whole_mark_still_refused(self):
        one, two, three = marks(*self.RECORDS)
        cut, twice = two[:40] + one[40:], three[:20] + two[20:40] + one[40:]
        for name, slots in {"one cut each": (cut, three[:40] + two[40:]), "two cuts each": (twice, twice),
                            "two cuts then one": (twice, cut), "nothing in the other": (twice,),
                            "nuls in the other": (twice, b"\0" * 74), "the whole one cut": (twice, two[:73])}.items():
            for order in (slots, slots[::-1]):
                with self.subTest(slots=name, first=order[0][:12]):
                    self.locked(*order)
                    self.refuses("corrupt_log")

    def test_changed_mark_still_refused(self):
        one, two, three = marks(*self.RECORDS)
        good = three[:20] + two[20:40] + one[40:]
        for name, slot in {
                "changed byte in the start": good[:12] + b"x" + good[13:],
                "changed byte in the middle": good[:30] + b"x" + good[31:],
                "changed byte where the end begins": good[:40] + b"x" + good[41:],
                "changed byte in the end": good[:60] + b"x" + good[61:],
                "junk end": good[:40] + b"x" * 34, "nuls inside": good[:40] + b"\0" * 10 + good[50:],
                "junk after nuls": good[:40] + b"\0" * 33 + b"x",
                "middle of an older mark": three[:20] + one[20:40] + b"\0" * 34,
                "three cuts": three[:15] + two[15:30] + three[30:45] + one[45:],
                "piece of the empty mark": good[:40] + b"0" * 10 + good[50:],
                "start of an unknown mark": marks(*self.RECORDS, issued(4))[-1][:20] + two[20:40] + one[40:],
        }.items():
            for slots in ((two, slot), (slot, two)):
                with self.subTest(slot=name, first=slots[0][:12]):
                    self.locked(*slots)
                    self.refuses("corrupt_log")

    def test_used_grant_not_usable_after_recovery(self):
        for name, back in {"last line lost": lines(issued(1), issued(2)), "whole ledger": None}.items():
            with self.subTest(name):
                self.path = self.root / f"{name}.jsonl"
                self.two_cuts((issued(1), issued(2)), consumed(1))
                if back is not None:  # the spent line is gone, the start of its mark is not
                    self.path.write_bytes(back)
                    self.refuses("corrupt_log")
                    continue
                self.assertEqual(self.states(), ["consumed", "issued"])
                for record in (consumed(1), consumed(1, at=300.0), issued(1)):
                    self.assertIs(type(commit(self.path, record)), Refused)
                self.assertEqual(self.states(), ["consumed", "issued"])
                self.path.write_bytes(lines(issued(1), issued(2)))  # recovery wrote the mark that knows the spent line
                restart()
                self.refuses("corrupt_log")

    def test_two_torn_marks_recover_from_whole_one(self):
        for before in (1, 2, 9):  # the slot was absent, held an older mark, and the count gets one digit more
            for first, second in ((40, 20), (73, 1), (40, 7), (9, 8), (20, 40), (20, 0)):
                with self.subTest(before=before, first=first, second=second):
                    self.path = self.root / f"{before}-{first}-{second}.jsonl"
                    records = [issued(n) for n in range(1, before + 2)]
                    self.two_cuts(records[:-1], records[-1], first, second)
                    self.assertIn(marks(*records[:-1])[-1], self.lock.read_bytes())
                    self.assertEqual(self.states(), ["issued"] * (before + 1))  # the line landed and counts
                    self.assertIn(marks(*records)[-1], self.lock.read_bytes())
                    self.put(issued(20))
        one, two, three = marks(*self.RECORDS)
        self.path = self.root / "nuls.jsonl"
        self.locked(two, three[:20] + two[20:40] + b"\0" * 34)
        self.assertEqual(self.states(), ["issued"] * 3)

    def test_count_rewritten_downward_with_lost_line_refused(self):
        one, two, three = marks(*self.RECORDS)
        for digit in (b"0", b"1"):
            slot = three[:7] + digit + two[8:40] + one[40:]
            for slots in ((two, slot), (slot, two)):
                with self.subTest(digit=digit, first=slots[0][:12]):
                    self.locked(*slots)
                    self.path.write_bytes(lines(*self.RECORDS[:2]))
                    self.refuses("corrupt_log")

    def test_whole_newer_mark_with_a_changed_digit_refused(self):
        m = card_grant_store._marks([lines(r) for r in self.RECORDS])
        legal, tried = two_cut_slots(m, 2), 0
        for i in range(73):
            slot = m[3][:i] + m[2][i:i + 1] + m[3][i + 1:]
            if slot in legal or torn_before(slot, m):  # whole, or a count that reads as start of 2, end of 3
                continue
            tried += 1
            for slots in ((m[2], slot), (slot, m[2])):
                with self.subTest(changed=i, first=slots[0][:12]):
                    self.locked(*slots)
                    self.refuses("corrupt_log")
        self.assertGreater(tried, 50)

    def test_two_cuts_a_line_too_far_or_over_the_empty_mark_refused(self):
        one, _, three = marks(*self.RECORDS)
        empty = card_grant_store._mark([])
        for name, slots, left in (("mark of line 3 over mark 1", (one, three[:20] + one[20:40]), 3),
                                  ("a piece of the empty mark", (empty, one[:20] + empty[20:40]), 1)):
            with self.subTest(slots=name):
                self.locked(*slots)
                self.path.write_bytes(lines(*self.RECORDS[:left]))
                self.refuses("corrupt_log")

    def test_swapped_last_line_that_reads_as_two_cuts_is_accepted(self):
        """Pinned, not wanted: the slot is byte for byte what two cuts leave for the line that is there now."""
        first = self.RECORDS[:2]
        two = marks(*first)[-1]
        # the lost line's mark has its first hash digit in common with mark 2, the new line's mark has not
        lost = next(r for r in map(issued, range(3, 250)) if marks(*first, r)[-1][9] == two[9])
        new = next(r for r in map(issued, range(3, 250)) if marks(*first, r)[-1][9] != two[9])
        slot = marks(*first, lost)[-1][:10] + two[10:40] + marks(*first)[0][40:]
        self.assertIn(slot, two_cut_slots(card_grant_store._marks([lines(r) for r in (*first, new)]), 2))
        for slots in ((two, slot), (slot, two)):
            with self.subTest(first=slots[0][:12]):
                self.locked(*slots)
                self.path.write_bytes(lines(*first, new))
                self.assertEqual(self.states(), ["issued"] * 3)


class TornTableTest(_Base):
    """PK3CARD1FIX: past what was accepted before PK3CARD1 there are only pure cuts with every ledger line there."""

    COUNTS = (1, 2, 8, 9, 10, 99, 100)  # of the whole mark in the other slot
    CUTS = (0, 1, 6, 7, 8, 9, 40, 73, 74)
    SHORT = (1, 10, 41, 73)  # NUL files that end inside the slot

    def marks_to(self, n):
        return card_grant_store._marks([lines(issued(i)) for i in range(1, n + 1)])

    def test_every_state_of_this_file_and_every_pure_cut(self):
        real, seen = card_grant_store._torn, []

        def spy(slot, m, newest):
            seen.append((slot, tuple(m), newest))
            return real(slot, m, newest)

        load_tests = unittest.defaultTestLoader.loadTestsFromTestCase
        with mock.patch.object(card_grant_store, "_torn", spy):
            for case in (MarkTest, TornMarkTest, WriterTest):
                load_tests(case).run(unittest.TestResult())
        self.assertGreater(len(set(seen)), 100)
        for slot, m, newest in set(seen):
            with self.subTest(slot=slot[:12], lines=len(m) - 1):
                got, n = real(slot, m, newest), m.index(newest)
                if got != torn_before(slot, m):
                    self.assertTrue(got and n == len(m) - 2 and slot in two_cut_slots(m, n))
        for n in self.COUNTS:
            m = self.marks_to(n + 1)
            for slot in two_cut_slots(m, n, self.SHORT):
                self.assertTrue(real(slot, m, m[n]), (n, slot[:12]))
                if real(slot, m[:-1], m[n]) != torn_before(slot, m[:-1]):  # the last line is lost
                    self.fail(f"lost line {n + 1}: {slot[:12]}")

    def short_nul_slots(self, m):
        """Two cuts over a NUL file that ends inside the slot: mark 3 starts, mark 2 goes on, NULs to the end."""
        for size, first, last in ((41, 40, 20), (41, 30, 9), (41, 21, 20), (21, 20, 9), (73, 72, 40)):
            slot = m[3][:last] + m[2][last:first] + b"\0" * (size - first)
            self.assertIn(slot, two_cut_slots(m, 2, (size,)))
            self.assertNotIn(slot, two_cut_slots(m, 2))
            yield size, slot

    def test_short_nul_slot_with_a_lost_line_or_in_front_refused(self):
        records = (issued(1), issued(2), consumed(1))
        m = card_grant_store._marks([lines(r) for r in records])
        for size, slot in self.short_nul_slots(m):
            for name, left, slots in (("the spent line is lost", records[:2], (m[2], slot)),
                                      ("two lines are lost", records[:1], (m[2], slot)),
                                      ("in front of the whole mark", records, (slot, m[2]))):
                with self.subTest(name, size=size, slot=slot[:12]):
                    self.path.write_bytes(lines(*left))
                    self.lock.write_bytes(b"".join(slots))
                    restart()
                    self.refuses("corrupt_log")

    def test_short_nul_slot_loads_with_every_line_there(self):
        """Pinned: refused before PK3CARD1, accepted now; the spent grant stays spent."""
        records = (issued(1), issued(2), consumed(1))
        m = card_grant_store._marks([lines(r) for r in records])
        for size, slot in self.short_nul_slots(m):
            with self.subTest(size=size, slot=slot[:12]):
                self.assertFalse(torn_before(slot, m))
                self.path.write_bytes(lines(*records))
                self.lock.write_bytes(m[2] + slot)
                restart()
                self.assertEqual(self.states(), ["consumed", "issued"])
                self.assertIs(type(commit(self.path, consumed(1, at=300.0))), Refused)
                self.assertEqual(self.lock.read_bytes(), m[2] + m[3])  # the torn mark is whole again

    def test_pure_cuts_load_in_both_slot_orders(self):
        for n in self.COUNTS:
            m, whole = self.marks_to(n + 1), lines(*map(issued, range(1, n + 2)))
            for old in (b"\0" * 74, m[n - 1])[:n]:
                for first, last in itertools.product(self.CUTS, (0, 7, 8, 9, 20, 74)):
                    slot = m[n + 1][:last] + (m[n][:first] + old[first:])[last:]
                    for slots in ((m[n], slot), (slot, m[n])):
                        with self.subTest(n=n, first=first, last=last, order=slots[0] == slot):
                            self.path.write_bytes(whole)
                            self.lock.write_bytes(b"".join(slots))
                            restart()
                            self.assertEqual(len(self.states()), n + 1)

    def test_one_changed_byte_adds_no_state(self):
        for n in (1, 2, 9):
            m = self.marks_to(n + 1)
            legal = two_cut_slots(m, n)
            starts = {m[n + 1][:last] + (m[n][:first] + m[n - 1][first:])[last:]
                      for first, last in itertools.product(self.CUTS, repeat=2)}
            for slot, i in itertools.product(starts, range(74)):
                for byte in {mark[i] for mark in m} | {0, 120}:
                    bad = slot[:i] + bytes([byte]) + slot[i + 1:]
                    for left in (m, m[:-1]):  # every line there, the last one lost
                        if card_grant_store._torn(bad, left, m[n]) != torn_before(bad, left):
                            self.assertTrue(left is m and bad in legal, (n, i, byte, len(left), slot[:12]))


CHILD = """
import json, os, sys, time
from jarvis import card_grant_store as store
real = os.fstat
def slow(fd):  # widens the gap between the check and the write
    time.sleep(0.005)
    return real(fd)
os.fstat, store._WAIT_S = slow, 100.0
print("ready", flush=True)
for line in sys.stdin:
    got = store.commit(sys.argv[1], json.loads(line))
    print("True" if got is True else got.reason, flush=True)
"""


class LockTest(_Base):
    """One writer at a time over the whole step, across processes."""

    def test_two_processes_have_exactly_one_winner_per_grant(self):
        rounds = range(1, 21)
        self.put(*map(issued, rounds))
        with contextlib.ExitStack() as stack:
            both = []
            for _ in range(2):
                both.append(stack.enter_context(subprocess.Popen(
                    [sys.executable, "-c", CHILD, str(self.path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    text=True, cwd=Path(card_grant_store.__file__).parents[1])))
                stack.callback(both[-1].kill)
            self.assertEqual([p.stdout.readline() for p in both], ["ready\n"] * 2)
            for n in rounds:
                for i, p in enumerate(both):
                    p.stdin.write(json.dumps(consumed(n, 200.0 + i)) + "\n")
                    p.stdin.flush()
                with self.subTest(round=n):
                    self.assertEqual(sorted(p.stdout.readline() for p in both), ["True\n", "already_consumed\n"])
        self.assertEqual(self.states(), ["consumed"] * 20)

    @contextlib.contextmanager
    def held(self):
        """The lock in another handle, as another process holds it."""
        fd = os.open(self.lock, os.O_RDWR | os.O_CREAT)
        try:
            card_grant_store._os_lock(fd)
            yield fd
        finally:
            os.close(fd)

    def test_a_lock_that_stays_held_is_a_refusal(self):
        self.put(issued())
        ticks = itertools.count()
        clock = SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda s: None)
        with self.held(), mock.patch.object(card_grant_store, "time", clock):
            self.refuses("locked")
        self.put(consumed())

    def test_a_lock_let_go_in_time_is_taken(self):
        self.put(issued())
        with self.held() as fd:
            clock = SimpleNamespace(monotonic=lambda: 0.0,
                                    sleep=lambda s: card_grant_store._os_lock(fd, unlock=True))
            with mock.patch.object(card_grant_store, "time", clock):
                self.put(consumed())

    def test_no_error_leaves_the_lock_file_open(self):
        self.put(*map(issued, (1, 2)))
        real_open, real_lock, fds = os.open, card_grant_store._os_lock, []

        def spy(*args):
            fds.append(real_open(*args))
            return fds[-1]

        for n, at_unlock, want in ((1, False, Refused("internal_error")), (2, True, True)):
            def broken(fd, unlock=False, at_unlock=at_unlock):
                if unlock is at_unlock:
                    raise MemoryError
                real_lock(fd, unlock)

            with (self.subTest(at_unlock=at_unlock), mock.patch.object(os, "open", side_effect=spy),
                  mock.patch.object(card_grant_store, "_os_lock", side_effect=broken)):
                self.assertEqual(commit(self.path, consumed(n)), want)
                for fd in fds:
                    self.assertRaises(OSError, os.fstat, fd)
        self.assertEqual(self.states(), ["issued", "consumed"])

    def test_the_lock_is_held_from_the_read_to_the_mark(self):
        self.put(issued())
        seen, real = [], card_grant.rebuild

        def probe():
            fd = os.open(self.lock, os.O_RDWR)
            try:
                card_grant_store._os_lock(fd)
                seen.append("free")
            except OSError:
                seen.append("held")
            finally:
                os.close(fd)

        with (mock.patch.object(card_grant, "rebuild", side_effect=lambda r: (probe(), real(r))[1]),
              mock.patch.object(os, "fsync", side_effect=lambda fd: probe())):
            self.put(consumed())
            load(self.path)
        self.assertEqual(seen, ["held"] * 5)
        probe()
        self.assertEqual(seen[-1], "free")

    def test_dangling_link_at_lock_refused(self):
        away = self.root / "away"
        away.mkdir()
        target = away / "made"
        try:
            os.symlink(target, self.lock)
        except OSError:  # no right to make one: a junction whose target is gone
            target.mkdir()
            link_folder(target, self.lock)
            target.rmdir()
        self.refuses("not_plain_file")
        self.assertEqual(os.listdir(away), [])
        self.assertEqual(sorted(os.listdir(self.root)), ["away", "ledger.jsonl.lock"])

    def test_a_lock_file_with_a_second_name_is_never_written(self):
        other = self.root / "other"
        other.write_bytes(b"mine")
        os.link(other, self.lock)
        self.refuses("not_plain_file")
        self.assertEqual(other.read_bytes(), b"mine")


class WriterTest(_Base):
    def test_a_failure_after_the_write_began_is_unknown(self):
        self.put(issued())
        raw, seen = self.path.read_bytes(), os.lstat(self.path)
        other = self.root / "other"
        other.write_bytes(b"")
        for error in (OSError("disk"), FileExistsError("late"), RuntimeError("boom")):
            with self.subTest(error=repr(error)), mock.patch.object(os, "fsync", side_effect=error):
                size = self.path.stat().st_size
                self.assertEqual(card_grant_store._append(self.path, b"x", size, seen), Refused("unknown"))
        self.path.write_bytes(raw)
        with self.lstat_says(os.lstat(other)):  # the name went to another file meanwhile
            self.assertEqual(card_grant_store._append(self.path, b"x", len(raw), seen), Refused("unknown"))

    def test_nothing_is_written_before_the_new_mark_is_known(self):
        self.put(issued())
        real = card_grant_store._mark

        def fake(lines):
            if len(lines) == 2:
                raise MemoryError
            return real(lines)

        with mock.patch.object(card_grant_store, "_mark", side_effect=fake):
            self.assertEqual(commit(self.path, consumed()), Refused("internal_error"))
        self.assertEqual(self.path.read_bytes(), lines(issued()))

    def test_append_refuses_a_file_that_is_not_the_one_read(self):
        self.put(issued())
        raw, seen = self.path.read_bytes(), os.lstat(self.path)
        other = self.root / "other"
        other.write_bytes(raw)
        append = card_grant_store._append
        self.assertEqual(append(self.path, b"x", len(raw) - 1, seen), Refused("file_changed"))
        self.assertEqual(append(self.path, b"x", len(raw), os.lstat(other)), Refused("file_changed"))
        self.assertEqual(self.path.read_bytes(), raw)

    def test_append_refuses_a_file_planted_where_none_was(self):
        self.path.write_bytes(b"")
        self.assertEqual(card_grant_store._append(self.path, b"x", 0, None), Refused("file_changed"))
        self.assertEqual(self.path.read_bytes(), b"")

    def test_load_and_commit_hold_the_lock_over_read_and_write(self):
        held = []

        def spy(real):
            def call(*args):
                held.append((real.__name__, card_grant_store._LOCK.locked()))
                return real(*args)
            return call

        with (mock.patch.object(card_grant_store, "_load", spy(card_grant_store._load)),
              mock.patch.object(card_grant_store, "_append", spy(card_grant_store._append))):
            self.put(issued())
            load(self.path)
        self.assertEqual(held, [("_load", True), ("_append", True), ("_load", True)])
        self.assertFalse(card_grant_store._LOCK.locked())

    def test_four_racing_consumes_have_exactly_one_winner(self):
        self.put(issued())
        gate, results = threading.Barrier(4), []

        def run(at):
            gate.wait(30)
            results.append(commit(self.path, consumed(at=at)))

        threads = [threading.Thread(target=run, args=(200.0 + i,)) for i in range(4)]
        with mock.patch.object(card_grant_store, "_WAIT_S", 100.0):  # a slow disk is not what is tested
            for t in threads:
                t.start()
            for t in threads:
                t.join(120)
        self.assertEqual(sum(r is True for r in results), 1)
        self.assertEqual([r for r in results if r is not True], [Refused("already_consumed")] * 3)
        self.assertEqual(self.states(), ["consumed"])


if __name__ == "__main__":
    unittest.main()
