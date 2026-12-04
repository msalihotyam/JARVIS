"""TGMEDIAQ1: the durable queue for inbound phone media. Temp dirs only; no socket, no real talk/ folder."""

import ast
import io
import json
import os
import pathlib
import tempfile
import threading
import unittest
from unittest import mock

from jarvis import talk_tg_media_queue as mq
from jarvis import telegram_wire as wire
from tests import adversarial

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
        self.q = mq.MediaQueue(self.path)

    def lines(self):
        return self.path.read_bytes().split(b"\n")

    def assertRefused(self, got, reason):
        self.assertEqual(got, mq.Refused(reason))


class PutTest(Base):
    def test_put_appends_one_queued_line_and_restart_reads_it(self):
        got = self.q.put(5, voice())
        self.assertEqual((got.update_id, got.kind, got.state, got.descriptor), (5, "voice", "queued", voice()))
        self.assertEqual(len(self.lines()), 2)  # one line plus the final newline
        again = mq.MediaQueue(self.path)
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
        self.assertEqual(len(mq.MediaQueue(self.path).pending(10)), 0)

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
        mq.MediaQueue(self.path)  # what was written reads back
        self.assertEqual(mq.MediaQueue(self.path).counts["corrupt"], 0)

    def test_201st_open_put_is_queue_full(self):
        for uid in range(mq.MAX_OPEN):
            self.assertIsInstance(self.q.put(uid, voice(uid)), mq.Entry)
        self.assertRefused(self.q.put(999, voice()), "queue_full")
        self.q.move(0, "failed", reason="too_big")  # a terminal entry frees a slot
        self.assertIsInstance(self.q.put(999, voice()), mq.Entry)
        self.assertRefused(mq.MediaQueue(self.path).put(1000, voice()), "queue_full")


class MoveTest(Base):
    def test_voice_walks_every_state_and_done_carries_the_item(self):
        self.q.put(42, voice())
        for state in ("fetching", "transcribing"):
            self.assertEqual(self.q.move(42, state).state, state)
        done = self.q.move(42, "done", text="merhaba")
        self.assertEqual(done.item, {"id": "tg.42", "kind": "text", "text": "merhaba"})
        self.assertEqual(len(self.lines()), 5)  # one line per transition
        self.assertEqual(mq.MediaQueue(self.path).get(42), done)

    def test_failed_carries_its_reason_and_no_item(self):
        self.q.put(3, doc())
        got = self.q.move(3, "failed", reason="too_big")
        self.assertEqual((got.state, got.reason, got.item), ("failed", "too_big", None))
        self.assertEqual(mq.MediaQueue(self.path).get(3), got)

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
        again = mq.MediaQueue(self.path)
        self.assertEqual((again.get(1).state, again.counts["corrupt"]), ("fetching", 1))

    def test_started_entries_are_listed_after_restart_and_resume(self):
        self.q.put(1, photo())
        self.q.put(2, voice(2))
        self.q.put(3, doc(3))
        self.q.move(1, "fetching")
        self.q.move(2, "fetching")
        self.q.move(2, "transcribing")
        again = mq.MediaQueue(self.path)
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
        self.assertEqual([e.update_id for e in mq.MediaQueue(self.path).pending(10)], [30, 20])
        for limit in (-1, True, 1.5, None):
            self.assertRefused(self.q.pending(limit), "limit")


class CrashTest(Base):
    def test_torn_last_line_is_ignored_reported_and_kept_apart(self):
        self.q.put(1, voice())
        self.q.put(2, voice(2))
        with open(self.path, "ab") as f:
            f.write(b'{"u":3,"s":"que')
        again = mq.MediaQueue(self.path)
        self.assertEqual(again.counts["torn"], 1)
        self.assertEqual([e.update_id for e in again.pending(10)], [1, 2])
        self.assertIsInstance(again.put(4, voice(4)), mq.Entry)
        third = mq.MediaQueue(self.path)  # the torn piece was cut off by the next write, not glued to 4
        self.assertEqual([e.update_id for e in third.pending(10)], [1, 2, 4])
        self.assertEqual((third.counts["torn"], third.counts["corrupt"]), (0, 0))

    def test_tail_missing_only_its_newline_is_kept_before_and_after_the_next_append(self):
        self.q.put(1, doc())
        self.q.move(1, "fetching")
        with open(self.path, "ab") as f:
            f.write(b'{"u":1,"s":"done","t":"x"}')
        again = mq.MediaQueue(self.path)
        self.assertEqual((again.get(1).state, again.counts["torn"]), ("done", 0))
        self.assertRefused(again.move(1, "failed", reason="late"), "transition")
        self.assertIsInstance(again.put(2, voice(2)), mq.Entry)
        third = mq.MediaQueue(self.path)
        self.assertEqual((third.get(1).state, third.get(2).state), ("done", "queued"))
        self.assertEqual((third.counts["torn"], third.counts["corrupt"]), (0, 0))

    def test_largest_valid_lines_read_back_and_longer_ones_are_refused(self):
        big = "\U0001F600" * mq.MAX_TEXT  # 12 escaped bytes a char
        self.q.put(1, doc())
        self.q.move(1, "fetching")
        self.assertEqual(self.q.move(1, "done", text=big).text, big)
        wide = "\U0001F600" * mq.MAX_STR
        self.assertIsInstance(self.q.put(2, wire.Document(7, 2, 1700000000, wide, None, wide, wide)), mq.Entry)
        again = mq.MediaQueue(self.path)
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
        q = mq.MediaQueue(self.path)
        self.assertEqual(q.counts["corrupt"], len(bad) + 1)
        self.assertIsInstance(q.put(2, voice(2)), mq.Entry)
        self.assertEqual(q.move(1, "fetching").state, "fetching")
        again = mq.MediaQueue(self.path)
        self.assertEqual([(e.update_id, e.state) for e in (again.get(1), again.get(2))],
                         [(1, "fetching"), (2, "queued")])

    def test_hostile_json_lines_never_raise(self):
        def check(text):
            self.path.write_text(text + "\n", encoding="utf-8")
            self.assertEqual(mq.MediaQueue(self.path).counts["corrupt"], 1)
        adversarial.each(self, adversarial.HOSTILE_JSON, check)

    def test_unreadable_file_refuses_every_call(self):
        self.path.mkdir()  # a directory where the file should be
        q = mq.MediaQueue(self.path)
        self.assertRefused(q.put(1, voice()), "unreadable")
        self.assertRefused(q.move(1, "fetching"), "unreadable")
        self.assertRefused(q.pending(5), "unreadable")
        self.assertRefused(q.get(1), "unreadable")

    def test_write_failure_is_refused_and_memory_unchanged(self):
        q = mq.MediaQueue(self.state / "missing" / mq.QUEUE_NAME)
        self.assertRefused(q.put(1, voice()), "write_failed")
        self.assertRefused(q.get(1), "unknown")
        q._path.parent.mkdir()
        self.assertIsInstance(q.put(1, voice()), mq.Entry)
        self.assertEqual(mq.MediaQueue(q._path).counts["corrupt"], 0)  # the fresh-line newline is no corrupt line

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
        again = mq.MediaQueue(self.path)
        self.assertEqual((again.get(1).state, again.counts),
                         ("fetching", {"written": 0, "corrupt": 0, "torn": 0, "refused": 0}))
        with open(self.path, "ab") as f:  # grown by someone else after the load
            f.write(b"\n")
        self.assertRefused(again.move(1, "failed", reason="x"), "file_changed")  # the size is checked at write time
        self.assertRefused(mq.MediaQueue(self.path).get(1), "unreadable")

    def test_fresh_line_prefix_counts_toward_max_file(self):
        self.q.put(1, doc())
        self.q.put(2, doc(2))
        with open(self.path, "ab") as f:  # a usable tail: kept, never cut, so the next line needs a newline first
            f.write(b'{"u":2,"s":"fetching"}')
        size, step = self.path.stat().st_size, len(b'{"u":1,"s":"fetching"}\n')
        again = mq.MediaQueue(self.path)
        self.addCleanup(setattr, mq, "MAX_FILE", mq.MAX_FILE)
        mq.MAX_FILE = size + step
        self.assertRefused(again.move(1, "fetching"), "file_full")
        mq.MAX_FILE = size + step + 1
        self.assertEqual(again.move(1, "fetching").state, "fetching")
        third = mq.MediaQueue(self.path)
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
                mq.MediaQueue(self.path).put(1, doc())
                good = self.path.read_bytes()
                with open(self.path, "ab") as f:  # a crash tore the next write
                    f.write(tail)
                again = mq.MediaQueue(self.path)
                mq.MAX_FILE = len(good) + len(line)  # exactly the room the put kept for this line
                self.assertEqual(again.move(1, "fetching").state, "fetching")
                self.assertEqual(self.path.read_bytes(), good + line)
                third = mq.MediaQueue(self.path)
                self.assertEqual((third.get(1).state, third.counts["corrupt"], third.counts["torn"]), ("fetching", 0, 0))

    def test_failed_write_after_a_cut_rolls_back_to_the_cut_and_a_failed_cut_refuses(self):
        self.q.put(1, doc())
        good = self.path.read_bytes()
        with open(self.path, "ab") as f:
            f.write(b'{"u":1,"s":"fetc')
        torn = self.path.read_bytes()
        cutless = mq.MediaQueue(self.path)
        with mock.patch.object(mq.os, "ftruncate", side_effect=OSError()):
            self.assertRefused(cutless.move(1, "fetching"), "write_failed")
        self.assertRefused(cutless.get(1), "write_failed")  # cut or not is unknown: refuse until reload
        self.assertEqual(self.path.read_bytes(), torn)
        again = mq.MediaQueue(self.path)
        with mock.patch.object(mq.os, "fsync", side_effect=[None, OSError(), None]):  # cut, write, rollback
            self.assertRefused(again.move(1, "fetching"), "write_failed")
        self.assertEqual((self.path.read_bytes(), again.get(1).state), (good, "queued"))
        self.assertEqual(again.move(1, "fetching").state, "fetching")
        self.assertEqual(mq.MediaQueue(self.path).counts, {"written": 0, "corrupt": 0, "torn": 0, "refused": 0})

    def test_fsync_failure_after_the_write_rolls_the_line_back(self):
        self.q.put(1, doc())
        before = self.path.read_bytes()
        with mock.patch.object(mq.os, "fsync", side_effect=[OSError(), None]) as fsync:
            self.assertRefused(self.q.move(1, "fetching"), "write_failed")
        self.assertEqual(fsync.call_count, 2)  # the truncate is made durable too
        self.assertEqual((self.path.read_bytes(), self.q.get(1).state), (before, "queued"))
        self.assertEqual(mq.MediaQueue(self.path).get(1).state, "queued")
        self.assertEqual(self.q.move(1, "fetching").state, "fetching")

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
        self.assertEqual(mq.MediaQueue(self.path).counts["corrupt"], 0)

    def test_failed_rollback_refuses_until_reload(self):
        self.q.put(1, doc())
        with mock.patch.object(mq.os, "fsync", side_effect=OSError()), \
                mock.patch.object(mq.os, "ftruncate", side_effect=OSError()):
            self.assertRefused(self.q.move(1, "fetching"), "write_failed")
        self.assertRefused(self.q.get(1), "write_failed")
        self.assertRefused(self.q.put(2, doc(2)), "write_failed")
        self.assertEqual(mq.MediaQueue(self.path).get(1).state, "fetching")  # what landed is what reloads

    def test_replay_keeps_the_open_cap(self):
        for uid in range(mq.MAX_OPEN):
            self.q.put(uid, doc(uid))
        with open(self.path, "ab") as f:
            f.write(self.lines()[0].replace(b'{"u":0,', b'{"u":999,', 1) + b"\n")
        again = mq.MediaQueue(self.path)
        self.assertEqual((len(again.pending(300)), again.counts["corrupt"]), (mq.MAX_OPEN, 1))
        self.assertRefused(again.get(999), "unknown")

    def test_overlong_lines_are_read_in_bounded_pieces(self):
        self.q.put(1, doc())
        self.addCleanup(setattr, mq, "MAX_LINE", mq.MAX_LINE)
        mq.MAX_LINE = 200
        with open(self.path, "ab") as f:  # an overlong middle line over three pieces, blank lines, an overlong tail
            f.write(b"x" * 450 + b"\n" + b'{"u":1,"s":"fetching"}\n' + b"\n" * 5 + b"y" * 450)
        again = mq.MediaQueue(self.path)
        self.assertEqual((again.get(1).state, again.counts["corrupt"], again.counts["torn"]), ("fetching", 6, 1))
        self.assertEqual(again.move(1, "done", text="x").state, "done")  # kept apart from the torn tail
        third = mq.MediaQueue(self.path)
        self.assertEqual((third.get(1).state, third.counts["corrupt"], third.counts["torn"]), ("done", 6, 0))

    def test_overlong_tail_on_a_piece_boundary_is_torn_and_never_applied(self):
        self.addCleanup(setattr, mq, "MAX_LINE", mq.MAX_LINE)
        mq.MAX_LINE = 200
        for tail in (b"z" * 201, b"x" * 201 + b'{"u":1,"s":"fetching"}'):
            with self.subTest(size=len(tail)):
                self.path.unlink(missing_ok=True)
                mq.MediaQueue(self.path).put(1, doc())
                with open(self.path, "ab") as f:
                    f.write(tail)
                again = mq.MediaQueue(self.path)
                self.assertEqual((again.get(1).state, again.counts["torn"]), ("queued", 1))
                self.assertEqual(again.move(1, "fetching").state, "fetching")  # starts a fresh line
                third = mq.MediaQueue(self.path)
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
            self.assertRefused(mq.MediaQueue(self.path).get(1), "unreadable")

    def test_file_swapped_under_its_path_is_refused(self):
        self.q.put(1, doc())
        before = self.path.read_bytes()
        with mock.patch.object(mq.os.path, "samestat", return_value=False):
            self.assertRefused(self.q.move(1, "fetching"), "write_failed")
            self.assertRefused(mq.MediaQueue(self.path).get(1), "unreadable")
        self.assertEqual(self.path.read_bytes(), before)

    def test_finished_pages_terminal_entries_by_cursor_after_reload(self):
        for uid in (9, 3, 7, 5, 1):
            self.q.put(uid, doc(uid))
        for uid in (9, 3, 7, 1):
            self.q.move(uid, "fetching")
        self.q.move(7, "failed", reason="x")
        for uid in (9, 3, 1):
            self.q.move(uid, "done", text="t")
        again = mq.MediaQueue(self.path)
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

    def test_second_writer_on_one_path_is_refused_not_interleaved(self):
        self.q.put(1, doc())
        other = mq.MediaQueue(self.path)
        self.assertEqual(other.move(1, "fetching").state, "fetching")
        before = self.path.read_bytes()
        self.assertRefused(self.q.move(1, "fetching"), "file_changed")
        self.assertRefused(self.q.get(1), "file_changed")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(mq.MediaQueue(self.path).get(1).state, "fetching")

    def test_second_process_append_during_a_failing_write_is_never_dropped(self):
        self.q.put(1, doc())
        b = mq.MediaQueue(self.path)
        b._lock = threading.Lock()  # stands for another process: only the file lock is shared
        got = []

        class Failing(io.FileIO):
            def write(self, data):
                if not got:
                    got.append(b.put(2, doc(2)))  # B appends between A's size check and A's write
                    raise OSError("disk")
                return super().write(data)
        with mock.patch.object(mq, "open", create=True, new=lambda p, m, buffering: Failing(p, m.replace("b", ""))):
            self.assertRefused(self.q.move(1, "fetching"), "write_failed")
        self.assertRefused(got[0], "write_failed")  # refused at once while A holds the lock, never a wait
        self.assertIsInstance(b.put(2, doc(2)), mq.Entry)  # A rolled back to B's view: B writes now
        again = mq.MediaQueue(self.path)
        self.assertEqual([(e.update_id, e.state) for e in again.pending(10)], [(1, "queued"), (2, "queued")])

    def test_writer_lock_held_elsewhere_refuses_at_once_and_is_released_after_every_outcome(self):
        def free():
            mq._unlock_writer(mq._lock_writer(self.path))  # OSError if a call left the lock held
        self.q.put(1, doc())
        free()
        held = mq._lock_writer(self.path)
        try:
            self.assertRefused(self.q.move(1, "fetching"), "write_failed")
            self.assertEqual(self.q.get(1).state, "queued")  # nothing landed: not broken
        finally:
            mq._unlock_writer(held)
        self.addCleanup(setattr, mq, "MAX_FILE", mq.MAX_FILE)
        mq.MAX_FILE = self.path.stat().st_size
        self.assertRefused(self.q.move(1, "fetching"), "file_full")
        free()
        mq.MAX_FILE = mq.MAX_FILE * 2
        with mock.patch.object(mq.os, "fsync", side_effect=[OSError(), None]):
            self.assertRefused(self.q.move(1, "fetching"), "write_failed")
        free()
        self.assertEqual(self.q.move(1, "fetching").state, "fetching")
        free()
        with open(self.path, "ab") as f:
            f.write(b"\n")
        self.assertRefused(self.q.move(1, "done", text="x"), "file_changed")
        free()

    def test_hard_link_and_link_parent_are_refused(self):
        self.q.put(1, doc())
        before, alias = self.path.read_bytes(), self.path.parent / "alias.jsonl"
        os.link(self.path, alias)
        self.assertRefused(self.q.move(1, "fetching"), "write_failed")
        self.assertRefused(mq.MediaQueue(self.path).get(1), "unreadable")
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
        self.assertRefused(mq.MediaQueue(via / mq.QUEUE_NAME).get(1), "unreadable")
        self.assertEqual(self.path.read_bytes(), before)

    def test_unc_path_is_refused_without_touching_it(self):
        with mock.patch.object(mq.os, "lstat", side_effect=AssertionError("touched")):
            q = mq.MediaQueue("\\\\server\\share\\" + mq.QUEUE_NAME)
        self.assertRefused(q.put(1, doc()), "path")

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
        self.assertEqual(mq.MediaQueue(self.path).get(1).state, "fetching")

    def test_put_keeps_room_for_open_entries_to_finish(self):
        self.q.put(1, doc())
        self.addCleanup(setattr, mq, "MAX_FILE", mq.MAX_FILE)
        mq.MAX_FILE = self.path.stat().st_size + 2 * mq._RESERVE  # entry 1's room, not a second entry's too
        self.assertRefused(self.q.put(2, doc(2)), "file_full")
        self.assertEqual(self.q.move(1, "fetching").state, "fetching")
        self.assertEqual(self.q.move(1, "done", text="é" * mq.MAX_TEXT).state, "done")
        self.assertEqual(mq.MediaQueue(self.path).get(1).state, "done")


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
                                     "msvcrt", "fcntl"})
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse(attrs & {"environ", "getenv", "system", "popen", "socket", "urlopen"})

    def test_counts_hold_fixed_keys_and_never_message_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = mq.MediaQueue(pathlib.Path(tmp) / mq.QUEUE_NAME)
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
