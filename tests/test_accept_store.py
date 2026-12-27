"""AC7ACCEPT1: the answers of the human about one exact result, kept on disk (TEMP only)."""

from dataclasses import replace
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from jarvis import accept_card, accept_store, card_flow
from jarvis.accept_card import Answer
from jarvis.accept_store import Missing, collected, forget, missing, record
from jarvis.clarify import MAX_EXAMPLES, MAX_TEXT, AcceptanceExample
from jarvis.work_ledger import RunState
from jarvis.work_plan import Refusal
from tests import test_accept_card, test_work_finish
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

RUN = "run-7"
KEY = (RUN, "a" * 64, "b" * 64, "c" * 40)
YES = Answer(*KEY, accepted=(2,))
NO = Answer(*KEY, rejected=(2,))


class _Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.folder = self.root / "answers"
        self.folder.mkdir()

    def files(self, folder=None):
        return sorted((folder or self.folder).glob("*.json"))

    def file(self):
        """The file of the run, made by one real record."""
        self.assertIs(record(self.folder, YES), True)
        path, = self.files()
        return path

    def get(self, key=KEY):
        return collected(self.folder, *key)

    def assert_refused(self, out, code):
        self.assertIs(type(out), Refusal, str(out)[:80])
        self.assertEqual(out.code, code, out.detail[:80])

    def assert_closed(self, code):
        """The file is no answer, and no new answer is written over it."""
        self.assert_refused(self.get(), code)
        self.assert_refused(record(self.folder, replace(YES, accepted=(3,))), code)


class FileRefusalTests(_Base):
    def test_neg_an_unreadable_file_is_no_acceptance(self):
        path = self.file()
        for error in (PermissionError("held"), OSError(errno.EIO, "disk")):
            for name in ("open", "lstat"):
                real = getattr(os, name)

                def broken(target, *args, _real=real, _error=error, **kwargs):
                    if Path(target) == path:
                        raise _error
                    return _real(target, *args, **kwargs)

                with self.subTest(name, error=error), mock.patch.object(os, name, broken):
                    self.assert_closed("unreadable")
        self.assertEqual(self.get(), YES)

    def test_a_file_of_another_form_is_refused_and_stays(self):
        path = self.file()
        good = path.read_bytes()
        form = json.loads(good)
        row = form["results"][0]

        def rows(*results):
            return json.dumps({**form, "results": list(results)}).encode()

        bad = {
            "empty": b"", "not utf-8": b"\xff\xfe", "cut": good[:-1], "more": good + b"\n",
            "spaces": good.replace(b": ", b":"), "form": good.replace(b'"form": 1', b'"form": 2'),
            "form is a bool": good.replace(b'"form": 1', b'"form": true'),
            "two forms": good.replace(b'{"form": 1', b'{"form": 1, "form": 1'),
            "another run": good.replace(b'"run-7"', b'"run-8"'), "no result": rows(),
            "a result twice": rows(row, row), "more keys": json.dumps({**form, "x": 1}).encode(),
            "short row": rows(row[:4]), "no numbers": rows([*row[:3], [], []]),
            "both": rows([*row[:3], [2], [2]]), "order": rows([*row[:3], [3, 2], []]),
            "twice": rows([*row[:3], [2, 2], []]), "bool": rows([*row[:3], [True], []]),
            "float": rows([*row[:3], [2.0], []]), "zero": rows([*row[:3], [0], []]),
            "high": rows([*row[:3], [MAX_EXAMPLES + 1], []]), "text": rows([*row[:3], "2", []]),
            "plan": rows(["A" * 64, *row[1:]]), "brief": rows([row[0], "b", *row[2:]]),
            "commit": rows([*row[:2], "c" * 41, *row[3:]]), "null": rows([*row[:3], None, []]),
            "deep": b"[" * 30000,
        }
        for name, raw in bad.items():
            with self.subTest(name):
                self.assertNotEqual(raw, good)
                path.write_bytes(raw)
                self.assert_closed("bad_form")
                self.assertEqual(path.read_bytes(), raw)

        def hostile(raw):
            path.write_bytes(raw if type(raw) is bytes else str(raw).encode("utf-8", "surrogatepass"))
            self.assert_closed("bad_form")

        each(self, HOSTILE_JSON, hostile)

    def test_neg_a_link_or_a_too_large_file_is_refused(self):
        path = self.file()
        good = path.read_bytes()
        os.truncate(path, accept_store.MAX_BYTES + 1)
        self.assert_closed("too_large")
        os.truncate(path, accept_store.MAX_BYTES)
        self.assert_closed("bad_form")  # as large as allowed: read, and no answer
        path.unlink()
        other = self.root / "other.json"
        other.write_bytes(good)
        os.link(other, path)
        self.assert_closed("not_plain")
        self.assertEqual(other.read_bytes(), good)
        path.unlink()
        path.mkdir()
        self.assert_closed("not_plain")

    def test_a_symbolic_link_is_refused(self):
        path = self.file()
        real = os.lstat

        def linked(target, *args, **kwargs):
            st = real(target, *args, **kwargs)
            if Path(target) != path:
                return st
            return SimpleNamespace(st_mode=st.st_mode, st_nlink=1, st_dev=st.st_dev, st_ino=st.st_ino,
                                   st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)

        with mock.patch.object(os, "lstat", linked):
            self.assert_closed("not_plain")

    def test_a_file_changed_while_it_is_opened_is_refused(self):
        path = self.file()
        other = self.root / "other.json"
        other.write_bytes(path.read_bytes())
        self.swap_open(path, other)
        self.assert_closed("not_plain")

    def swap_open(self, path, other):
        real = os.open
        patcher = mock.patch.object(os, "open", lambda target, *args, **kwargs: real(
            other if Path(target) == path else target, *args, **kwargs))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_lock_that_is_a_link_is_refused(self):
        lock = self.file().with_suffix(".lock")
        self.assertTrue(lock.is_file())
        lock.unlink()
        other = self.root / "other"
        other.write_bytes(b"")
        os.link(other, lock)
        self.assert_closed("not_plain")
        self.assert_refused(forget(self.folder, RUN), "not_plain")
        real, first = accept_store._stat, [True]

        def late(path):  # the link comes after the first look
            return None if path == lock and first and first.pop() else real(path)

        with mock.patch.object(accept_store, "_stat", late):
            self.assert_refused(self.get(), "not_plain")

    def test_a_lock_that_is_a_link_is_not_even_opened(self):
        lock, real, opened = self.file().with_suffix(".lock"), os.open, []
        os.link(lock, self.root / "other")

        def seen(target, *args, **kwargs):
            opened.append(Path(target))
            return real(target, *args, **kwargs)

        with mock.patch.object(os, "open", seen):
            self.assert_closed("not_plain")
        self.assertNotIn(lock, opened)

    def test_a_refused_lock_is_closed_again(self):
        self.file()
        real, fds = os.open, []

        def kept(*args, **kwargs):
            fds.append(real(*args, **kwargs))
            return fds[-1]

        with mock.patch.object(os, "open", kept), \
                mock.patch.object(os.path, "samestat", return_value=False):
            self.assert_refused(self.get(), "not_plain")
        self.assertEqual(len(fds), 1)
        with self.assertRaises(OSError):
            os.fstat(fds[0])

    def test_a_lock_changed_while_it_is_opened_is_refused(self):
        lock = self.file().with_suffix(".lock")
        other = self.root / "other"
        other.write_bytes(b"")
        self.swap_open(lock, other)
        self.assert_closed("not_plain")

    def test_a_lock_that_cannot_be_opened_is_refused(self):
        lock, real = self.file().with_suffix(".lock"), os.open

        def broken(target, *args, **kwargs):
            if Path(target) == lock:
                raise PermissionError("held")
            return real(target, *args, **kwargs)

        with mock.patch.object(os, "open", broken):
            self.assert_closed("unreadable")

    def test_neg_a_dangling_link_put_at_the_lock_name_makes_no_file_at_its_target(self):
        out, real = self.root / "outside", accept_store._stat
        for number, call in enumerate((lambda: record(self.folder, YES), self.get,
                                       lambda: forget(self.folder, RUN))):
            planted = []

            def late(path):  # the link comes right after the first look
                seen = real(path)
                if path.suffix == ".lock" and not planted:
                    os.symlink(out, path)
                    planted.append(path)
                return seen

            with self.subTest(number), mock.patch.object(accept_store, "_stat", late):
                got = call()
                self.assertFalse(out.exists())
                self.assert_refused(got, "unreadable")
                self.assertEqual(list(self.folder.iterdir()), planted)
            planted[0].unlink()

    def test_neg_a_lock_that_another_process_is_making_loses_no_answer(self):
        real, waits = os.open, (0, 0)
        for refusals, want in ((1, True), (len(waits), True), (len(waits) + 1, "unreadable")):
            left = [refusals]

            def busy(target, flags, *args, **kwargs):
                if Path(target).suffix == ".lock" and not flags & os.O_CREAT and left[0]:
                    left[0] -= 1
                    raise PermissionError(13, "in use")
                return real(target, flags, *args, **kwargs)

            with self.subTest(refusals), mock.patch.object(accept_store, "REPLACE_WAITS", waits), \
                    mock.patch.object(os, "open", busy):
                got = record(self.folder, replace(YES, run_id=f"run-{refusals}"))
                if want is True:
                    self.assertIs(got, True)
                else:
                    self.assert_refused(got, want)
                self.assertEqual(left, [0])

    def test_no_open_of_the_lock_name_can_make_a_file_elsewhere(self):
        real, opened = os.open, []

        def seen(target, flags, *args, **kwargs):
            opened.append((Path(target).suffix, bool(flags & os.O_CREAT), bool(flags & os.O_EXCL)))
            return real(target, flags, *args, **kwargs)

        with mock.patch.object(os, "open", seen):
            self.assertIsNone(self.get())
        self.assertIn((".lock", False, False), opened)
        for suffix, creates, new_only in opened:
            self.assertTrue(not creates or new_only and (suffix != ".lock" or os.name != "nt"))
        self.assertEqual([p.suffix for p in self.folder.iterdir()], [".lock"])


class FolderTests(_Base):
    def calls(self, folder):
        return record(folder, YES), collected(folder, *KEY), forget(folder, RUN)

    def test_a_folder_that_is_no_full_local_path_is_refused(self):
        share = "\\\\localhost\\C$\\x" if os.name == "nt" else "//x"
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)  # "answers" is there, and nothing here can reach the checkout
        for folder in ("answers", ".", "", self.folder / ".." / "answers", self.root / "none",
                       self.file(), share):
            with self.subTest(str(folder)[-30:]):
                for out in self.calls(folder):
                    self.assert_refused(out, "folder")
        self.assertFalse((self.root / "none").exists())

    @staticmethod
    def shape_only():
        """No call may reach the disk."""
        return mock.patch.object(os, "lstat", side_effect=AssertionError("reached"))

    def test_a_share_is_refused_before_it_is_reached(self):
        with mock.patch.object(accept_store, "Path", lambda folder: SimpleNamespace(
                is_absolute=lambda: True, drive=folder, parts=(folder,), parents=())), self.shape_only():
            for drive in ("\\\\host\\share", "\\\\?\\C:", "\\\\.\\C:"):
                for out in self.calls(drive):
                    self.assert_refused(out, "folder")

    def test_a_folder_behind_a_link_is_refused(self):
        inner = self.folder / "inner"
        inner.mkdir()
        real = os.lstat

        def linked(target, *args, **kwargs):
            st = real(target, *args, **kwargs)
            return st if Path(target) != self.folder else SimpleNamespace(
                st_mode=st.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)

        with mock.patch.object(os, "lstat", linked):
            for folder in (self.folder, inner):
                for out in self.calls(folder):
                    self.assert_refused(out, "folder")
        self.assertEqual(self.files() + self.files(inner), [])

    def test_a_folder_part_that_ends_in_a_space_or_a_period_is_refused_by_its_shape(self):
        for end in (" ", ".", "  ", "..", " .", ". ", "..."):
            for folder in (f"{self.folder}{end}", f"{self.folder}{end}{os.sep}inner",
                           f"{self.root}{end}{os.sep}answers"):
                with self.subTest(folder[-12:]), self.shape_only():
                    for out in self.calls(folder):
                        self.assert_refused(out, "folder")
        self.assertEqual(list(self.folder.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "only Windows reads two names as one")
    def test_neg_nothing_is_written_behind_a_junction_whose_name_ends_in_a_space(self):
        import _winapi
        behind = self.root / "behind"
        (behind / "sub").mkdir(parents=True)
        (self.root / "a" / "sub").mkdir(parents=True)
        link = f"\\\\?\\{self.root}\\a "
        _winapi.CreateJunction(str(behind), link)
        self.addCleanup(os.rmdir, link)
        for out in self.calls(f"{self.root}\\a \\sub"):
            self.assert_refused(out, "folder")
        self.assertEqual(list((behind / "sub").iterdir()), [])

    def test_no_public_function_raises(self):
        def check(value):
            for out in (record(value, YES), record(self.folder, value), collected(value, *KEY),
                        forget(value, RUN), missing(value, None), missing(YES, value)):
                self.assertIs(type(out), Refusal, str(out)[:80])

        each(self, (None, 7, b"x", object(), "a\0b", ("a",)), check)
        for name in ("_locked", "_checked"):
            with mock.patch.object(accept_store, name, side_effect=RuntimeError("odd")):
                self.assert_refused(record(self.folder, YES), "unavailable")
        with mock.patch.object(accept_store, "_locked", side_effect=RuntimeError("odd")):
            self.assert_refused(self.get(), "unavailable")
            self.assert_refused(forget(self.folder, RUN), "unavailable")
        self.assertEqual(self.files(), [])


class InputTests(_Base):
    def test_only_an_answer_as_the_card_makes_it_is_taken(self):
        class Sub(Answer):
            pass

        bad = {
            "none": None, "dict": {"accepted": (2,)}, "subclass": Sub(*KEY, accepted=(2,)),
            "refusal": Refusal("x", "y"), "no number": Answer(*KEY),
            "both": replace(YES, rejected=(3,)), "same in both": replace(YES, rejected=(2,)),
            "list": replace(YES, accepted=[2]), "set": replace(YES, accepted={2}),
            "none in": replace(YES, accepted=None), "order": replace(YES, accepted=(3, 2)),
            "twice": replace(YES, accepted=(2, 2)), "zero": replace(YES, accepted=(0,)),
            "high": replace(YES, rejected=(MAX_EXAMPLES + 1,)),
        }
        for name, answer in bad.items():
            with self.subTest(name):
                self.assert_refused(record(self.folder, answer), "input")

        def number(value):
            if type(value) is not int or not 1 <= value <= MAX_EXAMPLES:
                self.assert_refused(record(self.folder, replace(YES, accepted=(value,))), "input")

        each(self, (*HOSTILE_NUMBERS, True, 2.0, "2", None), number)
        self.assertEqual(self.files(), [])

    def test_a_result_that_is_not_named_exactly_is_refused(self):
        def odd(place):
            def check(value):
                key = (*KEY[:place], value, *KEY[place + 1:])
                self.assert_refused(collected(self.folder, *key), "input")
                self.assert_refused(record(self.folder, Answer(*key, accepted=(2,))), "input")
                if place == 0:
                    self.assert_refused(forget(self.folder, value), "input")
            return check

        for place in (1, 2, 3):
            each(self, (*HOSTILE_TEXT, None, 7, "", "A" * 64, "a" * 63, "a" * 64 + "\n", b"a" * 64),
                 odd(place))
        paths = [part for part in HOSTILE_PATH_PARTS if not accept_card._RUN_ID.fullmatch(part)]
        each(self, (*HOSTILE_TEXT, *paths, None, 7, "", "r" * 65, "r\n", b"r", ["r"]), odd(0))
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_runs_with_names_alike_have_their_own_files(self):
        runs = ("con", "CON", "a.", "a", "A", "a.lock", "a.json", "ended")
        for number, run in enumerate(runs, 1):
            self.assertIs(record(self.folder, replace(YES, run_id=run, accepted=(number,))), True)
        for number, run in enumerate(runs, 1):
            self.assertEqual(self.get((run, *KEY[1:])).accepted, (number,))


class AnswerTests(_Base):
    def test_neg_an_answer_for_another_commit_never_mixes(self):
        for place, value in ((1, "d" * 64), (2, "d" * 64), (3, "d" * 40)):
            with self.subTest(place):
                run = f"run-{place}"
                old = Answer(run, *KEY[1:], accepted=(2, 3))
                key = (run, *KEY[1:place], value, *KEY[place + 1:])
                self.assertIs(record(self.folder, old), True)
                self.assert_refused(self.get(key), "other_result")
                new = Answer(*key, accepted=(4,))
                self.assertIs(record(self.folder, new), True)
                self.assertEqual(self.get(key), new)
                self.assert_refused(self.get((run, *KEY[1:])), "other_result")

    def test_a_rejection_survives_an_answer_for_another_result(self):
        other = replace(YES, commit="d" * 40)
        for answer in (NO, other):
            self.assertIs(record(self.folder, answer), True)
        self.assert_refused(record(self.folder, YES), "rejected")
        self.assertEqual(self.get((*KEY[:3], "d" * 40)), other)  # the refused one changed nothing
        for new in (replace(YES, accepted=(3,)), replace(NO, rejected=(3,))):
            self.assert_refused(record(self.folder, new), "other_result")  # nor does it come back
        self.assertEqual(self.get((*KEY[:3], "d" * 40)), other)

    def test_neg_an_answer_for_an_older_result_leaves_the_current_one(self):
        key = (*KEY[:3], "d" * 40)
        for run, first in (("run-yes", replace(YES, accepted=(2, 4))),
                           ("run-no", replace(NO, rejected=(2, 4)))):
            first, now = replace(first, run_id=run), Answer(run, *key[1:], accepted=(3,))
            self.assertIs(record(self.folder, first), True)
            self.assertIs(record(self.folder, now), True)
            before = {path: path.read_bytes() for path in self.files()}
            with mock.patch.object(accept_store, "_write", side_effect=AssertionError("written")):
                part = replace(first, accepted=first.accepted[:1], rejected=first.rejected[:1])
                for again in (first, part):  # the same tap, and a part of what was said
                    self.assertIs(record(self.folder, again), True)
                for new in (replace(first, accepted=(5,), rejected=()),
                            replace(first, accepted=(), rejected=(5,)),
                            replace(first, accepted=(), rejected=(2, 5))):
                    self.assert_refused(record(self.folder, new), "other_result")
            self.assertEqual({path: path.read_bytes() for path in self.files()}, before)
            self.assertEqual(self.get((run, *key[1:])), now)
            self.assert_refused(self.get((run, *KEY[1:])), "other_result")

    def test_neg_a_rejected_number_is_never_accepted_later(self):
        self.assertIs(record(self.folder, replace(YES, accepted=(2, 3))), True)
        self.assertIs(record(self.folder, NO), True)
        both = replace(NO, accepted=(3,))
        self.assertEqual(self.get(), both)
        for accepted in ((2,), (2, 4)):  # refused as a whole: 4 is not taken either
            self.assert_refused(record(self.folder, replace(YES, accepted=accepted)), "rejected")
            self.assertEqual(self.get(), both)

    def test_two_cards_of_one_result_give_one_answer_with_all_numbers(self):
        for numbers in ((3,), (5,), (2,)):
            self.assertIs(record(self.folder, replace(YES, accepted=numbers)), True)
        self.assertEqual(self.get(), replace(YES, accepted=(2, 3, 5)))
        for numbers in ((7,), (6,)):
            self.assertIs(record(self.folder, replace(NO, rejected=numbers)), True)
        self.assertEqual(self.get(), replace(YES, accepted=(2, 3, 5), rejected=(6, 7)))

    def test_no_file_is_no_answer(self):
        self.assertIsNone(self.get())

    def test_the_same_tap_twice_changes_nothing(self):
        for answer in (YES, NO):
            self.assertIs(record(self.folder, answer), True)
            path, = self.files()
            before = path.read_bytes(), os.stat(path).st_ino
            with mock.patch.object(accept_store, "_write", side_effect=AssertionError("written")):
                self.assertIs(record(self.folder, answer), True)
            self.assertEqual((path.read_bytes(), os.stat(path).st_ino), before)

    def test_the_numbers_are_there_after_a_restart(self):
        self.file()
        child = ("import sys; from jarvis.accept_store import *; from jarvis.accept_card import Answer; "
                 "key = sys.argv[2:]; seen = collected(sys.argv[1], *key).accepted; "
                 "print(seen, record(sys.argv[1], Answer(*key, accepted=(3,))))")
        out = subprocess.run([sys.executable, "-c", child, str(self.folder), *KEY], text=True,
                             capture_output=True, timeout=120, cwd=Path(accept_store.__file__).parents[1])
        self.assertEqual(out.stdout.strip(), "(2,) True", out.stderr[-300:])
        self.assertEqual(self.get(), replace(YES, accepted=(2, 3)))


class WriterTests(_Base):
    def test_neg_two_writers_lose_no_number(self):
        outs, start = [], threading.Barrier(8)

        def write(number):
            start.wait(60)
            outs.append(record(self.folder, replace(YES, accepted=(number,))))

        with mock.patch.object(accept_store, "LOCK_WAIT_S", 60.0):
            threads = [threading.Thread(target=write, args=(n,)) for n in range(1, 9)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(120)
        self.assertEqual(outs, [True] * 8)
        self.assertEqual(self.get(), replace(YES, accepted=tuple(range(1, 9))))

    def test_a_second_caller_between_the_read_and_the_write_waits(self):
        real, inside = accept_store._write, []

        def write(target, raw):
            if not inside:  # the first writer has read the file and not written yet
                inside.append(None)
                inside[:] = [record(self.folder, replace(YES, accepted=(3,))), self.get(),
                             forget(self.folder, RUN)]
            real(target, raw)

        # The wait is over at once; one more round would be a wait without an end.
        with mock.patch.object(accept_store, "LOCK_WAIT_S", 0.0), \
                mock.patch.object(accept_store.time, "sleep", side_effect=AssertionError("waits on")), \
                mock.patch.object(accept_store, "_write", write):
            self.assertIs(record(self.folder, YES), True)
        self.assertEqual(len(inside), 3)
        for out in inside:
            self.assert_refused(out, "locked")
        self.assertIs(record(self.folder, replace(YES, accepted=(3,))), True)
        self.assertEqual(self.get().accepted, (2, 3))

    def test_a_held_lock_is_tried_again(self):
        real, held = accept_store._os_lock, [True, True]

        def lock(fd):
            if held:
                held.pop()
                raise PermissionError("held")
            real(fd)

        with mock.patch.object(accept_store, "_os_lock", lock):
            self.assertIs(record(self.folder, YES), True)
        self.assertEqual(held, [])

    def assert_kept(self, path, before):
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(sorted(p.suffix for p in self.folder.iterdir()), [".json", ".lock"])

    def test_neg_a_broken_write_keeps_the_old_file(self):
        path = self.file()
        before = path.read_bytes()
        for owner, name in ((tempfile, "mkstemp"), (os, "fsync"), (os, "replace")):
            for error in (OSError(errno.ENOSPC, "full"), PermissionError("held")):
                with self.subTest(name, error=error), mock.patch.object(owner, name, side_effect=error), \
                        mock.patch.object(accept_store, "REPLACE_WAITS", (0, 0)):
                    self.assert_refused(record(self.folder, NO), "write_failed")
                self.assert_kept(path, before)
        with mock.patch.object(os, "fsync", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            record(self.folder, NO)
        self.assert_kept(path, before)
        self.assertIs(record(self.folder, NO), True)  # and the lock is free again
        self.assertEqual(self.get(), NO)

    def test_the_bytes_are_on_disk_before_the_name_is_changed(self):
        steps = []
        for name in ("fsync", "replace"):
            real = getattr(os, name)
            patcher = mock.patch.object(
                os, name, lambda *args, _real=real, _name=name: (steps.append(_name), _real(*args))[1])
            patcher.start()
            self.addCleanup(patcher.stop)
        self.file()
        self.assertEqual(steps, ["fsync", "replace"])

    def test_a_file_held_for_a_moment_is_replaced_later(self):
        self.file()
        real, held = os.replace, [True, True]

        def replace_(source, target):
            if held:
                held.pop()
                raise PermissionError("held")
            real(source, target)

        with mock.patch.object(accept_store, "REPLACE_WAITS", (0, 0)), \
                mock.patch.object(os, "replace", replace_):
            self.assertIs(record(self.folder, NO), True)
        self.assertEqual((held, self.get()), ([], NO))

    def test_what_a_killed_writer_left_is_no_answer(self):
        (self.folder / ".abc.tmp").write_bytes(b'{"form": 1')
        self.assertIsNone(self.get())
        self.assertIs(record(self.folder, YES), True)
        self.assertEqual(self.get(), YES)

    def test_a_file_never_grows_over_what_is_read(self):
        path = self.file()
        before = path.read_bytes()
        with mock.patch.object(accept_store, "MAX_BYTES", len(before)):
            self.assert_refused(record(self.folder, replace(YES, accepted=(3,))), "too_large")
            self.assertEqual(self.get(), YES)
        self.assert_kept(path, before)


class ForgetTests(_Base):
    def assert_over(self):
        for out in (record(self.folder, YES), self.get()):
            self.assert_refused(out, "ended")

    def test_the_file_is_moved_and_the_run_takes_no_more_answers(self):
        path = self.file()
        before = path.read_bytes()
        other = replace(YES, run_id="run-8")
        self.assertIs(record(self.folder, other), True)
        for _ in range(2):
            self.assertIs(forget(self.folder, RUN), True)
            self.assertFalse(path.exists())
            self.assertEqual((self.folder / "ended" / path.name).read_bytes(), before)
            self.assert_over()
        self.assertEqual(self.get(("run-8", *KEY[1:])), other)
        self.assertIs(forget(self.folder, "run-8"), True)
        self.assertEqual(len(self.files(self.folder / "ended")), 2)

    def test_neg_a_run_without_a_file_takes_no_answer_after_its_end(self):
        for _ in range(2):
            self.assertIs(forget(self.folder, RUN), True)
            self.assert_over()
            mark, = self.files(self.folder / "ended")
            self.assertEqual((mark.read_bytes(), self.files()), (b"", []))
        other = replace(YES, run_id="run-8")  # only this run has ended
        self.assertIs(record(self.folder, other), True)
        self.assertEqual(self.get(("run-8", *KEY[1:])), other)

    def test_a_mark_that_cannot_be_made_is_no_end(self):
        self.assertIsNone(self.get())  # the lock is there
        for name in ("mkdir", "rename" if os.name == "nt" else "open"):
            with mock.patch.object(os, name, side_effect=PermissionError("held")), \
                    mock.patch.object(accept_store, "REPLACE_WAITS", (0,)):
                self.assertIs(type(forget(self.folder, RUN)), Refusal)
        self.assertIsNone(self.get())
        self.assertEqual(list((self.folder / "ended").iterdir()), [])

    def test_neg_a_link_that_comes_to_the_ended_folder_after_the_look_is_not_followed(self):
        out, link = self.root / "outside", self.folder / "ended"
        out.mkdir()
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(out), str(link))
        else:
            link.symlink_to(out)
        with mock.patch.object(accept_store, "_ended", return_value=False):
            for number in range(2):  # without a file and with one
                self.assert_refused(forget(self.folder, RUN), "folder")
                self.assertEqual(list(out.iterdir()), [])
                self.assertIs(record(self.folder, YES), True)

    @unittest.skipUnless(os.name == "nt", "a rename refuses a taken name only on Windows")
    def test_neg_what_comes_to_the_ended_name_after_the_look_is_not_written_over(self):
        name, out = self.file().name, self.root / "outside"
        home = self.folder / "ended"
        home.mkdir()
        for has_file in (True, False):
            for link in (False, True):
                with self.subTest(has_file=has_file, link=link):
                    (os.symlink if link else Path.write_bytes)(*(out, home / name) if link else (home / name, b"x"))
                    with mock.patch.object(accept_store, "_ended", return_value=False):
                        self.assert_refused(forget(self.folder, RUN), "unavailable")
                    self.assertEqual(len(self.files()), has_file)
                    self.assertEqual((home / name).is_symlink(), link)
                    self.assertFalse(out.exists())
                    self.assertEqual([p.name for p in home.iterdir()], [name])
                    if not link:
                        self.assertEqual((home / name).read_bytes(), b"x")
                (home / name).unlink()
            (self.folder / name).unlink(missing_ok=True)

    def test_a_bad_file_is_moved_unread(self):
        path = self.file()
        path.write_bytes(b"\xff")
        self.assertIs(forget(self.folder, RUN), True)
        self.assertEqual((self.folder / "ended" / path.name).read_bytes(), b"\xff")
        self.assert_over()

    def test_an_ended_file_is_never_written_over(self):
        path = self.file()
        self.assertIs(forget(self.folder, RUN), True)
        path.write_bytes(b"new")
        self.assert_refused(forget(self.folder, RUN), "ended")
        self.assertEqual(path.read_bytes(), b"new")
        self.assertNotEqual((self.folder / "ended" / path.name).read_bytes(), b"new")

    def test_a_move_that_fails_keeps_the_file(self):
        self.file()
        for name in ("mkdir", "rename"):
            with mock.patch.object(os, name, side_effect=PermissionError("held")), \
                    mock.patch.object(accept_store, "REPLACE_WAITS", (0,)):
                self.assert_refused(forget(self.folder, RUN), "unavailable")
            self.assertEqual(self.get(), YES)
        self.assertIs(forget(self.folder, RUN), True)

    def test_an_ended_folder_that_is_a_file_or_a_link_is_refused(self):
        self.file()
        home = self.folder / "ended"
        home.write_bytes(b"")
        self.assert_closed("folder")
        self.assert_refused(forget(self.folder, RUN), "folder")
        home.unlink()
        if os.name != "nt":
            home.symlink_to(self.root, target_is_directory=True)
        else:
            import _winapi
            _winapi.CreateJunction(str(self.root), str(home))
        self.assert_closed("folder")
        self.assert_refused(forget(self.folder, RUN), "folder")
        self.assertEqual(len(self.files()), 1)


class CardTests(test_accept_card._Base):
    """The store behind the real cards, the real card flow and the real tap check."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        patcher = mock.patch.object(
            test_accept_card._Run, "take", lambda run, answer: record(self.folder, answer))
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()

    def so_far(self):
        now = self.run_.now
        return collected(self.folder, now.run_id, now.plan_hash, now.brief_hash, now.commit)

    def long(self, *texts):
        """A result whose manual examples have these texts."""
        self.run_.now = test_accept_card.pending(test_accept_card.brief_of(tuple(
            AcceptanceExample(text, manual=True) for text in texts)), numbers=tuple(range(1, len(texts) + 1)))
        return self.run_.now

    def assert_shown_in_full(self, whole, cards):
        """Every number has a group, every group is a card of the real flow, one more is too much."""
        self.assertEqual(sum(cards, ()), whole.numbers)
        for index, group in enumerate(cards):
            self.ask(replace(whole, numbers=group))
            for after in cards[index + 1:index + 2]:
                more = accept_card.ask_card(replace(whole, numbers=(*group, after[0])))
                made = self.flow.create(more.kind, more.text, more.ref, more.ref_hash)
                self.assertEqual((made.verdict, made.reason),
                                 (card_flow.REFUSED, "text too long to show"))

    def test_taps_on_two_cards_are_kept_and_a_rejection_stays(self):
        whole = self.run_.now
        for group in ((2,), (3,)):
            self.run_.now = replace(whole, numbers=group)
            card, card_id = self.ask()
            self.assertEqual(self.tap(card_id).verdict, card_flow.APPROVED)
        self.run_.now = whole
        self.assertEqual(self.so_far().accepted, (2, 3))
        self.assertEqual(missing(whole, self.so_far()), Missing())
        self.run_.now = replace(whole, numbers=(3,))
        card, card_id = self.ask()
        self.assertEqual(self.tap(card_id, "reject").verdict, card_flow.REJECTED)
        no = accept_card.rejection(self.run_.current, card.ref, card.ref_hash)
        self.assertIs(record(self.folder, no), True)
        card, card_id = self.ask()
        self.assertEqual(self.tap(card_id).verdict, card_flow.FAILED)
        self.assertEqual((self.so_far().accepted, self.so_far().rejected), ((2,), (3,)))

    def test_a_long_result_is_split_into_cards(self):
        whole = self.long(*(f"{n} " + "x" * 600 for n in range(1, 8)))
        out = missing(whole, None)
        self.assertGreater(len(out.cards), 1)
        self.assertEqual((sum(out.cards, ()), out.too_long), (whole.numbers, ()))
        self.assert_shown_in_full(whole, out.cards)
        for group in out.cards:
            self.run_.now = replace(whole, numbers=group)
            self.assertEqual(self.tap(self.ask()[1]).verdict, card_flow.APPROVED)
        self.run_.now = whole
        self.assertEqual(self.so_far().accepted, whole.numbers)
        self.assertEqual(missing(whole, self.so_far()), Missing())

    def test_an_example_that_fits_no_card_is_named(self):
        whole = self.long("a", "x" * MAX_TEXT, "b")
        self.assertEqual(missing(whole, None), Missing(((1, 3),), (2,)))
        whole = self.long("x" * MAX_TEXT)
        self.assertEqual(missing(whole, None), Missing((), (1,)))

    def test_the_normal_form_is_measured_too(self):
        whole = self.long(*["\u0958" * 500] * 3)  # each one is two characters in the normal form
        out = missing(whole, None)
        self.assertEqual(out, Missing(((1,), (2,), (3,))))
        self.assert_shown_in_full(whole, out.cards)
        whole = self.long(*["e\u0301" * 450] * 3)  # shorter in the normal form; the flow measures both
        self.assert_shown_in_full(whole, missing(whole, None).cards)

    def test_a_line_separator_in_an_example_still_gives_a_card(self):
        whole = self.long("one\u2028two\x85three\nfour")
        self.assert_shown_in_full(whole, missing(whole, None).cards)

    def test_only_numbers_without_an_answer_need_a_card(self):
        whole = self.long(*"abcde")
        key = whole.run_id, whole.plan_hash, whole.brief_hash, whole.commit
        for answer, cards in ((Answer(*key, accepted=(2,)), ((1, 3, 4, 5),)),
                              (Answer(*key, accepted=(1, 4), rejected=(2,)), ((3, 5),)),
                              (Answer(*key, rejected=(1, 2, 3, 4, 5)), ())):
            self.assertEqual(missing(whole, answer), Missing(cards))

    def test_a_card_refused_on_the_way_is_passed_on(self):
        whole, real, first = self.long("a", "b"), accept_card.ask_card, [True]

        def late(pending):
            return real(pending) if first and first.pop() else Refusal("input", "late")

        with mock.patch.object(accept_card, "ask_card", late):
            out = missing(whole, None)
        self.assert_refused(out, "input")
        self.assertEqual(out.detail, "late")

    def test_missing_refuses_what_does_not_belong_together(self):
        whole = self.run_.now
        key = whole.run_id, whole.plan_hash, whole.brief_hash, whole.commit
        good = Answer(*key, accepted=(2,))
        for change in ({"run_id": "run-8"}, {"plan_hash": "e" * 64}, {"brief_hash": "e" * 64},
                       {"commit": "e" * 40}):
            self.assert_refused(missing(whole, replace(good, **change)), "other_result")
        gone = Refusal("unreadable", "x")
        self.assertIs(missing(whole, gone), gone)
        for bad in ((2,), {}, Answer(*key), replace(good, accepted=[2])):
            self.assert_refused(missing(whole, bad), "input")
        for bad in (None, replace(whole, numbers=()), replace(whole, numbers=(1,))):
            out = accept_card.ask_card(bad)
            self.assertIs(type(out), Refusal)
            self.assertEqual(missing(bad, None), out)


class FinishTests(test_work_finish.RealResultTests.__base__):  # the base itself is no name there
    def test_finish_run_ends_done_with_the_collected_answer(self):
        folder = self.scratch / "answers"
        folder.mkdir()
        look = test_work_finish.LOOK
        self.ready(replace(test_work_finish.MANUAL, acceptance_examples=(look, look)))

        def so_far():
            now = self.answer()
            return collected(folder, now.run_id, now.plan_hash, now.brief_hash, now.commit)

        self.assertIsNone(so_far())
        self.assertIs(record(folder, self.answer(accepted=(1,))), True)
        out = self.finish(answer=so_far())
        self.assertIs(self.state(), RunState.ACCEPTING, out)
        self.assertEqual(self.deliveries, [])
        self.assertIs(record(folder, self.answer(accepted=(2,))), True)
        out = self.finish(answer=so_far())
        self.assertIs(self.state(), RunState.DONE, out)
        self.assertEqual(self.deliveries, [("r", self.commit)])


if __name__ == "__main__":
    unittest.main()
