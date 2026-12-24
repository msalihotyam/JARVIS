"""TGMEDIAQ1: the durable queue for inbound phone media. Temp dirs only; no socket, no real talk/ folder."""

import ast
import io
import json
import os
import pathlib
import stat
import tempfile
import threading
import unittest
from unittest import mock

from jarvis import app_home
from jarvis import talk_tg_media_queue as mq
from jarvis import telegram_wire as wire
from tests import adversarial
from tests.test_work_planner import NOT_PLAIN, generated_forms

MODULE = pathlib.Path(mq.__file__)
ROOT = pathlib.Path(__file__).resolve().parents[1]


def voice(n=1):
    return wire.VoiceNote(7, n, 1700000000, "voice-%d" % n, 3, "audio/ogg")


def photo(n=1):
    return wire.Photo(7, n, 1700000000, "photo-%d" % n, 1234, None, "a caption")


def doc(n=1):
    return wire.Document(-100123, n, 1700000000, "doc-%d" % n, None, None, None)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = pathlib.Path(tmp.name) / "talk" / "state"
        self.state.mkdir(parents=True)
        self.path = self.state / mq.QUEUE_NAME
        self.q = self.queue()

    def queue(self, path=None):
        q = mq.MediaQueue(self.path if path is None else path)
        self.addCleanup(q.close)  # runs before tmp.cleanup (LIFO): Windows cannot delete a locked lock file
        return q

    def reopen(self, path=None):
        """K33: one writer per path, so a restart closes the writer first, then opens the next one."""
        self.q.close()
        self.q = self.queue(path)
        return self.q

    def lines(self):
        return self.path.read_bytes().split(b"\n")

    def assertRefused(self, got, reason):
        self.assertEqual(got, mq.Refused(reason))


class PutTest(Base):
    def test_put_appends_one_queued_line_and_restart_reads_it(self):
        got = self.q.put(5, voice())
        self.assertEqual((got.update_id, got.kind, got.state, got.descriptor), (5, "voice", "queued", voice()))
        self.assertEqual(len(self.lines()), 2)  # one line plus the final newline
        again = self.reopen()
        self.assertEqual(again.get(5), got)
        self.assertEqual(again.counts, {"written": 0, "corrupt": 0, "torn": 0, "refused": 0})

    def test_same_update_id_twice_gives_one_entry(self):
        first = self.q.put(5, photo())
        self.assertEqual(self.q.put(5, photo()), first)
        self.assertEqual(self.q.put(5, doc(9)), first)  # the first descriptor stays
        self.assertEqual(len(self.lines()), 2)
        self.assertEqual(self.q.pending(10), [first])
        self.q.move(5, "fetching")
        self.q.move(5, "done", text="x")
        self.assertEqual(self.q.put(5, photo()).state, "done")  # still one entry, no new line
        self.assertEqual(len(self.reopen().pending(10)), 0)

    def test_update_id_non_int_bool_or_negative_is_refused(self):
        bad = (-1, mq.MAX_UID + 1, 1.0, "5", None, True, False) + adversarial.HOSTILE_NUMBERS
        adversarial.each(self, bad, lambda v: self.assertRefused(self.q.put(v, voice()), "update_id"))
        adversarial.each(self, bad, lambda v: self.assertRefused(self.q.move(v, "fetching"), "update_id"))
        self.assertFalse(self.path.exists())

    def test_descriptor_must_be_one_media_record_with_sound_fields(self):
        bad = (None, "x", {"file_id": "a"}, wire.TextMessage(7, 1, 1, "hi"), wire.ButtonCallback(7, 1, 1, "c", "d"),
               wire.VoiceNote(7, 1, 1, "", 3, None), wire.VoiceNote(7, 1, 1, "a", True, None),
               wire.VoiceNote(0, 1, 1, "a", 3, None), wire.Photo(7, 1, 1, "a", None, "image/png", None),
               wire.Document(7, 1, 1, "a\x00b", None, None, None), wire.Document(7, 1, 1, "a", -1, None, None),
               wire.VoiceNote(7, 1, 0, "a", 3, None))  # date 0: the wire parser wants >= 1
        adversarial.each(self, bad, lambda v: self.assertRefused(self.q.put(1, v), "descriptor"))

    def test_hostile_text_in_descriptor_never_raises(self):
        def check(text):
            got = self.q.put(len(text) + ord(text[0]), wire.Document(7, 1, 1, "f", None, None, text))
            self.assertIn(type(got), (mq.Entry, mq.Refused))
        adversarial.each(self, adversarial.HOSTILE_TEXT, check)
        self.assertEqual(self.reopen().counts["corrupt"], 0)  # what was written reads back

    def test_201st_open_put_is_queue_full(self):
        for uid in range(mq.MAX_OPEN):
            self.assertIsInstance(self.q.put(uid, voice(uid)), mq.Entry)
        self.assertRefused(self.q.put(999, voice()), "queue_full")
        self.q.move(0, "failed", reason="too_big")  # a terminal entry frees a slot
        self.assertIsInstance(self.q.put(999, voice()), mq.Entry)
        self.assertRefused(self.reopen().put(1000, voice()), "queue_full")


class MoveTest(Base):
    def test_voice_walks_every_state_and_done_carries_the_item(self):
        self.q.put(42, voice())
        for state in ("fetching", "transcribing"):
            self.assertEqual(self.q.move(42, state).state, state)
        done = self.q.move(42, "done", text="merhaba")
        self.assertEqual(done.item, {"id": "tg.42", "kind": "text", "text": "merhaba"})
        self.assertEqual(len(self.lines()), 5)  # one line per transition
        self.assertEqual(self.reopen().get(42), done)

    def test_failed_carries_its_reason_and_no_item(self):
        self.q.put(3, doc())
        got = self.q.move(3, "failed", reason="too_big")
        self.assertEqual((got.state, got.reason, got.item), ("failed", "too_big", None))
        self.assertEqual(self.reopen().get(3), got)

    def test_backward_repeated_and_terminal_moves_are_refused(self):
        self.q.put(1, doc())
        self.q.move(1, "fetching")
        for state in ("queued", "fetching"):
            self.assertRefused(self.q.move(1, state), "transition")
        self.q.move(1, "done", text="t")
        for state in ("queued", "fetching", "transcribing"):
            self.assertRefused(self.q.move(1, state), "transition")
        self.assertRefused(self.q.move(1, "failed", reason="x"), "transition")
        self.assertEqual(len(self.lines()), 4)

    def test_transcribing_is_voice_only(self):
        self.q.put(1, photo())
        self.q.move(1, "fetching")
        self.assertRefused(self.q.move(1, "transcribing"), "transition")

    def test_voice_is_done_only_after_transcribing_live_and_in_replay(self):
        self.q.put(1, voice())
        self.q.move(1, "fetching")
        self.assertRefused(self.q.move(1, "done", text="x"), "transition")
        with open(self.path, "ab") as f:
            f.write(b'{"u":1,"s":"done","t":"x"}\n')
        again = self.reopen()
        self.assertEqual((again.get(1).state, again.counts["corrupt"]), ("fetching", 1))

    def test_started_entries_are_listed_after_restart_and_resume(self):
        self.q.put(1, photo())
        self.q.put(2, voice(2))
        self.q.put(3, doc(3))
        self.q.move(1, "fetching")
        self.q.move(2, "fetching")
        self.q.move(2, "transcribing")
        again = self.reopen()
        self.assertEqual([(e.update_id, e.state) for e in again.unfinished(10)],
                         [(1, "fetching"), (2, "transcribing")])
        self.assertEqual([e.update_id for e in again.unfinished(1)], [1])
        self.assertEqual([e.update_id for e in again.pending(10)], [3])
        self.assertEqual(again.move(1, "done", text="a").state, "done")
        self.assertEqual(again.move(2, "done", text="b").state, "done")
        self.assertEqual(again.unfinished(10), [])
        for limit in (-1, True, 1.5, None):
            self.assertRefused(again.unfinished(limit), "limit")

    def test_unknown_state_and_unknown_entry_are_refused(self):
        self.q.put(1, voice())
        for state in ("", "Done", "deleted", None, 1, "queued "):
            self.assertRefused(self.q.move(1, state), "state")
        self.assertRefused(self.q.move(2, "fetching"), "unknown")
        self.assertRefused(self.q.get(2), "unknown")

    def test_text_and_reason_only_where_they_belong(self):
        self.q.put(1, doc())
        self.assertRefused(self.q.move(1, "fetching", text="x"), "text")
        self.assertRefused(self.q.move(1, "fetching", reason="x"), "reason")
        self.q.move(1, "fetching")
        for text in (None, 5, "a\x00b", "a\ud800b", "x" * (mq.MAX_TEXT + 1)):
            self.assertRefused(self.q.move(1, "done", text=text), "text")
        for reason in (None, "", "Bad", "has space", "x" * 41, 5):
            self.assertRefused(self.q.move(1, "failed", reason=reason), "reason")
        self.assertEqual(self.q.get(1).state, "fetching")

    def test_pending_lists_queued_oldest_first(self):
        for uid in (30, 10, 20):
            self.q.put(uid, voice(uid))
        self.q.move(10, "fetching")
        self.assertEqual([e.update_id for e in self.q.pending(10)], [30, 20])
        self.assertEqual([e.update_id for e in self.q.pending(1)], [30])
        self.assertEqual([e.update_id for e in self.reopen().pending(10)], [30, 20])
        for limit in (-1, True, 1.5, None):
            self.assertRefused(self.q.pending(limit), "limit")


class CrashTest(Base):
    def test_torn_last_line_is_ignored_reported_and_kept_apart(self):
        self.q.put(1, voice())
        self.q.put(2, voice(2))
        with open(self.path, "ab") as f:
            f.write(b'{"u":3,"s":"que')
        again = self.reopen()
        self.assertEqual(again.counts["torn"], 1)
        self.assertEqual([e.update_id for e in again.pending(10)], [1, 2])
        self.assertIsInstance(again.put(4, voice(4)), mq.Entry)
        third = self.reopen()  # the torn piece was cut off by the next write, not glued to 4
        self.assertEqual([e.update_id for e in third.pending(10)], [1, 2, 4])
        self.assertEqual((third.counts["torn"], third.counts["corrupt"]), (0, 0))

    def test_tail_missing_only_its_newline_is_kept_before_and_after_the_next_append(self):
        self.q.put(1, doc())
        self.q.move(1, "fetching")
        with open(self.path, "ab") as f:
            f.write(b'{"u":1,"s":"done","t":"x"}')
        again = self.reopen()
        self.assertEqual((again.get(1).state, again.counts["torn"]), ("done", 0))
        self.assertRefused(again.move(1, "failed", reason="late"), "transition")
        self.assertIsInstance(again.put(2, voice(2)), mq.Entry)
        third = self.reopen()
        self.assertEqual((third.get(1).state, third.get(2).state), ("done", "queued"))
        self.assertEqual((third.counts["torn"], third.counts["corrupt"]), (0, 0))

    def test_largest_valid_lines_read_back_and_longer_ones_are_refused(self):
        big = "\U0001F600" * mq.MAX_TEXT  # 12 escaped bytes a char
        self.q.put(1, doc())
        self.q.move(1, "fetching")
        self.assertEqual(self.q.move(1, "done", text=big).text, big)
        wide = "\U0001F600" * mq.MAX_STR
        self.assertIsInstance(self.q.put(2, wire.Document(7, 2, 1700000000, wide, None, wide, wide)), mq.Entry)
        again = self.reopen()
        self.assertEqual((again.get(1).item["text"], again.get(2).descriptor.caption), (big, wide))
        self.assertEqual(again.counts["corrupt"], 0)
        self.addCleanup(setattr, mq, "MAX_LINE", mq.MAX_LINE)
        mq.MAX_LINE = 100
        self.assertRefused(self.q.put(3, wire.Document(7, 3, 1700000000, "f", None, None, "c" * 200)), "too_long")
        self.assertRefused(self.q.get(3), "unknown")

    def test_corrupt_middle_lines_are_skipped_and_counted(self):
        self.q.put(1, voice())
        good = self.path.read_bytes()
        bad = [b"not json", b"[1]", b'{"u":2,"s":"queued"}', b'{"u":1,"s":"queued","k":"voice","d":{}}',
               b'{"u":5,"s":"queued","k":[],"d":{}}', b'{"u":5,"s":"queued","k":{},"d":{}}',
               b'{"u":9,"s":"fetching"}', b'{"u":1,"s":"done","t":"x"}', b'{"u":1,"s":"fetching","x":1}',
               b'{"u":1,"u":1,"s":"fetching"}', b'{"u":true,"s":"fetching"}', b'{"u":1,"s":"failed","r":"A B"}',
               b"\xff\xfe", adversarial.deep_json().encode(), b"NaN", b"x" * (mq.MAX_LINE + 1),
               b'{"u":6,"s":"queued","k":"document","d":{"chat_id":7,"message_id":1,"date":0,"file_id":"f",'
               b'"file_size":null,"mime_type":null,"caption":null}}']
        self.path.write_bytes(good + b"\n" + b"\n".join(bad) + b"\n")  # a blank line is corrupt too
        q = self.reopen()
        self.assertEqual(q.counts["corrupt"], len(bad) + 1)
        self.assertIsInstance(q.put(2, voice(2)), mq.Entry)
        self.assertEqual(q.move(1, "fetching").state, "fetching")
        again = self.reopen()
        self.assertEqual([(e.update_id, e.state) for e in (again.get(1), again.get(2))],
                         [(1, "fetching"), (2, "queued")])

    def test_hostile_json_lines_never_raise(self):
        def check(text):
            self.path.write_text(text + "\n", encoding="utf-8")
            self.assertEqual(self.reopen().counts["corrupt"], 1)
        adversarial.each(self, adversarial.HOSTILE_JSON, check)

    def test_unreadable_file_refuses_every_call(self):
        self.path.mkdir()  # a directory where the file should be
        q = self.reopen()
        self.assertRefused(q.put(1, voice()), "unreadable")
        self.assertRefused(q.move(1, "fetching"), "unreadable")
        self.assertRefused(q.pending(5), "unreadable")
        self.assertRefused(q.get(1), "unreadable")

    def test_write_failure_is_refused_and_memory_unchanged(self):
        with mock.patch.object(mq.os, "open", side_effect=OSError("disk")):  # the queue file will not open
            self.assertRefused(self.q.put(1, voice()), "write_failed")
        self.assertRefused(self.q.get(1), "unknown")
        self.assertIsInstance(self.q.put(1, voice()), mq.Entry)
        self.assertEqual(self.reopen().counts["corrupt"], 0)

    def test_appends_stop_at_max_file_and_the_file_still_loads(self):
        self.q.put(1, doc())
        size, step = self.path.stat().st_size, len(b'{"u":1,"s":"fetching"}\n')
        self.addCleanup(setattr, mq, "MAX_FILE", mq.MAX_FILE)
        mq.MAX_FILE = size + step - 1
        self.assertRefused(self.q.move(1, "fetching"), "file_full")  # one byte over
        mq.MAX_FILE = size + step
        self.assertEqual(self.q.move(1, "fetching").state, "fetching")  # exactly MAX_FILE
        self.assertRefused(self.q.put(2, doc(2)), "file_full")
        self.assertEqual(self.path.stat().st_size, mq.MAX_FILE)
        again = self.reopen()
        self.assertEqual((again.get(1).state, again.counts),
                         ("fetching", {"written": 0, "corrupt": 0, "torn": 0, "refused": 0}))
        with open(self.path, "ab") as f:  # grown by someone else after the load
            f.write(b"\n")
        self.assertRefused(again.move(1, "failed", reason="x"), "file_changed")  # the size is checked at write time
        self.assertRefused(self.reopen().get(1), "unreadable")

    def test_fresh_line_prefix_counts_toward_max_file(self):
        self.q.put(1, doc())
        self.q.put(2, doc(2))
        with open(self.path, "ab") as f:  # a usable tail: kept, never cut, so the next line needs a newline first
            f.write(b'{"u":2,"s":"fetching"}')
        size, step = self.path.stat().st_size, len(b'{"u":1,"s":"fetching"}\n')
        again = self.reopen()
        self.addCleanup(setattr, mq, "MAX_FILE", mq.MAX_FILE)
        mq.MAX_FILE = size + step
        self.assertRefused(again.move(1, "fetching"), "file_full")
        mq.MAX_FILE = size + step + 1
        self.assertEqual(again.move(1, "fetching").state, "fetching")
        third = self.reopen()
        self.assertEqual((third.get(1).state, third.get(2).state, third.counts["corrupt"]), ("fetching", "fetching", 0))

    def test_unusable_torn_tail_is_cut_so_the_room_kept_for_retries_holds(self):
        self.addCleanup(setattr, mq, "MAX_LINE", mq.MAX_LINE)
        self.addCleanup(setattr, mq, "MAX_FILE", mq.MAX_FILE)
        full, line = mq.MAX_FILE, b'{"u":1,"s":"fetching"}\n'
        mq.MAX_LINE = 200
        for tail in (b'{"u":1,"s":"fetc', b"y" * 450):  # bad JSON; an overlong tail read in pieces
            with self.subTest(size=len(tail)):
                mq.MAX_FILE = full
                self.path.unlink(missing_ok=True)
                self.reopen().put(1, doc())
                good = self.path.read_bytes()
                with open(self.path, "ab") as f:  # a crash tore the next write
                    f.write(tail)
                again = self.reopen()
                mq.MAX_FILE = len(good) + len(line)  # exactly the room the put kept for this line
                self.assertEqual(again.move(1, "fetching").state, "fetching")
                self.assertEqual(self.path.read_bytes(), good + line)
                third = self.reopen()
                self.assertEqual((third.get(1).state, third.counts["corrupt"], third.counts["torn"]), ("fetching", 0, 0))

    def test_failed_write_after_a_cut_rolls_back_to_the_cut_and_a_failed_cut_refuses(self):
        self.q.put(1, doc())
        good = self.path.read_bytes()
        with open(self.path, "ab") as f:
            f.write(b'{"u":1,"s":"fetc')
        torn = self.path.read_bytes()
        cutless = self.reopen()
        with mock.patch.object(mq.os, "ftruncate", side_effect=OSError()):
            self.assertRefused(cutless.move(1, "fetching"), "write_failed")
        self.assertRefused(cutless.get(1), "write_failed")  # cut or not is unknown: refuse until reload
        self.assertEqual(self.path.read_bytes(), torn)
        again = self.reopen()
        with mock.patch.object(mq.os, "fsync", side_effect=[None, OSError(), None]):  # cut, write, rollback
            self.assertRefused(again.move(1, "fetching"), "write_failed")
        self.assertEqual((self.path.read_bytes(), again.get(1).state), (good, "queued"))
        self.assertEqual(again.move(1, "fetching").state, "fetching")
        self.assertEqual(self.reopen().counts, {"written": 0, "corrupt": 0, "torn": 0, "refused": 0})

    def test_fsync_failure_after_the_write_rolls_the_line_back(self):
        self.q.put(1, doc())
        before = self.path.read_bytes()
        with mock.patch.object(mq.os, "fsync", side_effect=[OSError(), None]) as fsync:
            self.assertRefused(self.q.move(1, "fetching"), "write_failed")
        self.assertEqual(fsync.call_count, 2)  # the truncate is made durable too
        self.assertEqual((self.path.read_bytes(), self.q.get(1).state), (before, "queued"))
        self.assertEqual(self.reopen().get(1).state, "queued")
        self.assertEqual(self.q.move(1, "fetching").state, "fetching")  # the reopened writer goes on

    def test_short_write_rolls_the_part_back(self):
        class Short(io.FileIO):
            def write(self, b):
                return super().write(bytes(b)[:5])
        self.q.put(1, doc())
        before = self.path.read_bytes()
        with mock.patch.object(mq, "open", create=True, new=lambda p, m, buffering: Short(p, m.replace("b", ""))):
            self.assertRefused(self.q.move(1, "fetching"), "write_failed")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.q.move(1, "fetching").state, "fetching")
        self.assertEqual(self.reopen().counts["corrupt"], 0)

    def test_failed_rollback_refuses_until_reload(self):
        self.q.put(1, doc())
        with mock.patch.object(mq.os, "fsync", side_effect=OSError()), \
                mock.patch.object(mq.os, "ftruncate", side_effect=OSError()):
            self.assertRefused(self.q.move(1, "fetching"), "write_failed")
        self.assertRefused(self.q.get(1), "write_failed")
        self.assertRefused(self.q.put(2, doc(2)), "write_failed")
        self.assertEqual(self.reopen().get(1).state, "fetching")  # what landed is what reloads

    def test_replay_keeps_the_open_cap(self):
        for uid in range(mq.MAX_OPEN):
            self.q.put(uid, doc(uid))
        with open(self.path, "ab") as f:
            f.write(self.lines()[0].replace(b'{"u":0,', b'{"u":999,', 1) + b"\n")
        again = self.reopen()
        self.assertEqual((len(again.pending(300)), again.counts["corrupt"]), (mq.MAX_OPEN, 1))
        self.assertRefused(again.get(999), "unknown")

    def test_overlong_lines_are_read_in_bounded_pieces(self):
        self.q.put(1, doc())
        self.addCleanup(setattr, mq, "MAX_LINE", mq.MAX_LINE)
        mq.MAX_LINE = 200
        with open(self.path, "ab") as f:  # an overlong middle line over three pieces, blank lines, an overlong tail
            f.write(b"x" * 450 + b"\n" + b'{"u":1,"s":"fetching"}\n' + b"\n" * 5 + b"y" * 450)
        again = self.reopen()
        self.assertEqual((again.get(1).state, again.counts["corrupt"], again.counts["torn"]), ("fetching", 6, 1))
        self.assertEqual(again.move(1, "done", text="x").state, "done")  # kept apart from the torn tail
        third = self.reopen()
        self.assertEqual((third.get(1).state, third.counts["corrupt"], third.counts["torn"]), ("done", 6, 0))

    def test_overlong_tail_on_a_piece_boundary_is_torn_and_never_applied(self):
        self.addCleanup(setattr, mq, "MAX_LINE", mq.MAX_LINE)
        mq.MAX_LINE = 200
        for tail in (b"z" * 201, b"x" * 201 + b'{"u":1,"s":"fetching"}'):
            with self.subTest(size=len(tail)):
                self.path.unlink(missing_ok=True)
                self.reopen().put(1, doc())
                with open(self.path, "ab") as f:
                    f.write(tail)
                again = self.reopen()
                self.assertEqual((again.get(1).state, again.counts["torn"]), ("queued", 1))
                self.assertEqual(again.move(1, "fetching").state, "fetching")  # starts a fresh line
                third = self.reopen()
                self.assertEqual((third.get(1).state, third.counts["corrupt"], third.counts["torn"]), ("fetching", 0, 0))

    def test_file_grown_past_max_file_while_read_is_unreadable(self):
        self.q.put(1, doc())
        self.addCleanup(setattr, mq, "MAX_FILE", mq.MAX_FILE)
        mq.MAX_FILE = self.path.stat().st_size - 1
        real = os.fstat
        def stale(fd):  # the size seen before the file grew: only the bytes read catch it
            s = real(fd)
            return os.stat_result((*s[:6], 0, *s[7:10]))
        with mock.patch.object(mq.os, "fstat", new=stale):
            self.assertRefused(self.reopen().get(1), "unreadable")

    def test_file_swapped_under_its_path_is_refused(self):
        self.q.put(1, doc())
        before = self.path.read_bytes()
        with mock.patch.object(mq.os.path, "samestat", return_value=False):
            self.assertRefused(self.q.move(1, "fetching"), "write_failed")
            self.assertRefused(self.reopen().get(1), "unreadable")
        self.assertEqual(self.path.read_bytes(), before)

    def test_finished_pages_terminal_entries_by_cursor_after_reload(self):
        for uid in (9, 3, 7, 5, 1):
            self.q.put(uid, doc(uid))
        for uid in (9, 3, 7, 1):
            self.q.move(uid, "fetching")
        self.q.move(7, "failed", reason="x")
        for uid in (9, 3, 1):
            self.q.move(uid, "done", text="t")
        again = self.reopen()
        pages, after = [], -1
        while page := again.finished(after, 2):
            pages.append([(e.update_id, e.state) for e in page])
            after = page[-1].update_id
        self.assertEqual(pages, [[(1, "done"), (3, "done")], [(7, "failed"), (9, "done")]])  # 5 is still open
        self.assertEqual(again.finished(-1, 0), [])
        for bad in (-2, True, 1.0, "x", None, 2**63):
            self.assertRefused(again.finished(bad, 1), "after")
        for bad in (-1, True, 1.5, None, mq.MAX_OPEN + 1):
            self.assertRefused(again.finished(-1, bad), "limit")

    def test_second_writer_on_one_path_is_refused_queue_busy_and_the_first_goes_on(self):
        self.q.put(1, doc())
        before = self.path.read_bytes()
        other = self.queue()
        for got in (other.put(2, doc(2)), other.move(1, "fetching"), other.get(1), other.pending(5),
                    other.unfinished(5), other.finished(-1, 5)):
            self.assertRefused(got, "queue_busy")
        self.assertEqual(self.path.read_bytes(), before)  # the refused one wrote nothing
        self.assertEqual(self.q.move(1, "fetching").state, "fetching")
        self.assertIsInstance(self.q.put(2, doc(2)), mq.Entry)
        again = self.reopen()
        self.assertEqual([(e.update_id, e.state) for e in (again.get(1), again.get(2))],
                         [(1, "fetching"), (2, "queued")])

    def test_race_of_two_writers_on_one_path_gives_one_writer_and_one_queue_busy(self):
        self.q.close()
        barrier, got = threading.Barrier(2), []

        def open_and_put():
            barrier.wait()
            q = self.queue()
            got.append((q, q.put(1, doc())))
        threads = [threading.Thread(target=open_and_put) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(got), 2)
        busy = [q for q, r in got if r == mq.Refused("queue_busy")]
        live = [q for q, r in got if isinstance(r, mq.Entry)]
        self.assertEqual((len(busy), len(live)), (1, 1))
        self.assertEqual(live[0].move(1, "fetching").state, "fetching")  # the winner puts and moves on
        self.assertIsInstance(live[0].put(2, doc(2)), mq.Entry)
        self.assertRefused(busy[0].move(1, "fetching"), "queue_busy")
        self.assertEqual(len(self.lines()), 4)  # three records plus the final newline

    def test_close_then_reopen_succeeds_and_close_is_idempotent(self):
        self.q.put(1, doc())
        self.q.close()
        self.q.close()
        self.assertRefused(self.q.put(2, doc(2)), "closed")
        self.assertRefused(self.q.get(1), "closed")
        with mq.MediaQueue(self.path) as q:
            self.assertEqual(q.move(1, "fetching").state, "fetching")
            self.assertRefused(self.queue().get(1), "queue_busy")
        self.assertRefused(q.get(1), "closed")
        self.assertEqual(self.reopen().get(1).state, "fetching")

    def test_stale_unlocked_lock_file_does_not_block(self):
        self.q.put(1, doc())
        self.q.close()
        lock = pathlib.Path(os.path.abspath(self.path) + ".lock")
        self.assertTrue(lock.exists())  # close never deletes it
        lock.write_bytes(b"left by a writer that died\n")
        q = self.reopen()
        self.assertEqual(q.move(1, "fetching").state, "fetching")
        self.assertTrue(lock.exists())

    def test_lock_held_through_a_second_os_handle_is_queue_busy_until_released(self):
        self.q.close()
        held = mq._lock_writer(self.path)  # another process's handle: the OS lock, not this module's objects
        self.assertIsNotNone(held)
        try:
            self.assertRefused(self.queue().put(1, doc()), "queue_busy")
            self.assertFalse(self.path.exists())
        finally:
            mq._unlock_writer(held)  # what the OS does when that process exits or crashes
        self.assertIsInstance(self.reopen().put(1, doc()), mq.Entry)

    def assertNoUnlockedObject(self, path):
        for q in (self.queue(path), self.queue(path)):  # two objects: neither works unlocked
            self.assertRefused(q.put(1, voice()), "unreadable")
            self.assertRefused(q.get(1), "unreadable")
            self.assertRefused(q.pending(5), "unreadable")

    def test_missing_queue_folder_is_refused_at_open(self):  # F1 A1: no lazy lock
        path = self.state / "missing" / mq.QUEUE_NAME
        self.assertNoUnlockedObject(path)
        self.assertFalse(path.parent.exists())
        path.parent.mkdir()
        self.assertIsInstance(self.queue(path).put(1, voice()), mq.Entry)

    def test_lock_file_that_cannot_be_opened_refuses_the_open(self):  # F1 A2 directory, A3 read-only
        for name, spoil in (("dir", pathlib.Path.mkdir), ("readonly", lambda p: (p.write_bytes(b""),
                                                                                  os.chmod(p, stat.S_IREAD)))):
            with self.subTest(name):
                path = self.state / name / mq.QUEUE_NAME
                path.parent.mkdir()
                lock = pathlib.Path(str(path) + ".lock")
                spoil(lock)
                self.addCleanup(os.chmod, lock, stat.S_IREAD | stat.S_IWRITE)
                self.assertNoUnlockedObject(path)
                self.assertFalse(path.exists())

    def test_relative_path_is_bound_once_at_open(self):  # F2: a later cwd change moves neither lock nor file
        self.q.close()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.state)
        q = self.queue(mq.QUEUE_NAME)
        os.chdir(self.state.parent)
        self.assertIsInstance(q.put(1, doc()), mq.Entry)
        self.assertTrue(self.path.exists())
        self.assertFalse((self.state.parent / mq.QUEUE_NAME).exists())
        self.assertRefused(self.queue().get(1), "queue_busy")  # the original path is still the locked one

    def test_refused_path_leaves_no_lock_file(self):  # F3 C1 link parent, C2 queue path is a directory
        target, via = self.state.parent / "target", self.state.parent / "via"
        target.mkdir()
        if os.name == "nt":  # a junction needs no admin right, a symlink does
            import _winapi
            _winapi.CreateJunction(str(target), str(via))
            self.addCleanup(os.rmdir, via)  # removes the junction only
        else:
            os.symlink(target, via)
            self.addCleanup(os.unlink, via)
        self.assertRefused(self.queue(via / mq.QUEUE_NAME).get(1), "unreadable")
        self.assertEqual(list(target.iterdir()), [])
        folder = self.state.parent / "dirq"
        (folder / mq.QUEUE_NAME).mkdir(parents=True)
        self.assertRefused(self.queue(folder / mq.QUEUE_NAME).get(1), "unreadable")
        self.assertEqual(os.listdir(folder), [mq.QUEUE_NAME])

    def test_short_name_alias_shares_the_lock(self):  # F4 D1: 8.3 name of the queue file
        self.q.put(1, doc())
        alias = str(self.path)
        if os.name == "nt":
            import ctypes
            buf = ctypes.create_unicode_buffer(1024)
            if ctypes.windll.kernel32.GetShortPathNameW(alias, buf, 1024):
                alias = buf.value  # the same name where the volume keeps no 8.3 names
        before = self.path.read_bytes()
        self.assertRefused(self.queue(alias).put(2, doc(2)), "queue_busy")
        self.assertIsNone(mq._lock_writer(alias))
        self.assertEqual(self.path.read_bytes(), before)

    def test_second_process_during_a_failing_write_is_refused_at_once_and_loses_nothing(self):
        self.q.put(1, doc())
        path, got = self.path, []

        class Failing(io.FileIO):
            def write(self, data):
                if not got:
                    got.append(mq._lock_writer(path))  # B tries between A's size check and A's write
                    raise OSError("disk")
                return super().write(data)
        with mock.patch.object(mq, "open", create=True, new=lambda p, m, buffering: Failing(p, m.replace("b", ""))):
            self.assertRefused(self.q.move(1, "fetching"), "write_failed")
        self.assertIsNone(got[0])  # refused at once while A holds the lock, never a wait, so B wrote nothing
        self.assertEqual(self.q.get(1).state, "queued")
        self.assertIsInstance(self.reopen().put(2, doc(2)), mq.Entry)  # B writes once A is gone
        again = self.reopen()
        self.assertEqual([(e.update_id, e.state) for e in again.pending(10)], [(1, "queued"), (2, "queued")])

    def test_writer_lock_is_held_from_open_through_every_outcome_until_close(self):
        def busy():
            self.assertIsNone(mq._lock_writer(self.path))  # a second OS handle cannot take it
        busy()  # held from open, before any write
        self.q.put(1, doc())
        busy()
        self.addCleanup(setattr, mq, "MAX_FILE", mq.MAX_FILE)
        mq.MAX_FILE = self.path.stat().st_size
        self.assertRefused(self.q.move(1, "fetching"), "file_full")
        busy()
        mq.MAX_FILE = mq.MAX_FILE * 2
        with mock.patch.object(mq.os, "fsync", side_effect=[OSError(), None]):
            self.assertRefused(self.q.move(1, "fetching"), "write_failed")
        busy()
        self.assertEqual(self.q.move(1, "fetching").state, "fetching")
        busy()
        with open(self.path, "ab") as f:  # a foreign raw append
            f.write(b"\n")
        self.assertRefused(self.q.move(1, "done", text="x"), "file_changed")
        busy()  # a broken holder keeps the lock until close
        self.q.close()
        mq._unlock_writer(mq._lock_writer(self.path))  # free after close; raises if not

    def test_hard_link_and_link_parent_are_refused(self):
        self.q.put(1, doc())
        before, alias = self.path.read_bytes(), self.path.parent / "alias.jsonl"
        os.link(self.path, alias)
        self.assertRefused(self.q.move(1, "fetching"), "write_failed")
        self.assertRefused(self.reopen().get(1), "unreadable")
        os.unlink(alias)
        self.assertEqual(self.path.read_bytes(), before)
        via = self.path.parent / "via"
        if os.name == "nt":  # a junction needs no admin right, a symlink does
            import _winapi
            _winapi.CreateJunction(str(self.path.parent), str(via))
            self.addCleanup(os.rmdir, via)  # removes the junction only
        else:
            os.symlink(self.path.parent, via)
            self.addCleanup(os.unlink, via)
        self.assertRefused(self.reopen(via / mq.QUEUE_NAME).get(1), "unreadable")  # via/ reaches the same lock file
        self.assertEqual(self.path.read_bytes(), before)

    def test_unc_path_is_refused_without_touching_it(self):
        with mock.patch.object(mq.os, "lstat", side_effect=AssertionError("touched")):
            q = mq.MediaQueue("\\\\server\\share\\" + mq.QUEUE_NAME)
        self.assertRefused(q.put(1, doc()), "path")

    @unittest.skipUnless(os.name == "nt", "Windows path rules")
    def test_no_path_but_a_plain_local_one_reaches_a_file_call(self):  # PK3INTAKE1FIX F1
        touched = AssertionError("touched")

        def refused(paths, kind):
            with mock.patch.object(app_home, "_drive_type", return_value=kind), \
                    mock.patch.object(mq.os, "stat", side_effect=touched), \
                    mock.patch.object(mq.os, "lstat", side_effect=touched), \
                    mock.patch.object(mq.os.path, "realpath", side_effect=touched), \
                    mock.patch.object(mq.os, "open", side_effect=touched), \
                    mock.patch.object(mq, "_lock_writer", side_effect=touched) as lock:
                for path in paths:
                    with self.subTest(path=path, kind=kind):
                        self.assertRefused(mq.MediaQueue(path).put(1, doc()), "path")
                lock.assert_not_called()

        refused((*NOT_PLAIN, *generated_forms(), "..\\" + mq.QUEUE_NAME), 3)
        for kind in (4, 0, 1, 5, 6):
            refused(("Z:\\" + mq.QUEUE_NAME, pathlib.Path("Z:/talk") / mq.QUEUE_NAME), kind)
        self.q.close()
        for kind in (2, 3):
            with mock.patch.object(app_home, "_drive_type", return_value=kind), mq.MediaQueue(self.path) as q:
                self.assertRefused(q.get(1), "unknown")  # open and read, with nothing in it

    def test_close_error_after_a_durable_write_keeps_the_line_and_refuses(self):
        class Bad(io.FileIO):
            def close(self):
                if not self.closed:
                    super().close()
                    raise OSError("close")
        self.q.put(1, doc())
        with mock.patch.object(mq, "open", create=True, new=lambda fd, m, buffering: Bad(fd, "a")):
            self.assertEqual(self.q.move(1, "fetching").state, "fetching")
        self.assertRefused(self.q.get(1), "write_failed")
        self.assertEqual(self.reopen().get(1).state, "fetching")

    def test_put_keeps_room_for_open_entries_to_finish(self):
        self.q.put(1, doc())
        self.addCleanup(setattr, mq, "MAX_FILE", mq.MAX_FILE)
        mq.MAX_FILE = self.path.stat().st_size + 2 * mq._RESERVE  # entry 1's room, not a second entry's too
        self.assertRefused(self.q.put(2, doc(2)), "file_full")
        self.assertEqual(self.q.move(1, "fetching").state, "fetching")
        self.assertEqual(self.q.move(1, "done", text="é" * mq.MAX_TEXT).state, "done")
        self.assertEqual(self.reopen().get(1).state, "done")

    TURKISH = "Yarın akşam yediye doğru çarşıdan süt, ekmek ve şeker almayı unutma lütfen; ağabeyim de gelecek. "

    def grown(self, extra=b"", tail=b""):
        """A finished voice entry, a started one and a queued one, all Turkish; extra raw bytes; MAX_FILE full."""
        self.q.put(1, voice())
        for state in ("fetching", "transcribing"):
            self.q.move(1, state)
        self.q.move(1, "done", text=(self.TURKISH * 30)[:mq.MAX_TEXT])
        self.q.put(2, wire.Document(-100123, 2, 1700000000, "doc-2", None, None, self.TURKISH))
        self.q.move(2, "fetching")
        self.q.put(3, wire.Photo(7, 3, 1700000000, "photo-3", 1234, None, self.TURKISH))
        with open(self.path, "ab") as f:
            f.write(extra + tail)
        self.reopen()
        self.addCleanup(setattr, mq, "MAX_FILE", mq.MAX_FILE)
        mq.MAX_FILE = self.path.stat().st_size
        return self.path.read_bytes()

    def entries(self):
        return [self.q.get(n) for n in (1, 2, 3)]

    def assertOldFile(self, before):
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), [mq.QUEUE_NAME, mq.QUEUE_NAME + ".lock"])

    def test_crash_during_compaction_keeps_old_file(self):
        class Crash(BaseException):
            pass
        before = self.grown()
        held, tmp = self.entries(), pathlib.Path(str(self.path) + ".compact")
        real = os.unlink

        def dead(path, *a, **k):  # a killed process cleans nothing up
            if os.path.exists(path):
                raise PermissionError("dead")
            return real(path, *a, **k)
        for step in ("fsync", "replace"):
            with self.subTest(step), mock.patch.object(mq.os, step, side_effect=Crash()), \
                    mock.patch.object(mq.os, "unlink", dead):
                with self.assertRaises(Crash):
                    self.q.move(3, "fetching")
            self.assertTrue(tmp.exists())  # the half-made copy is there, the queue file is whole
            self.assertEqual(self.path.read_bytes(), before)
            self.reopen()
            self.assertEqual((self.entries(), self.q.counts["corrupt"]), (held, 0))
            if step == "fsync":
                tmp.unlink()
        self.assertEqual(self.q.move(3, "fetching").state, "fetching")  # the leftover does not block the next one
        self.assertFalse(tmp.exists())
        self.assertLess(self.path.stat().st_size, len(before))

    def test_pending_rows_survive_compaction(self):
        before = self.grown()
        held = self.entries()
        self.assertEqual(self.q.move(3, "failed", reason="x").state, "failed")
        after = self.path.read_bytes()
        self.assertLess(len(after), len(before))
        old, new = ([json.loads(x) for x in b.splitlines()] for b in (before, after))
        self.assertEqual(new, old + [{"u": 3, "s": "failed", "r": "x"}])  # every line, in order
        self.reopen()
        self.assertEqual((self.q.get(1), self.q.get(2)), tuple(held[:2]))
        self.assertEqual((self.q.get(3).state, self.q.get(3).descriptor), ("failed", held[2].descriptor))
        self.assertEqual(self.q.counts, {"written": 0, "corrupt": 0, "torn": 0, "refused": 0})

    def test_append_works_after_compaction(self):
        before = self.grown(tail=b'{"u":3,"s":"fetching"}')  # a usable tail without its newline stays one line
        self.assertEqual(self.q.move(3, "done", text="tamam").state, "done")
        self.assertLess(self.path.stat().st_size, len(before))
        self.assertEqual(self.q.move(2, "failed", reason="y").state, "failed")  # the next one, on the new file
        self.assertRefused(self.queue().get(1), "queue_busy")  # the writer lock outlives the replace
        held = self.entries()
        self.reopen()
        self.assertEqual((self.entries(), self.q.counts["corrupt"]), (held, 0))

    def test_compaction_error_is_write_failed_and_leaves_no_copy(self):
        before = self.grown()
        for step in ("fsync", "replace"):
            with self.subTest(step), mock.patch.object(mq.os, step, side_effect=OSError("disk")):
                self.assertRefused(self.q.move(3, "fetching"), "write_failed")
            self.assertOldFile(before)
        self.assertEqual(self.q.move(3, "fetching").state, "fetching")  # tried again, not given up

    def test_failed_wrap_closes_file(self):
        before, seen = self.grown(), []

        def no_wrap(file, mode="r", *a, **k):
            if mode == "wb":
                seen.append(file)
                raise OSError("wrap")
            return open(file, mode, *a, **k)
        with mock.patch.object(mq, "open", no_wrap, create=True):
            self.assertRefused(self.q.move(3, "fetching"), "write_failed")
        self.assertEqual([type(fd) for fd in seen], [int])
        with self.assertRaises(OSError):
            os.fstat(seen[0])  # closed: Windows could not remove the copy otherwise
        self.assertOldFile(before)
        self.assertEqual(self.q.move(3, "fetching").state, "fetching")

    def test_small_gain_leaves_the_file_and_is_not_tried_again_until_it_grew(self):
        self.q.put(1, doc())
        self.q.put(2, wire.Document(7, 2, 1700000000, "f", None, None, "ş"))  # 4 bytes to gain
        before = self.path.read_bytes()
        # least = 5, one more than there is
        with mock.patch.object(mq, "MAX_FILE", 64 * 5), mock.patch.object(mq.os, "replace") as swap:
            self.assertRefused(self.q.move(1, "fetching"), "file_full")
            swap.assert_not_called()
            self.assertOldFile(before)
            with mock.patch.object(self.q, "_dense", side_effect=AssertionError("read again")):
                self.assertRefused(self.q.move(1, "fetching"), "file_full")
            self.assertEqual(self.q._packed, len(before) - 4)

    def test_gain_that_just_fits_the_pending_line_is_used(self):
        self.q.put(10, wire.Document(7, 10, 1700000000, "f", None, None, "ş" * 6))  # 24 bytes to gain
        for uid in range(11, 30):
            self.q.put(uid, doc())
        before, line = self.path.read_bytes(), b'{"u":10,"s":"fetching"}\n'
        self.assertEqual(len(line), 24)
        with mock.patch.object(mq, "MAX_FILE", len(before) - 1):  # one byte more than there is to gain
            self.assertGreater(mq.MAX_FILE // 64, 24)
            self.assertRefused(self.q.move(10, "fetching"), "file_full")
            self.assertOldFile(before)
        self.reopen()  # forgets that pass: only the rewrite can tell the queue is packed
        with mock.patch.object(mq, "MAX_FILE", len(before)):
            self.assertEqual(self.q.move(10, "fetching").state, "fetching")
            self.assertEqual(self.path.read_bytes(), before.replace(b"\\u015f", "ş".encode()) + line)
            with mock.patch.object(self.q, "_opened", side_effect=[self.q._opened(True)]):  # packed: not read again
                self.assertRefused(self.q.move(10, "failed", reason="gone"), "file_full")

    def test_needed_gain_counts_the_new_line_start_and_the_reserve(self):
        self.q.put(10, wire.Document(7, 10, 1700000000, "f", None, None, "ş" * 6))  # 24 bytes to gain
        for uid in range(11, 30):
            self.q.put(uid, doc())
        whole = self.path.read_bytes()
        put = len(whole.splitlines(True)[-1]) + 21 * mq._RESERVE  # entry 30's line, room for all 21 to finish
        for before, need, act in ((whole[:-1], 25, lambda: self.q.move(10, "fetching")),  # its 24 and a newline first
                                  (whole, put, lambda: self.q.put(30, doc()))):
            self.path.write_bytes(before)
            self.reopen()
            with self.subTest(need), mock.patch.object(mq, "MAX_FILE", len(before) + need - 25):  # one byte short
                self.assertRefused(act(), "file_full")
                self.assertOldFile(before)
                mq.MAX_FILE += 1
                self.assertIsInstance(act(), mq.Entry)

    def test_nothing_is_rewritten_after_a_close_error(self):
        before, opened = self.grown(), self.q._opened

        def opened_bad(write):
            f, st = opened(write)
            real = f.close

            def close():
                real()
                raise OSError("close")
            f.close = close
            return f, st
        with mock.patch.object(self.q, "_opened", opened_bad):
            self.assertRefused(self.q.move(3, "fetching"), "file_full")
        self.assertOldFile(before)
        self.assertRefused(self.q.move(3, "fetching"), "write_failed")  # until a reload

    def test_compaction_copies_what_it_cannot_read_byte_for_byte(self):
        esc = b"\\u015f"
        odd = (b"", b"{not json " + esc, b'{"u":9,"s":"done","t":"' + esc + b'","x":1}',
               b'{"u":9,"s":"queued","k":"document","d":{"chat_id":7,"message_id":1e400,"date":1,"file_id":"' + esc
               + b'","file_size":null,"mime_type":null,"caption":null}}',  # reads as infinity: no JSON form
               b'{"u":9,"s":"queued","k":"document","d":{"chat_id":7,"message_id":1,"date":1,"file_id":"\\ud800'
               + b'","file_size":null,"mime_type":null,"caption":null}}',  # a lone surrogate: no UTF-8 form
               b" " * (mq.MAX_LINE + 1) + b'{"u":3,"s":"done","t":"' + esc + b'"}')  # its last piece looks like a line
        for n in range(10, 14):  # enough to gain beside the long line
            self.q.put(n, voice(n))
            for state in ("fetching", "transcribing"):
                self.q.move(n, state)
            self.q.move(n, "done", text=(self.TURKISH * 30)[:mq.MAX_TEXT])
        self.grown(extra=b"".join(x + b"\n" for x in odd))
        held, corrupt = self.entries(), self.q.counts["corrupt"]
        self.assertEqual(corrupt, len(odd))
        self.assertEqual(self.q.move(3, "fetching").state, "fetching")
        self.assertEqual(tuple(self.lines()[-len(odd) - 2:-2]), odd)
        self.reopen()
        self.assertEqual((self.entries()[:2], self.q.counts["corrupt"]), (held[:2], corrupt))

    def test_file_changed_by_another_writer_during_compaction_is_not_replaced(self):
        before = self.grown()
        row, real, opened = b'{"u":3,"s":"fetching"}\n', os.fsync, self.q._opened

        def add(*_):
            with open(self.path, "ab") as f:
                f.write(row)

        def cut(*_):
            os.truncate(self.path, len(before))

        def swap(*_):
            other = self.state / "other"
            other.write_bytes(before)
            os.replace(other, self.path)

        def opened_late(write):
            got = opened(write)
            if not write:
                add()
            return got
        # grew and shrank back around the read; grew after it; another file of the same size
        for name, early, late, left in (("read", opened_late, cut, before + row), ("size", opened, add, before + row),
                                        ("file", opened, swap, before)):
            if name == "file" and os.name == "nt":
                continue  # Windows replaces no file that is open: src still is at that point
            with self.subTest(name), mock.patch.object(self.q, "_opened", early), \
                    mock.patch.object(mq.os, "fsync", lambda fd: (real(fd), late())):
                self.assertRefused(self.q.move(3, "fetching"), "write_failed")
            self.assertOldFile(left)
            cut()

    def test_short_read_during_compaction_is_not_replaced(self):
        before = self.grown()
        held, opened = self.entries(), self.q._opened
        for size in (0, before.index(b"\n") + 1, len(before) // 2, len(before) - 1):  # none, one line, mid-line, no last newline
            def opened_short(write, size=size):
                f, st = opened(write)
                if not write:
                    os.truncate(self.path, size)
                    real = f.readline

                    def readline(cap):
                        got = real(cap)
                        if not got:  # read to its end: whole again before anything looks at its size
                            self.path.write_bytes(before)
                        return got
                    f.readline = readline
                return f, st
            with self.subTest(size), mock.patch.object(self.q, "_opened", opened_short):
                self.assertRefused(self.q.move(3, "fetching"), "write_failed")
            self.assertOldFile(before)
        self.assertEqual(self.entries(), held)
        self.assertEqual(self.q.move(3, "fetching").state, "fetching")  # the whole file is compacted as usual
        self.assertLess(self.path.stat().st_size, len(before))

    def test_compaction_never_writes_into_a_copy_it_did_not_make(self):
        before = self.grown()
        victim, tmp, real = self.state.parent / "victim", str(self.path) + ".compact", os.unlink
        victim.write_bytes(b"not ours")

        def plant(path, *a, **k):  # another name of a foreign file lands right after the leftover check
            try:
                real(path, *a, **k)
            finally:
                os.link(victim, tmp)
        with mock.patch.object(mq.os, "unlink", plant):
            self.assertRefused(self.q.move(3, "fetching"), "write_failed")
        self.assertEqual((victim.read_bytes(), self.path.read_bytes()), (b"not ours", before))
        self.assertEqual(self.q.move(3, "fetching").state, "fetching")  # that name is removed, the foreign file stays
        self.assertEqual(victim.read_bytes(), b"not ours")
        self.assertFalse(os.path.exists(tmp))

    def test_compaction_through_an_alias_keeps_the_file_name(self):
        before = self.grown()
        if os.name == "nt":  # another case is an alias there, as an 8.3 short name is; elsewhere it is another file
            self.reopen(self.path.with_name(self.path.name.upper()))
        self.assertEqual(self.q.move(3, "fetching").state, "fetching")
        self.assertLess(self.path.stat().st_size, len(before))
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), [mq.QUEUE_NAME, mq.QUEUE_NAME + ".lock"])

    def test_same_size_file_put_in_its_place_is_not_replaced(self):
        before = self.grown()
        with mock.patch.object(mq.os.path, "samestat", side_effect=[True, True, False]):  # append, read, before replace
            self.assertRefused(self.q.move(3, "fetching"), "write_failed")
        self.assertOldFile(before)

    def test_compaction_makes_room_for_many_long_voice_notes(self):  # the worker's real rows, a year's shape scaled
        self.addCleanup(setattr, mq, "MAX_FILE", mq.MAX_FILE)
        mq.MAX_FILE = 256 * 1024
        plain, n = 0, 0
        while True:
            n += 1
            got = self.q.put(n, voice(n))
            if got == mq.Refused("file_full"):
                break
            self.q.move(n, "fetching")
            self.q.move(n, "transcribing")
            self.assertEqual(self.q.move(n, "done", text=self.TURKISH * 10).state, "done")
            plain += len(json.dumps(self.TURKISH * 10)) + 200
            self.assertLessEqual(self.path.stat().st_size, mq.MAX_FILE)
        self.assertGreater(plain, mq.MAX_FILE)  # more than the escaped rows alone could hold
        self.reopen()
        self.assertEqual([self.q.get(i).text for i in range(1, n)], [self.TURKISH * 10] * (n - 1))
        self.assertEqual(self.q.counts["corrupt"], 0)

    # TGQUEUE2: a full queue drops its oldest done records
    NOW, DAY = 1800000000, 86400
    OLD = NOW - 90 * DAY

    @staticmethod
    def taken(uid):  # what the core's saved cursor says; a test puts its own in its place
        return True

    @staticmethod
    def item(uid, state="done", date=OLD, text="x" * 1000):
        """The raw lines the queue writes for one document that reached state."""
        rows = [{"u": uid, "s": "queued", "k": "document", "d": {
            "chat_id": 7, "message_id": 1, "date": date, "file_id": "f", "file_size": None, "mime_type": None,
            "caption": None}}]
        rows += [{"u": uid, "s": "fetching"}] if state != "queued" else []
        rows += {"done": [{"u": uid, "s": "done", "t": text}], "failed": [{"u": uid, "s": "failed", "r": "x"}]}.get(state, [])
        return b"".join(json.dumps(r, separators=(",", ":")).encode() + b"\n" for r in rows)

    def full(self, raw, over=1, **consts):
        """The queue on raw, over bytes short of taking new(); consts are module constants for this test."""
        self.q.close()
        self.path.write_bytes(raw)
        self.q = mq.MediaQueue(self.path, clock=lambda: self.NOW, taken=self.taken)
        self.addCleanup(self.q.close)
        held = len(self.q.pending(200)) + len(self.q.unfinished(200))
        consts["MAX_FILE"] = len(raw) + len(self.item(9999, "queued")) + (held + 1) * mq._RESERVE - over
        for name, value in consts.items():
            patch = mock.patch.object(mq, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        return raw

    def new(self):
        return self.q.put(9999, wire.Document(7, 1, self.OLD, "f", None, None, None))

    def gone(self, uids):
        return [u for u in uids if self.q.get(u) == mq.Refused("unknown")]

    def test_a_full_queue_drops_only_old_done_records_and_takes_the_new_item(self):
        one = len(self.item(1000, text="x" * 4000))  # every uid here has four digits
        uids = range(1000, 2400)  # real constants: 1,000 stay, 1 MB is freed past the need
        raw = self.full(b"".join(self.item(u, text="x" * 4000) for u in uids), over=5)
        with self.assertLogs(mq.__name__, "WARNING") as logs:
            self.assertEqual(self.new().state, "queued")
        count = -(-(5 + 1024 * 1024) // one)
        self.assertEqual(logs.output, ["WARNING:%s:phone media queue full: %d old done records dropped"
                                       % (mq.__name__, count)])
        for _ in range(2):  # in memory, then as a restart reads it
            self.assertEqual((len(self.gone(uids)), self.gone(uids)[-1]), (count, uids[count - 1]))
            self.assertEqual(self.q.get(9999).state, "queued")
            self.assertEqual(self.q.counts["corrupt"], 0)
            self.reopen()
        self.assertTrue(self.path.read_bytes() == raw[count * one:] + self.item(9999, "queued"))  # 5 MB: no diff

    def test_neg_open_and_failed_items_never_go(self):
        stay = [self.item(1, "queued"), self.item(2, "fetching"), self.item(3, "failed"),
                self.item(4, "queued") + b'{"u":4,"s":"done","t":"early"}\n',  # a done line that did not follow: open
                b'{"u":77,"s":"done","t":"nobody"}\n', b"not json\n",
                self.item(78, "queued", date="soon"),  # a date of the wrong type: counted, copied, ages nothing
                b"y" * mq.MAX_LINE + b'y{"u":5,"s":"fetching"}\n']  # an overlong line is no line of item 5
        self.full(b"".join(stay) + self.item(5) + self.item(6), KEEP_DONE=0)
        self.assertEqual(self.new().state, "queued")
        self.assertEqual(self.path.read_bytes(), b"".join(stay) + self.item(9999, "queued"))
        self.assertEqual(self.gone(range(1, 7)), [5, 6])
        self.assertEqual([self.q.get(u).state for u in (1, 2, 3, 4)], ["queued", "fetching", "failed", "queued"])

    def test_neg_the_newest_thousand_and_the_last_thirty_days_stay(self):
        uids = range(2000, 995, -1)  # finished in this order: the update_id does not decide
        self.full(b"".join(self.item(u, text="x") for u in uids))
        self.assertEqual(self.new().state, "queued")
        self.assertEqual(len(self.gone(uids)), 5)
        self.assertEqual(self.gone(uids), [2000, 1999, 1998, 1997, 1996])  # 1,005 records less the last 1,000
        edge = self.NOW - 30 * self.DAY
        self.full(self.item(1, date=edge + 1) + self.item(2) + self.item(3, date=edge), KEEP_DONE=0)
        self.assertRefused(self.new(), "file_full")  # 2 and 3 finished after a message younger than 30 days
        self.full(self.item(3, date=edge) + self.item(2) + self.item(1, date=edge + 1) + self.item(4), KEEP_DONE=0)
        self.assertEqual(self.new().state, "queued")
        self.assertEqual(self.gone((1, 2, 3, 4)), [2, 3])
        self.full(self.item(1, date=self.NOW + 9) + self.item(2), KEEP_DONE=0)
        self.assertEqual(self.new().state, "queued")
        self.assertEqual(self.gone((1, 2)), [2])  # a date past the clock keeps its own record only

    def test_neg_nothing_to_drop_is_still_file_full(self):
        for name, raw, over, keep in (
                ("open and failed", self.item(1, "queued") + self.item(2, "failed"), 1, 0),
                ("the last ones", self.item(1) + self.item(2), 1, 2),
                ("young", self.item(1, date=self.NOW), 1, 0),
                ("too little", self.item(1) + self.item(2), 2 * len(self.item(1)) + 1, 0)):
            with self.subTest(name), self.assertNoLogs(mq.__name__):
                before = self.full(raw, over, KEEP_DONE=keep)
                self.assertRefused(self.new(), "file_full")
                self.assertOldFile(before)
                self.assertEqual(self.gone((1, 2)), [] if b'"u":2,' in raw else [2])
        self.full(self.item(1) + self.item(2), 2 * len(self.item(1)), KEEP_DONE=0)
        self.assertEqual(self.new().state, "queued")  # just enough, the reserve is not

    def test_neg_an_overlong_line_that_ends_like_a_line_frees_nothing(self):
        size = len(self.item(1))
        self.full(self.item(1) + b"y" * mq.MAX_LINE + b'y{"u":1,"s":"fetching"}\n', KEEP_DONE=0)
        self.assertEqual(self.q._old_done(size), {1})
        self.assertEqual(self.q._old_done(size + 1), frozenset())

    def test_neg_nothing_is_dropped_once_the_queue_is_broken(self):
        self.full(self.item(1, text="\u0131" * 1000) + self.item(2), 4001, KEEP_DONE=0)  # the first rewrite frees 4000
        real, calls = self.q._append_once, []

        def close_fails(data, room):
            calls.append(1)
            got = real(data, room)
            if len(calls) == 2:
                self.q._broken = "write_failed"
            return got
        with mock.patch.object(self.q, "_append_once", close_fails):
            self.assertRefused(self.new(), "file_full")
        self.assertEqual(len(calls), 2)
        self.reopen()
        self.assertEqual(self.gone((1, 2)), [])

    def test_a_done_item_out_of_the_queue_reads_no_file_when_none_is_old(self):
        self.full(self.item(1, date=self.NOW), KEEP_DONE=0)
        with mock.patch.object(self.q, "_opened", side_effect=AssertionError("read")):
            self.assertEqual(self.q._old_done(1), frozenset())

    def test_neg_a_queue_file_that_grows_under_the_search_is_left_alone(self):
        raw = self.full(self.item(1) + self.item(2), KEEP_DONE=0)
        real = self.q._opened

        def grow(write):
            with open(self.path, "ab") as f:
                f.write(self.item(3))
            return real(write)
        with mock.patch.object(self.q, "_opened", side_effect=grow), self.assertRaisesRegex(OSError, "grew"):
            self.q._old_done(1)
        self.assertEqual(self.path.read_bytes(), raw + self.item(3))

    def test_neg_a_crash_in_the_rewrite_keeps_the_old_file(self):
        class Crash(BaseException):
            pass
        before = self.full(self.item(1) + self.item(2) + self.item(3), KEEP_DONE=1)
        held, real = self.entries(), self.q._compact
        limit = mq.MAX_FILE
        for step, error in (("fsync", Crash), ("replace", Crash), ("fsync", OSError), ("replace", OSError)):
            def broken(over, gone=frozenset(), step=step, error=error):
                if not gone:
                    return real(over)
                with mock.patch.object(mq.os, step, side_effect=error()):
                    return type(self.q)._compact(self.q, over, gone)
            with self.subTest(step=step, error=error), mock.patch.object(self.q, "_compact", broken):
                if error is Crash:
                    with self.assertRaises(Crash):
                        self.new()
                else:
                    self.assertRefused(self.new(), "write_failed")
            self.assertOldFile(before)
            self.assertEqual(self.entries(), held)  # memory still holds what the file holds
        self.reopen()
        self.assertEqual((self.entries(), self.q.counts["corrupt"], mq.MAX_FILE), (held, 0, limit))
        self.q._clock, self.q._taken = (lambda: self.NOW), self.taken
        self.assertEqual(self.new().state, "queued")
        self.assertEqual(self.gone((1, 2, 3)), [1, 2])

    def test_neg_a_done_item_the_core_has_not_taken_never_goes(self):
        def raises(uid):
            raise OSError("cursor")
        for name, taken in (("no one to ask", None), ("not taken", lambda uid: False), ("unsure", lambda uid: 1),
                            ("no answer", lambda uid: None), ("raises", raises)):
            with self.subTest(name), self.assertNoLogs(mq.__name__):
                self.taken = taken
                before = self.full(self.item(1) + self.item(2), KEEP_DONE=0)
                with mock.patch.object(self.q, "_decode", side_effect=AssertionError("read")):
                    self.assertRefused(self.new(), "file_full")
                self.assertOldFile(before)
                self.assertEqual([e.update_id for e in self.q.finished(-1, 10)], [1, 2])  # still offered
        self.taken = lambda uid: uid in (2, 4)
        self.full(b"".join(self.item(u) for u in range(1, 6)), KEEP_DONE=0)
        self.assertEqual(self.new().state, "queued")
        self.assertEqual(self.gone(range(1, 6)), [2, 4])
        self.full(b"".join(self.item(u) for u in range(1, 6)), 2 * len(self.item(1)) + 1, KEEP_DONE=0)
        self.assertRefused(self.new(), "file_full")  # the taken ones alone free too little

    def test_what_the_rewrite_saves_counts_towards_the_need(self):
        old = self.item(2, text="x" * 600)
        raw = old + self.item(1, date=self.NOW, text="\u0131" * 100)  # written denser it saves 4 bytes a letter
        raw += b"".join(self.item(u, date=self.NOW) for u in range(100, 130))  # so that 400 is no gain of its own
        self.full(raw, 400 + len(old), KEEP_DONE=0)
        self.assertGreater(mq.MAX_FILE // 64, 400)
        self.assertEqual(self.new().state, "queued")
        self.assertEqual(self.gone([1, 2, *range(100, 130)]), [2])
        self.reopen()
        self.assertEqual((self.gone((1, 2)), self.q.get(1).text), ([2], "\u0131" * 100))
        self.full(raw, 400 + len(old) + 1, KEEP_DONE=0)
        self.assertRefused(self.new(), "file_full")
        self.assertOldFile(raw)
        self.assertEqual(self.gone((1, 2)), [])

    def test_neg_room_made_by_the_plain_rewrite_drops_nothing_and_appends_once(self):
        self.full(self.item(1, text="\u0131" * 1000) + self.item(2), KEEP_DONE=0)  # the rewrite alone frees 4000
        with self.assertNoLogs(mq.__name__):
            self.assertEqual(self.new().state, "queued")
        held = self.entries()
        self.assertEqual(self.gone((1, 2)), [])
        self.assertEqual(self.path.read_bytes().count(b'"u":9999,'), 1)
        self.reopen()
        self.assertEqual((self.entries(), self.q.counts["corrupt"]), (held, 0))

    def test_neg_a_done_line_the_replay_ignores_does_not_finish_an_item(self):
        again = b'{"u":1,"s":"done","t":"again"}\n'
        self.full(self.item(1) + self.item(2) + self.item(3, date=self.NOW) + again, KEEP_DONE=0)
        self.assertEqual(self.new().state, "queued")
        self.assertEqual(self.gone((1, 2, 3)), [1, 2])  # the repeated line makes 1 no younger
        first, *rest = self.item(1).splitlines(True)
        self.full(first + again + self.item(2) + b"".join(rest), KEEP_DONE=1)
        self.assertEqual(self.new().state, "queued")
        self.assertEqual(self.gone((1, 2)), [2])  # nor did the early line finish it before 2


class StaticTest(unittest.TestCase):
    def test_no_network_subprocess_or_environment_use(self):
        tree = ast.parse(MODULE.read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names |= {(node.module or "").split(".")[0]} | {a.name for a in node.names}
        self.assertLessEqual(names, {"__future__", "annotations", "heapq", "json", "os", "re", "stat", "threading",
                                     "dataclasses", "dataclass", "pathlib", "Path", "jarvis", "telegram_wire",
                                     "msvcrt", "fcntl", "app_home", "logging", "time"})  # app_home: standard library only
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse(attrs & {"environ", "getenv", "system", "popen", "socket", "urlopen"})

    def test_counts_hold_fixed_keys_and_never_message_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mq.MediaQueue(pathlib.Path(tmp) / mq.QUEUE_NAME) as q:  # closed before the folder goes
                secret = "gizli-mesaj-metni"
                q.put(1, wire.Document(7, 1, 1, "f", None, None, secret))
                q.move(1, "fetching")
                q.move(1, "done", text=secret)
                q.move(1, "done", text=secret)
                q.put(2, wire.Document(7, 1, 1, secret + "\x00", None, None, None))
                counts = q.counts
        self.assertEqual(tuple(counts), mq.COUNT_KEYS)
        self.assertTrue(all(type(v) is int for v in counts.values()))
        self.assertNotIn(secret, json.dumps(counts))

    def test_durations_cover_every_test_class(self):
        data = json.loads((ROOT / "scripts" / "test_durations.d" / "TGMEDIAQ1.json").read_text(encoding="utf-8"))
        classes = {"%s.%s" % (__name__, n) for n, v in globals().items()
                   if isinstance(v, type) and issubclass(v, unittest.TestCase) and v.__module__ == __name__
                   and any(k.startswith("test") for k in vars(v))}
        self.assertEqual(set(data["classes"]), classes)
        self.assertTrue(all(v >= 1.0 for v in data["classes"].values()))


if __name__ == "__main__":
    unittest.main()
