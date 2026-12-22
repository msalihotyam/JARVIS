"""CARDLEDGER1: the grant ledger on disk. Temp folders, fixed times and a fake spawn only."""

import functools
import inspect
import os
import tempfile
import threading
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


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.path = self.root / "ledger.jsonl"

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
        self.assertEqual(at_sync, [lines(issued())])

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
        with mock.patch.object(os, "lstat", return_value=fake):
            self.assertEqual(load(self.path), Refused("not_plain_file"))

    def test_a_file_swapped_before_the_open_is_refused(self):
        self.put(issued())
        other = self.root / "other"
        other.write_bytes(self.path.read_bytes())
        with mock.patch.object(os, "lstat", return_value=os.lstat(other)):
            self.assertEqual(load(self.path), Refused("not_plain_file"))

    def test_a_file_that_cannot_be_read_is_not_an_empty_one(self):
        self.put(issued())
        for name in ("lstat", "open"):
            with self.subTest(name=name), mock.patch.object(os, name, side_effect=PermissionError("no")):
                self.assertEqual(load(self.path), Refused("unreadable"))
                self.assertEqual(commit(self.path, consumed()), Refused("unreadable"))
        self.assertEqual(load(str(self.path) + "\0"), Refused("unreadable"))


class WriterTest(_Base):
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
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(sum(r is True for r in results), 1)
        self.assertEqual([r for r in results if r is not True], [Refused("already_consumed")] * 3)
        self.assertEqual(self.states(), ["consumed"])


if __name__ == "__main__":
    unittest.main()
