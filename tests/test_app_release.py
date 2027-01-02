"""E7REL1: newest, back and tidy. Real git, real copies and real locks below TEMP; nothing else is opened."""
import _winapi
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from jarvis import app_home, app_release, app_store, app_switch
from jarvis.app_release import EXTRA, Ready, Refused, Tidied, tidy
from jarvis.app_store import check_copy, list_copies, make_copy
from jarvis.n6_lease import _locked
from tests.test_app_store import commit, git, new_repo

ABSENT = "f" * 40


HOME = Path(os.environ["TEMP"]).resolve()  # only a name in the mark of a copy: nothing is read or written there


def mark(folder):
    assert type(app_home.write(folder, home=HOME)) is app_home.Ok


def newest(*args, logon=mark, home=HOME, **kw):
    return app_release.newest(*args, logon=logon, home=home, **kw)


def back(*args, logon=mark, home=HOME, **kw):
    return app_release.back(*args, logon=logon, home=home, **kw)


class ReleaseCase(unittest.TestCase):
    """``self.base`` holds copies of commits 0 to 3 in that order; 4 and 5 are commits without a copy."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="E7REL1-", dir=os.environ["TEMP"])
        cls.addClassCleanup(tmp.cleanup)
        cls.top = Path(tmp.name).resolve()
        cls.repo = new_repo(cls.top / "repo")
        cls.commits = [commit(cls.repo, {"jarvis/a.py": b"a = %d\n" % n, "b.txt": b"b\n"}) for n in range(6)]
        cls.template = cls.top / "template"
        cls.template.mkdir()
        for one in cls.commits[:4]:
            make_copy(cls.repo, one, cls.template)
            mark(cls.template / one / "app")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="case-", dir=self.top)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.base = self.tmp / "store"
        shutil.copytree(self.template, self.base)
        self.file = self.tmp / "switch.json"

    def put(self, active, previous=None, held=None):
        ids = [None if one is None else self.commits[one] for one in (active, previous, held)]
        self.file.write_text(json.dumps({"schema": 1, "active": ids[0], "previous": ids[1], "held": ids[2]}))

    def state(self):
        state = app_switch.read(self.file)
        return tuple(None if one is None else self.commits.index(one)
                     for one in (state.active, state.previous, state.held))

    def newest(self, index, **kw):
        return newest(self.repo, self.base, self.file, self.commits[index], **{"wait": 0, **kw})

    def back(self, **kw):
        return back(self.base, self.file, **{"wait": 0, **kw})

    def tidy(self, **kw):
        return tidy(self.base, self.file, **{"wait": 0, **kw})

    def ready(self, index, **kw):
        return Ready(self.commits[index], self.app(index), **kw)

    def app(self, index):
        return self.base / self.commits[index] / "app"

    def damage(self, index):
        (self.app(index) / "b.txt").write_bytes(b"other\n")

    def listed(self):
        return [self.commits.index(copy.commit) for copy in list_copies(self.base)]

    def tree(self, top=None):
        """Every file below ``top`` with its bytes, the lock files apart."""
        top = top or self.tmp
        return {str(one.relative_to(top)): one.read_bytes() for one in top.rglob("*")
                if one.is_file() and one.suffix != ".lock"}

    def leftover(self, index):
        folder = self.base / f".old-{self.commits[index]}-00000000"
        shutil.copytree(self.base / self.commits[index], folder)
        return folder


class NewestTests(ReleaseCase):
    def test_neg_a_damaged_copy_never_becomes_active(self):
        self.put(0)
        cases = {
            "copy_changed_file": lambda: self.damage(3),
            "copy_extra_file": lambda: (self.app(3) / "new.py").write_bytes(b""),
            "copy_missing_file": lambda: ((self.app(3) / "new.py").unlink(), (self.app(3) / "b.txt").unlink()),
        }
        for why, harm in cases.items():
            with self.subTest(why):
                harm()
                self.assertEqual(self.newest(3), self.ready(0, kept_because=why))
                self.assertEqual(self.state(), (0, None, None))

    def test_neg_a_copy_that_cannot_be_made_leaves_the_last_good_version(self):
        self.put(1, 0)
        before = self.tree()
        for why, repo, one in (("copy_failed", self.repo, ABSENT), ("copy_failed", self.tmp, self.commits[4]),
                               ("bad_repo", None, self.commits[4]), ("bad_commit", self.repo, "main"),
                               ("bad_commit", self.repo, None), ("bad_commit", self.repo, [])):
            with self.subTest(why, commit=one):
                self.assertEqual(newest(repo, self.base, self.file, one, wait=0), self.ready(1, kept_because=why))
                self.assertEqual(self.tree(), before)

    def test_neg_a_bad_repo_is_refused_even_when_the_copy_exists(self):
        for repo in (None, 7, b"x", "", self.tmp / "missing", self.file, "a\0b", self.tmp,
                     str(self.base)):  # the last two are folders without git
            with self.subTest(repo=str(repo)[-20:]):
                self.file.unlink(missing_ok=True)
                self.assertEqual(newest(repo, self.base, self.file, self.commits[3], wait=0), Refused("bad_repo"))
                self.put(1, 0)
                self.assertEqual(newest(repo, self.base, self.file, self.commits[3], wait=0),
                                 self.ready(1, kept_because="bad_repo"))
                self.assertEqual(self.state(), (1, 0, None))

    def test_neg_without_a_last_good_version_the_failure_is_refused(self):
        self.assertEqual(newest(self.repo, self.base, self.file, ABSENT, wait=0), Refused("copy_failed"))
        self.damage(3)
        self.assertEqual(self.newest(3), Refused("copy_changed_file"))
        self.assertFalse(self.file.exists())

    def test_neg_a_damaged_active_version_is_not_handed_out(self):
        self.put(3, 2)
        self.damage(3)
        self.assertEqual(self.newest(3), Refused("active_changed_file"))
        self.assertEqual(newest(self.repo, self.base, self.file, ABSENT, wait=0), Refused("active_changed_file"))
        self.assertEqual(self.back(), self.ready(2))  # the way out

    def test_neg_a_broken_switch_file_is_refused_and_left(self):
        self.file.write_bytes(b"{")
        for result in (self.newest(4), self.back(), self.tidy(),
                       newest(self.repo, self.base, self.file, ABSENT, wait=0)):
            self.assertEqual(result, Refused("broken_state"))
        self.assertEqual(self.file.read_bytes(), b"{")
        self.assertEqual(self.listed(), [4, 3, 2, 1, 0])

    def test_a_missing_copy_is_made_and_becomes_active(self):
        self.put(3, 2)
        self.assertEqual(self.newest(4), self.ready(4))
        self.assertEqual((self.state(), self.listed()), ((4, 3, None), [4, 3, 2, 1, 0]))
        self.assertEqual((self.app(4) / "jarvis/a.py").read_bytes(), b"a = 4\n")
        before = self.tree()
        self.assertEqual(self.newest(4), self.ready(4))  # a second start changes nothing
        self.assertEqual(self.tree(), before)

    def test_the_very_first_start_makes_the_only_version(self):
        shutil.rmtree(self.base)
        self.base.mkdir()
        self.assertEqual(self.newest(5), self.ready(5))
        self.assertEqual((self.state(), self.listed()), ((5, None, None), [5]))

    def test_a_damaged_old_version_is_passed_over_as_the_way_back(self):
        self.put(3, 2)
        self.damage(3)
        self.assertEqual(self.newest(4), self.ready(4, passed_over="copy_changed_file"))
        self.assertEqual(self.state(), (4, 2, None))

    def test_the_result_says_how_to_start_the_copy(self):
        self.assertEqual(EXTRA, (app_home.MARKER,))
        self.put(3, 2)
        ready = self.newest(3)
        self.assertEqual(ready.extra, (app_home.MARKER,))
        child = [sys.executable, "-c", "import a"]
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PYTHON")}
        subprocess.run(child, cwd=ready.folder / "jarvis", env={**env, **dict(ready.env)}, check=True)
        mark(ready.folder)
        self.assertEqual(self.newest(3), ready)
        subprocess.run(child, cwd=ready.folder / "jarvis", env=env, check=True)
        self.assertEqual(self.newest(3), Refused("active_extra_file"))  # why the variable is needed

    def test_neg_a_write_that_dies_leaves_a_state_the_next_call_finishes(self):
        self.put(3, 2)
        with patch.object(app_switch, "_write", side_effect=OSError):
            self.assertEqual(self.newest(4), self.ready(3, kept_because="not_written"))
        self.assertEqual(self.state(), (3, 2, None))
        real = app_switch._write

        def write_then_raise(*args):
            real(*args)
            raise OSError
        with patch.object(app_switch, "_write", write_then_raise):
            self.assertEqual(self.newest(4), self.ready(4, kept_because="not_written"))
        self.assertEqual(self.state(), (4, 3, None))
        self.assertEqual(self.newest(4), self.ready(4))


class BackTests(ReleaseCase):
    def test_neg_no_previous_changes_nothing(self):
        for active in (None, 3):
            with self.subTest(active=active):
                if active is not None:
                    self.put(active)
                before = self.tree()
                self.assertEqual(self.back(), Refused("no_previous"))
                self.assertEqual(self.tree(), before)

    def test_neg_a_damaged_previous_version_changes_nothing(self):
        self.put(3, 2)
        self.damage(2)
        before = self.tree()
        self.assertEqual(self.back(), Refused("copy_changed_file"))
        self.assertEqual(self.tree(), before)

    def test_back_then_newest_stays_on_the_old_version(self):
        self.put(3, 2)
        self.assertEqual(self.back(), self.ready(2))
        self.assertEqual(self.newest(3), self.ready(2, kept_because="held"))
        self.assertEqual(self.newest(1), self.ready(2, kept_because="not_newer_than_held"))
        self.assertEqual(self.state(), (2, None, 3))
        self.assertEqual(self.back(), Refused("no_previous"))

    def test_a_newer_commit_opens_after_going_back(self):
        self.put(3, 2)
        self.back()
        self.assertEqual(self.newest(4), self.ready(4))
        self.assertEqual(self.state(), (4, 2, None))

    def test_neg_a_commit_beside_the_held_one_does_not_open(self):
        self.put(3, 2)
        self.back()
        tree = git(self.repo, "rev-parse", self.commits[5] + "^{tree}")
        beside = git(self.repo, "commit-tree", tree, "-p", self.commits[2], "-m", "x")
        result = newest(self.repo, self.base, self.file, beside, wait=0)
        self.assertEqual(result, self.ready(2, kept_because="not_newer_than_held"))
        self.assertEqual(self.state(), (2, None, 3))


class TidyTests(ReleaseCase):
    def tidied(self, removed=(), stuck=(), leftovers_removed=(), leftovers_stuck=()):
        return Tidied(*(tuple(self.commits[one] for one in part)
                        for part in (removed, stuck, leftovers_removed, leftovers_stuck)))

    def test_neg_a_damaged_copy_does_not_count_for_the_three(self):
        self.put(3)
        for index in (3, 2):
            (self.app(index) / "b.txt").unlink()
        self.assertEqual(self.tidy(), self.tidied())  # only 1 and 0 are whole
        self.assertEqual(self.listed(), [3, 2, 1, 0])
        self.newest(4)
        self.newest(5)
        self.assertEqual(self.state(), (5, 4, None))
        self.assertEqual(self.tidy(), self.tidied(removed=[0]))  # 5, 4 and 1 are the three
        self.assertEqual(self.listed(), [5, 4, 3, 2, 1])

    def test_neg_active_and_previous_are_never_deleted(self):
        self.put(0, 1)
        self.newest(0)
        with patch.object(app_release, "KEEP", 1):
            self.assertEqual(self.tidy(), self.tidied(removed=[2]))
        self.assertEqual(self.listed(), [3, 1, 0])

    def test_the_newest_three_whole_copies_stay(self):
        self.put(3)
        for index in (3, 0):  # a version that ran has the marker file, and it hinders neither count nor deletion
            (self.app(index) / app_home.MARKER).write_bytes(b"{}")
        self.assertEqual(self.tidy(), self.tidied(removed=[0]))
        self.assertEqual(self.listed(), [3, 2, 1])
        self.assertEqual(self.tidy(), self.tidied())

    def test_neg_nothing_outside_the_store_folder_is_deleted(self):
        self.put(3)
        self.leftover(0)
        for name in ("old-notes.txt", self.commits[4], f".old-{self.commits[4]}-00000000"):
            (self.tmp / name).mkdir()
            (self.tmp / name / "keep.txt").write_bytes(b"x")
        (self.base / "notes.txt").write_bytes(b"x")
        (self.base / f".half-{self.commits[4]}-00000000").mkdir()
        inside = [self.base / self.commits[0], *self.base.glob(".old-*")]
        gone = {str(one.relative_to(self.tmp)) for top in inside for one in top.rglob("*") if one.is_file()}
        before = self.tree()
        self.assertEqual(self.tidy(), self.tidied(removed=[0], leftovers_removed=[0]))
        self.assertEqual(self.tree(), {name: data for name, data in before.items() if name not in gone})
        self.assertEqual(before.keys() - self.tree().keys(), gone)

    def test_neg_a_leftover_name_that_is_a_link_is_not_followed(self):
        self.put(3)
        target = self.tmp / "target"
        shutil.copytree(self.base / self.commits[0], target)
        link = self.base / f".old-{self.commits[0]}-00000000"
        _winapi.CreateJunction(str(target), str(link))
        self.addCleanup(lambda: os.path.isjunction(link) and os.rmdir(link))
        before = self.tree(target)
        self.assertEqual(self.tidy(), self.tidied(removed=[0], leftovers_stuck=[0]))
        self.assertEqual(self.tree(target), before)

    def test_a_leftover_folder_is_reported_apart(self):
        self.put(3, 2)
        clean, foreign = self.leftover(3), self.leftover(2)
        (foreign / "app/data.db").write_bytes(b"x")
        self.assertEqual(self.tidy(), self.tidied(removed=[0], leftovers_removed=[3], leftovers_stuck=[2]))
        self.assertEqual((clean.exists(), foreign.exists()), (False, True))
        for index in (3, 2):
            (self.app(index) / app_home.MARKER).unlink()
            self.assertEqual(check_copy(self.base, self.commits[index]).commit, self.commits[index])

    def test_neg_a_copy_with_a_foreign_file_stays_whole_and_is_reported(self):
        self.put(3)
        (self.app(0) / "data.db").write_bytes(b"x")
        before = self.tree()
        self.assertEqual(self.tidy(), self.tidied(stuck=[0]))
        self.assertEqual(self.tree(), before)

    def test_a_deletion_that_is_cut_off_is_finished_by_the_next_call(self):
        self.put(3)
        with patch.object(app_store, "_clear", side_effect=OSError):
            self.assertEqual(self.tidy(), self.tidied(leftovers_stuck=[0]))
        self.assertEqual(self.listed(), [3, 2, 1])
        self.assertEqual(self.tidy(), self.tidied(leftovers_removed=[0]))
        self.assertEqual(list(self.base.glob(".old-*")), [])

    def test_neg_a_store_that_does_not_hold_the_active_version_is_left_alone(self):
        self.leftover(0)
        before = self.tree()
        self.assertEqual(self.tidy(), Refused("active_unknown"))  # no switch file
        self.assertEqual(self.tree(), before)
        self.put(4, 3)
        before = self.tree()
        self.assertEqual(self.tidy(), Refused("active_unknown"))
        self.assertEqual(self.tree(), before)

    def test_tidy_refuses_a_shared_switch(self):
        """Another store made the previous version, and its switch file is this one."""
        self.newest(4)
        self.put(4, 2)
        other = self.tmp / "other"
        shutil.copytree(self.base, other)
        shutil.rmtree(other / self.commits[2])
        self.assertGreater(len(list_copies(other)), app_store.KEEP)
        before = self.tree()
        self.assertEqual(tidy(other, self.file, wait=0), Refused("previous_unknown"))
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.tidy(), self.tidied(removed=[1, 0]))  # the store that holds both

    def test_a_held_back_version_without_a_copy_does_not_stop_tidy(self):
        self.put(3, None, 5)
        self.assertEqual(self.tidy(), self.tidied(removed=[0]))

    def test_neg_a_list_that_fails_under_the_lock_deletes_nothing(self):
        self.put(3)
        answers = [list_copies(self.base), app_store.StoreRefused("unreadable")]
        with patch.object(app_release, "list_copies", side_effect=answers):
            self.assertEqual(self.tidy(), Refused("unreadable"))
        self.assertEqual(self.listed(), [3, 2, 1, 0])


class HomeTests(ReleaseCase):
    """E7CTL1FIX: a folder is Ready only when its mark names the home that was asked for."""

    def unmark(self, *indices):
        for index in indices:
            (self.app(index) / app_home.MARKER).unlink()

    def test_neg_a_folder_marked_for_another_home_is_never_ready(self):
        self.unmark(0, 3)
        other = self.tmp.resolve() / "another"
        other.mkdir()
        for why, said in (("not_marked", None), ("locked", Refused("locked"))):
            def step(folder, said=said):
                app_home.write(folder, home=other)  # refused for 1, which is marked for HOME
                return said
            with self.subTest(why):
                self.put(1, 0)
                got = self.newest(3, logon=step)
                self.assertEqual((got.folder, got.kept_because), (self.app(1), why))
                self.assertEqual(self.state(), (1, 0, None))
                self.assertEqual(self.back(logon=step), Refused(why))
                self.assertEqual(self.state(), (1, 0, None))
                self.assertEqual(Path(app_home.find(self.app(3)).path), other)
                self.put(0)  # the last good one is not of this home either
                self.assertIsInstance(self.newest(3, logon=step), Refused)

    def test_neg_a_folder_without_a_mark_is_never_ready(self):
        self.unmark(0, 3)
        self.put(1, 0)
        got = self.newest(3, logon=lambda _folder: None)
        self.assertEqual((got.folder, got.kept_because), (self.app(1), "not_marked"))
        self.assertEqual(self.back(logon=lambda _folder: None), Refused("not_marked"))
        # without a mark a folder counts as its own home: asked for by that name it is no copy of it either
        self.assertEqual(self.back(logon=lambda _folder: None, home=self.app(0).resolve()), Refused("not_marked"))
        self.assertEqual(self.state(), (1, 0, None))

    def test_neg_odd_homes_are_refused(self):
        self.put(1, 0)
        for home in (None, 7, b"x", "", [], "a\0b"):
            with self.subTest(home):
                self.assertIsInstance(self.newest(3, home=home), Refused)
                self.assertIsInstance(self.back(home=home), Refused)
        self.assertEqual(self.state(), (1, 0, None))


class RestoreTests(ReleaseCase):
    def restore(self, state, **kw):
        return app_release.restore(self.base, self.file, state, **{"wait": 0, **kw})

    def test_a_state_is_put_back_and_an_empty_one_removes_the_file(self):
        self.put(3, None, None)
        before = app_switch.State(self.commits[1], self.commits[0])
        self.assertIsNone(self.restore(before))
        self.assertEqual(app_switch.read(self.file), before)
        for _ in range(2):  # the second time there is no file any more
            self.assertIsNone(self.restore(app_switch.State()))
            self.assertFalse(self.file.exists())

    def test_neg_a_state_that_no_later_read_takes_is_never_written(self):
        self.put(1, 0)
        before, (a, b, c) = self.file.read_bytes(), self.commits[:3]
        for odd in ((5,), ("x",), (a, a), (a, b, c), (None, b), (None, None, b), (a.upper(),)):
            with self.subTest(odd):
                self.assertEqual(self.restore(app_switch.State(*odd)), Refused("bad_state"))
                self.assertEqual(self.file.read_bytes(), before)

    def test_neg_refusals_leave_the_file_alone(self):
        self.put(1, 0)
        before = self.file.read_bytes()
        state = app_switch.State(self.commits[3])
        for why, got in (("bad_wait", self.restore(state, wait=-1)), ("failed", self.restore(None)),
                         ("bad_path", app_release.restore(self.base, None, state, wait=0)),
                         ("base_missing", app_release.restore(self.tmp / "gone", self.file, state, wait=0))):
            with self.subTest(why):
                self.assertEqual(got, Refused(why))
        with _locked(self.base / ".app_release") as mine:
            self.assertTrue(mine)
            self.assertEqual(self.restore(state), Refused("busy"))
        self.assertEqual(self.file.read_bytes(), before)


class CommandTests(ReleaseCase):
    """The lock of a whole command: the same kind as the one of the store, in a file of its own."""

    def enter(self, folder=None, **kw):
        with app_release.command(self.tmp if folder is None else folder, **{"wait": 0, **kw}) as refused:
            return refused

    def test_neg_a_second_one_waits_and_then_says_busy(self):
        now = [0.0]
        with app_release.command(self.tmp, wait=0) as first:
            self.assertIsNone(first)
            self.assertEqual(self.enter(wait=3, clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)),
                             Refused("busy"))
            self.assertGreaterEqual(now[0], 3)
            self.assertEqual(self.newest(3), self.ready(3))  # the store is not locked by it
        self.assertIsNone(self.enter())

    def test_neg_an_error_inside_goes_on_and_frees_the_lock(self):
        with self.assertRaisesRegex(ValueError, "mine"), app_release.command(self.tmp, wait=0):
            raise ValueError("mine")
        self.assertIsNone(self.enter())

    def test_neg_bad_input_is_a_refusal(self):
        self.put(1)
        for why, folder, wait in (("bad_wait", self.tmp, -1), ("bad_wait", self.tmp, float("nan")),
                                  ("bad_wait", self.tmp, "1"), ("bad_base", None, 0), ("failed", self.tmp / "gone", 0),
                                  ("base_missing", self.file, 0)):
            with self.subTest(why, folder=folder), app_release.command(folder, wait=wait) as refused:
                self.assertEqual(refused, Refused(why))
        self.assertFalse((self.tmp / "gone").exists())

    def test_neg_a_linked_lock_file_is_never_followed(self):
        target = self.tmp / "target"
        target.mkdir()
        _winapi.CreateJunction(str(target), str(self.tmp / "command.lock"))
        self.assertEqual(self.enter(), Refused("lock_linked"))
        self.assertEqual(list(target.iterdir()), [])


class LockTests(ReleaseCase):
    def actions(self):
        return {"newest": lambda **kw: self.newest(4, **kw), "back": self.back, "tidy": self.tidy}

    def test_neg_two_starts_at_once_make_one_copy(self):
        """The first start stays inside ``make_copy`` until the second one has found the lock taken."""
        self.put(3, 2)
        waiting, done, inside, most, made, results = threading.Event(), threading.Event(), [], [], [], []

        def slow(*args):
            inside.append(1)
            most.append(len(inside))
            if len(most) == 1:
                waiting.wait(60)
            else:
                waiting.set()
            made.append(make_copy(*args))
            inside.pop()
            return made[-1]

        def sleep(_seconds):
            waiting.set()
            done.wait(60)

        def start():
            results.append(self.newest(4, wait=1, clock=lambda: 0.0, sleep=sleep))
            done.set()
        with patch.object(app_release, "make_copy", slow), \
                patch.object(app_switch, "_write", wraps=app_switch._write) as write:
            threads = [threading.Thread(target=start) for _ in range(2)]
            for one in threads:
                one.start()
            for one in threads:
                one.join(120)
        self.assertEqual(results, [self.ready(4)] * 2)
        self.assertEqual(most, [1, 1])  # never both inside
        self.assertEqual([type(one).__name__ for one in made], ["AppCopy", "StoreRefused"])
        self.assertEqual(write.call_count, 1)
        self.assertEqual((self.state(), self.listed()), ((4, 3, None), [4, 3, 2, 1, 0]))

    def test_standing_clock_ends_the_wait(self):
        self.put(3, 2)
        before = self.tree()
        for name, action in self.actions().items():
            with self.subTest(name), _locked(self.base / ".app_release") as mine:
                self.assertTrue(mine)
                naps = []

                def sleep(seconds):
                    naps.append(seconds)
                    if len(naps) > 100:  # so that this test ends too
                        raise AssertionError("no end")
                self.assertEqual(action(wait=1, clock=lambda: 0.0, sleep=sleep), Refused("busy"))
                self.assertTrue(1 <= sum(naps) <= 1.5, naps)
        self.assertEqual(self.tree(), before)

    def test_neg_a_held_lock_refuses_each_action_after_the_wait(self):
        self.put(3, 2)
        before = self.tree()
        for name, action in self.actions().items():
            with self.subTest(name), _locked(self.base / ".app_release") as mine:
                self.assertTrue(mine)
                now, naps = [100.0], []

                def sleep(seconds):
                    naps.append(seconds)
                    now[0] += seconds
                self.assertEqual(action(wait=1, clock=lambda: now[0], sleep=sleep), Refused("busy"))
                self.assertTrue(1 <= sum(naps) <= 1.5, naps)
                naps.clear()
                self.assertEqual(action(wait=0, clock=lambda: now[0], sleep=sleep), Refused("busy"))
                self.assertEqual(naps, [])
        self.assertEqual(self.tree(), before)

    def test_the_lock_is_free_again_after_every_action(self):
        self.put(3, 2)
        for name, action in self.actions().items():
            action()
            with self.subTest(name), _locked(self.base / ".app_release") as mine:
                self.assertTrue(mine)

    def test_neg_a_bad_wait_is_refused(self):
        self.put(3, 2)
        before = self.tree()
        for wait in (-1, True, None, "1", float("nan"), float("inf"), app_release.MAX_WAIT + 1):
            for name, action in self.actions().items():
                with self.subTest(name, wait=wait):
                    self.assertEqual(action(wait=wait), Refused("bad_wait"))
        self.assertEqual(self.tree(), before)

    def test_neg_a_bad_store_folder_is_refused_and_not_made(self):
        self.put(3, 2)
        missing = self.tmp / "missing"
        for base, why in ((missing, "base_missing"), ("store", "bad_base"), (None, "bad_base"), (7, "bad_base"),
                          (self.base / ".." / "store", "bad_base"), (self.file, "base_missing")):
            for name, action in {"newest": lambda: newest(self.repo, base, self.file, self.commits[4], wait=0),
                                 "back": lambda: back(base, self.file, wait=0),
                                 "tidy": lambda: tidy(base, self.file, wait=0)}.items():
                with self.subTest(name, base=base):
                    self.assertEqual(action(), Refused(why))
        self.assertFalse(missing.exists())
        self.assertEqual(self.state(), (3, 2, None))

    def test_neg_a_bad_switch_file_path_is_refused(self):
        for file, why in ((None, "bad_path"), (7, "bad_path"), ("switch.json", "bad_path"),
                          (self.tmp / "missing" / "switch.json", "no_folder")):
            for name, action in {"newest": lambda: newest(self.repo, self.base, file, self.commits[3], wait=0),
                                 "back": lambda: back(self.base, file, wait=0),
                                 "tidy": lambda: tidy(self.base, file, wait=0)}.items():
                with self.subTest(name, file=file):
                    self.assertEqual(action(), Refused(why))
        for file in (None, 7):  # refused before any copy is made
            self.assertEqual(newest(self.repo, self.base, file, self.commits[4], wait=0), Refused("bad_path"))
        self.assertEqual(self.listed(), [3, 2, 1, 0])

    def on_file(self, file):
        """Each action on ``file``; commit 4 has no copy, so ``newest`` would have to make one."""
        return {"newest": lambda: newest(self.repo, self.base, file, self.commits[4], wait=0),
                "back": lambda: back(self.base, file, wait=0), "tidy": lambda: tidy(self.base, file, wait=0)}

    def everything(self):
        """Every name below the case folder, lock files included."""
        return sorted(str(one.relative_to(self.tmp)) for one in self.tmp.rglob("*"))

    def refused_in_store(self, file, why="file_in_store"):
        names, files = self.everything(), self.tree()
        for name, action in self.on_file(file).items():
            with self.subTest(name, file=str(file)[-60:]):
                self.assertEqual(action(), Refused(why))
                self.assertEqual(self.everything(), names)  # no lock file either
                self.assertEqual(self.tree(), files)

    def test_neg_a_switch_file_inside_a_copy_is_refused_and_kept(self):
        """The marker name counts as ours, so ``tidy`` would delete this very file with copy 0."""
        self.put(3, 2)
        inside = self.app(0) / app_home.MARKER
        shutil.copyfile(self.file, inside)
        self.refused_in_store(inside)
        self.assertTrue(inside.is_file())

    def test_neg_a_switch_file_in_any_folder_of_the_store_is_refused(self):
        half = self.base / f".half-{self.commits[4]}-00000000"
        half.mkdir()
        (self.base / "notes").mkdir()
        for folder in (self.base / self.commits[3], self.app(3), self.app(3) / "jarvis", self.leftover(0) / "app",
                       half, self.base / "notes"):
            self.refused_in_store(folder / "switch.json")
        for folder in (self.base / "missing", self.base / self.commits[4] / "app"):
            self.refused_in_store(folder / "switch.json", "no_folder")

    def test_neg_another_spelling_of_a_path_in_the_store_is_refused(self):
        inside = self.app(3) / "switch.json"
        link = self.tmp / "link"
        _winapi.CreateJunction(str(self.app(3)), str(link))
        self.addCleanup(os.rmdir, link)
        outside, way_out = self.tmp / "outside", self.base / "way_out"  # written below the store, found outside it
        outside.mkdir()
        _winapi.CreateJunction(str(outside), str(way_out))
        self.addCleanup(os.rmdir, way_out)
        for file, why in ((str(inside), "file_in_store"), (str(inside).upper(), "file_in_store"),
                          (str(inside).replace("\\", "/"), "file_in_store"), (link / "switch.json", "link"),
                          (self.tmp / "x" / ".." / inside.relative_to(self.tmp), "link"),
                          (way_out / "switch.json", "link"), (f"\\\\?\\{inside}", "bad_path"),
                          (f"\\\\localhost\\c$\\{str(inside)[3:]}", "bad_path"), (f"{inside}:x", "bad_path")):
            self.refused_in_store(file, why)

    def test_a_switch_file_beside_the_copies_or_the_store_works(self):
        beside = self.tmp / "store2"  # the name only starts like the store
        beside.mkdir()
        for file in (self.base / "switch.json", beside / "switch.json"):
            with self.subTest(file.parent.name):
                self.file = file
                self.put(3, 2)
                self.assertEqual(self.newest(3), self.ready(3))
                self.assertEqual(self.back(), self.ready(2))
                self.assertIsInstance(self.tidy(), Tidied)
                self.assertEqual(self.state(), (2, None, 3))

    def test_neg_a_linked_lock_name_is_refused(self):
        self.put(3, 2)
        target, lock = self.tmp / "target", self.base / ".app_release.lock"
        target.mkdir()
        _winapi.CreateJunction(str(target), str(lock))
        for name, action in self.actions().items():
            with self.subTest(name, link="junction"):
                self.assertEqual(action(), Refused("lock_linked"))
        os.rmdir(lock)
        try:
            os.symlink(self.tmp / "made.txt", lock)
        except OSError:
            return  # this account may not make one; the junction above has shown the same check
        for name, action in self.actions().items():
            with self.subTest(name, link="symlink"):
                self.assertEqual(action(), Refused("lock_linked"))
        self.assertFalse((self.tmp / "made.txt").exists())
        self.assertEqual(self.state(), (3, 2, None))

    def test_neg_a_store_removed_during_the_wait_is_not_made_again(self):
        self.put(3, 2)
        moved = self.tmp / "moved"
        for name, action in self.actions().items():
            with self.subTest(name):
                answers = [False]

                def taken(path):
                    return contextlib.nullcontext(answers.pop()) if answers else _locked(path)
                with patch.object(app_release, "_locked", taken):
                    result = action(wait=1, clock=lambda: 0.0, sleep=lambda _: self.base.rename(moved))
                self.assertEqual(result, Refused("base_missing"))
                self.assertFalse(self.base.exists())
                moved.rename(self.base)

    def test_neg_another_folder_in_place_of_the_store_is_refused_under_the_lock(self):
        self.put(3, 2)
        moved, other = self.tmp / "moved", self.tmp / "other"
        other.mkdir()

        def remade():
            """Nothing to do: the lock helper makes the missing folder itself."""

        def junction():
            _winapi.CreateJunction(str(other), str(self.base))
        for swap in (remade, junction):
            for name, action in self.actions().items():
                with self.subTest(name, swap=swap.__name__):
                    def taken(path):  # after the last check of the folder, before the lock
                        self.base.rename(moved)
                        swap()
                        return _locked(path)
                    with patch.object(app_release, "_locked", taken):
                        result = action()
                    self.assertEqual(result, Refused("base_changed"))
                    self.assertEqual(os.listdir(self.base), [".app_release.lock"])  # no copy, nothing else
                    (self.base / ".app_release.lock").unlink()
                    os.rmdir(self.base)  # the junction only, not its target
                    moved.rename(self.base)
                    self.assertEqual((self.state(), self.listed()), ((3, 2, None), [3, 2, 1, 0]))

    def test_neg_a_clock_without_a_finite_answer_is_refused(self):
        self.put(3, 2)
        before = self.tree()
        for bad in (float("nan"), float("inf"), float("-inf")):
            for first in ([], [0.0]):  # at the start, and only during the wait
                for name, action in self.actions().items():
                    with self.subTest(name, bad=bad, first=first), _locked(self.base / ".app_release"):
                        answers = [*first, bad]
                        result = action(wait=1, clock=lambda: answers.pop(0), sleep=self.fail)
                        self.assertEqual(result, Refused("bad_clock"))
        self.assertEqual(self.tree(), before)

    def test_neg_no_failure_is_raised(self):
        self.put(3, 2)
        before = self.tree()
        for name, action in self.actions().items():
            with self.subTest(name), patch.object(app_release, "_checker", side_effect=RuntimeError("C:\\secret")):
                self.assertEqual(action(), Refused("failed"))
        self.assertEqual(self.tree(), before)

    def test_nothing_more_is_loaded_than_the_two_modules_need(self):
        code = ("import sys, jarvis.app_store, jarvis.app_switch\nold = set(sys.modules)\nimport jarvis.app_release\n"
                "print(sorted(one for one in set(sys.modules) - old if one.startswith('jarvis')))")
        root = Path(app_release.__file__).parents[1]
        done = subprocess.run([sys.executable, "-B", "-c", code], cwd=root, capture_output=True, text=True, check=True)
        self.assertEqual(done.stdout.strip(), "['jarvis.app_release']")


if __name__ == "__main__":
    unittest.main()
