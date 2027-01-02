"""E7STORE1: code copies of commits. Real git and real folders below TEMP; nothing else is opened."""
import _winapi
import ctypes
import json
import msvcrt
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, Mock, mock_open, patch

from jarvis import app_home, app_release, app_store
from jarvis.app_store import AppCopy, Pruned, StoreRefused, check_copy, list_copies, make_copy, prune

ABSENT = "f" * 40


def git(repo, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="t",
               GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run([shutil.which("git"), "-C", str(repo), *args], env=env,
                          capture_output=True, check=True).stdout.decode().strip()


def commit(repo, files):
    for name, data in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
    git(repo, "add", "-A", "-f")
    git(repo, "commit", "-q", "-m", "x")
    return git(repo, "rev-parse", "HEAD")


def new_repo(folder):
    folder.mkdir()
    git(folder, "init", "-q")
    return folder


class StoreCase(unittest.TestCase):
    """``self.base`` holds real copies of commits 0, 1, 2 and 3, made in that order."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="E7STORE1-", dir=os.environ["TEMP"])
        cls.addClassCleanup(tmp.cleanup)
        cls.top = Path(tmp.name).resolve()
        cls.repo = new_repo(cls.top / "repo")
        first = {"jarvis/a.py": b"a = 1\n", "dev/talk/words.json": b"{}\n", "crlf.txt": b"a\r\nb\n",
                 ".gitattributes": b"*.txt text eol=crlf\nhidden.md export-ignore\n", "hidden.md": b"kept\n",
                 "docs/\u00e7al\u0131\u015f.md": "\u011f\n".encode()}
        cls.commits = [commit(cls.repo, first)]
        cls.commits += [commit(cls.repo, {"jarvis/a.py": b"a = %d\n" % n}) for n in (2, 3, 4)]
        cls.template = cls.top / "template"
        cls.template.mkdir()
        cls.made = [make_copy(cls.repo, one, cls.template) for one in cls.commits]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="case-", dir=self.top)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.base = self.tmp / "base"
        shutil.copytree(self.template, self.base)

    def listed(self):
        """Indexes of the listed copies, newest first."""
        return [self.commits.index(copy.commit) for copy in list_copies(self.base)]

    def app(self, index):
        return self.base / self.commits[index] / "app"

    def manifest(self, index):
        return self.base / self.commits[index] / "manifest.json"

    def fresh(self):
        self.base = Path(tempfile.mkdtemp(dir=self.tmp)) / "base"
        shutil.copytree(self.template, self.base)

    def prune(self, active, previous=None, **kw):
        return prune(self.base, active=self.commits[active],
                     previous=None if previous is None else self.commits[previous], **kw)

    def refused(self, reason, result):
        self.assertEqual(result, StoreRefused(reason))

    def junction(self, link, target):
        _winapi.CreateJunction(str(target), str(link))
        self.addCleanup(lambda: os.path.isjunction(link) and os.rmdir(link))


class PruneTests(StoreCase):
    def test_neg_active_and_previous_are_never_deleted(self):
        self.assertEqual(self.prune(0, 1), Pruned((self.commits[2],), ()))
        self.assertEqual(self.listed(), [3, 1, 0])

    def test_neg_active_and_previous_stay_when_they_are_the_two_oldest_of_many(self):
        with patch.object(app_store, "KEEP", 1):
            self.assertEqual(self.prune(1, 0).removed, (self.commits[2], self.commits[3]))
        self.assertEqual(self.listed(), [1, 0])

    def test_active_old_copy_not_reported_removed(self):
        rest = [self.base / f".old-{self.commits[index]}-00000000" for index in (3, 2, 0)]
        for folder, index in zip(rest, (3, 2, 0)):  # an earlier prune was cut off, then the commit was copied again
            shutil.copytree(self.base / self.commits[index], folder)
        self.assertEqual(self.prune(3, 2), Pruned((self.commits[0],), ()))  # once, when its live copy went too
        self.assertFalse(any(folder.exists() for folder in rest))
        self.assertEqual(self.listed(), [3, 2, 1])
        for index in (3, 2):
            self.assertEqual(check_copy(self.base, self.commits[index]).commit, self.commits[index])

    def test_two_leftovers_of_one_commit_are_named_once(self):
        lone = self.commits[0]
        for tail in ("00000000", "11111111"):  # two deletions of the same commit were cut off
            shutil.copytree(self.base / lone, self.base / f".old-{lone}-{tail}")
        for tail in ("22222222", "33333333"):  # and two leftovers that hold a file of somebody else
            rest = self.base / f".old-{self.commits[1]}-{tail}"
            shutil.copytree(self.base / self.commits[1], rest)
            (rest / "app" / "mine.txt").write_text("x")
        shutil.rmtree(self.base / lone)
        self.assertEqual(self.prune(3, 2), Pruned((lone,), (self.commits[1],)))
        self.assertEqual(self.listed(), [3, 2, 1])

    def test_neg_copy_that_cannot_be_looked_up_is_not_called_removed(self):
        lone = self.commits[0]
        shutil.copytree(self.base / lone, self.base / f".old-{lone}-00000000")
        with patch.object(app_store, "KEEP", 4), patch.object(app_store.os, "lstat", self.blind(lone)):
            result = self.prune(3, 2)
        self.assertEqual(result, Pruned((), (lone,)))
        self.assertTrue((self.app(0) / "jarvis/a.py").is_file())

    def blind(self, commit):
        """An lstat that is refused for the live copy once its leftover is gone."""
        real, rest = os.lstat, self.base / f".old-{commit}-00000000"

        def look(path, *args, **kwargs):
            if path == self.base / commit and not rest.exists():
                raise PermissionError(13, "denied")
            return real(path, *args, **kwargs)
        return look

    def test_neg_folder_without_our_valid_manifest_is_never_deleted(self):
        good = json.loads(self.manifest(0).read_text("utf-8"))
        name = next(iter(good["files"]))
        bad = {
            "none": None, "empty": "", "text": "not json", "list": "[]", "deep": "[" * 200_000,
            "bytes": b"\xff\xfe", "field missing": {k: v for k, v in good.items() if k != "files"},
            "field more": {**good, "x": 1}, "schema": {**good, "schema": 2}, "schema bool": {**good, "schema": True},
            "other commit": {**good, "commit": self.commits[1]}, "order bool": {**good, "order": True},
            "order text": {**good, "order": "1"}, "order zero": {**good, "order": 0},
            "files list": {**good, "files": []}, "hash number": {**good, "files": {name: 1}},
            "hash short": {**good, "files": {name: "ab"}},
            "key twice": json.dumps(good)[:-1] + ', "order": 9}',
            "file twice": json.dumps(good).replace('"files": {', '"files": {' + json.dumps(name) + ': "' + "0" * 64 + '", '),
            "name outside": {**good, "files": {**good["files"], "../outside": "0" * 64}},
        }
        for case, value in bad.items():
            with self.subTest(case):
                self.manifest(0).unlink(missing_ok=True)
                if value is not None:
                    data = json.dumps(value) if isinstance(value, dict) else value
                    self.manifest(0).write_bytes(data if isinstance(data, bytes) else data.encode())
                with patch.object(app_store, "KEEP", 0):
                    self.assertNotIn(self.commits[0], self.prune(3, 2).removed)
                self.assertTrue((self.app(0) / "jarvis/a.py").is_file())
                self.assertNotIn(0, self.listed())
                self.refused("bad_list", check_copy(self.base, self.commits[0]))

    def test_neg_oversized_manifest_is_not_ours(self):
        with open(self.manifest(0), "r+b") as handle:  # sparse: JSON may end in spaces, not in NULs
            handle.truncate(app_store._MAX_LIST + 1)
        with patch.object(app_store.json, "loads", side_effect=AssertionError("parsed")):
            self.refused("bad_list", check_copy(self.base, self.commits[0]))
        opened = mock_open(read_data=b"x")
        with open(self.manifest(0), "rb") as manifest:
            opened().fileno.return_value = manifest.fileno()  # the file that was looked at
            with patch.object(app_store, "open", opened, create=True):
                self.refused("bad_list", check_copy(self.base, self.commits[0]))
        opened().read.assert_called_once_with(app_store._MAX_LIST + 1)  # never the whole file

    def test_neg_manifest_exchanged_before_it_is_opened_is_not_ours(self):
        other, real = self.tmp / "other.json", open
        other.write_bytes(self.manifest(0).read_bytes())

        def exchanged(path, *args, **kw):
            return real(other if Path(path) == self.manifest(0) else path, *args, **kw)
        with patch.object(app_store, "open", exchanged, create=True):
            self.refused("bad_list", check_copy(self.base, self.commits[0]))
        self.assertIsInstance(check_copy(self.base, self.commits[0]), AppCopy)

    def test_neg_foreign_folders_and_files_in_the_base_stay(self):
        shutil.copytree(self.base / self.commits[0], self.base / "my-backup")
        own = self.base / "my-backup" / "manifest.json"  # valid, but its name is not a commit
        own.write_text(own.read_text("utf-8").replace(self.commits[0], "my-backup"), "utf-8")
        self.assertEqual(self.listed(), [3, 2, 1, 0])
        (self.base / ABSENT).mkdir()
        (self.base / "note.txt").write_text("x")
        self.prune(3, 2)
        for name in ("my-backup/app/jarvis/a.py", ABSENT, "note.txt"):
            self.assertTrue((self.base / name).exists(), name)

    def test_neg_copy_with_a_foreign_file_is_kept_and_reported(self):
        for place in ("app/data/user.db", "app/jarvis/__pycache__/notes.txt", "app/loose.pyc", "beside.txt"):
            with self.subTest(place):
                self.fresh()
                foreign = self.base / self.commits[0] / place
                foreign.parent.mkdir(exist_ok=True)
                foreign.write_bytes(b"operator")
                self.assertEqual(self.prune(3, 2), Pruned((), (self.commits[0],)))
                self.assertEqual(foreign.read_bytes(), b"operator")
                self.assertEqual(self.listed(), [3, 2, 1, 0])

    def test_neg_unknown_active_deletes_nothing(self):
        for active in (ABSENT, "", None, self.commits[3].upper(), "../x"):
            with self.subTest(active=active):
                reason = "active_unknown" if active == ABSENT else "bad_commit"
                self.refused(reason, prune(self.base, active=active, previous=None))
        self.refused("bad_commit", prune(self.base, active=self.commits[3], previous="HEAD"))
        self.refused("bad_extra", self.prune(3, extra="marker"))
        self.assertEqual(self.listed(), [3, 2, 1, 0])

    def test_neg_copy_with_an_open_file_stays_whole(self):
        with open(self.app(0) / "jarvis/a.py", "rb"):
            self.assertEqual(self.prune(3, 2), Pruned((), (self.commits[0],)))
        self.assertIsInstance(check_copy(self.base, self.commits[0]), AppCopy)

    def test_neg_fewer_copies_than_the_limit_all_stay(self):
        with patch.object(app_store, "KEEP", 5):
            self.assertEqual(self.prune(3), Pruned((), ()))
        self.assertEqual(self.listed(), [3, 2, 1, 0])

    def test_fourth_copy_removes_only_the_oldest(self):
        self.assertEqual(self.prune(3, 2), Pruned((self.commits[0],), ()))
        self.assertEqual(self.listed(), [3, 2, 1])
        self.assertEqual(sorted(os.listdir(self.base)), sorted(self.commits[1:]))
        self.assertEqual(self.prune(3, 2), Pruned((), ()))
        self.assertEqual(self.listed(), [3, 2, 1])

    def test_copy_that_ran_and_holds_the_marker_can_go(self):
        cache = self.app(0) / "jarvis/__pycache__"
        cache.mkdir()
        (cache / "a.cpython-313.pyc").write_bytes(b"x")
        (self.app(0) / "marker.json").write_bytes(b"{}")
        self.assertEqual(self.prune(3, 2).stuck, (self.commits[0],))
        self.assertEqual(self.prune(3, 2, extra=("marker.json",)).removed, (self.commits[0],))

    def test_cut_off_deletion_is_not_listed_and_the_next_call_finishes_it(self):
        for step in ("_clear", "os.unlink", "os.rmdir"):
            with self.subTest(step):
                # A new base per round: a removed folder can stay for a moment.
                self.base = Path(tempfile.mkdtemp(dir=self.tmp)) / "base"  # covered by test_neg_cut_off_deletion_rounds_never_share_a_base
                shutil.copytree(self.template, self.base)
                with patch(f"jarvis.app_store.{step}", side_effect=OSError("cut")):
                    self.assertEqual(self.prune(3, 2), Pruned((), (self.commits[0],)))
                self.assertEqual(self.listed(), [3, 2, 1])
                self.assertEqual(self.prune(3, 2), Pruned((self.commits[0],), ()))
                self.assertEqual(sorted(os.listdir(self.base)), sorted(self.commits[1:]))

    def half(self, index=0, whole=True):
        """What a make_copy that was cut off leaves: the files with their list, or before that with only their names."""
        folder = self.base / f".half-{self.commits[index]}-00000000"
        shutil.copytree(self.base / self.commits[index], folder)
        if not whole:
            names = sorted(json.loads((folder / "manifest.json").read_bytes())["files"])
            (folder / "names.json").write_text(json.dumps(names), encoding="utf-8")
            (folder / "manifest.json").unlink()
        return folder

    def kept(self, half, active=3, previous=2):
        """``prune`` leaves this rest of commit 3 as it is and reports it."""
        before = {path: path.read_bytes() for path in half.rglob("*") if path.is_file()}
        self.assertEqual(self.prune(active, previous).stuck, (self.commits[3],))
        self.assertEqual({path: path.read_bytes() for path in half.rglob("*") if path.is_file()}, before)

    def test_hand_added_file_in_half_copy_is_kept(self):
        for whole in (True, False):
            for place in ("app/notes.txt", "app/jarvis/mine.py", "app/new/deep/mine.txt"):
                with self.subTest(place, whole=whole):
                    self.base = Path(tempfile.mkdtemp(dir=self.tmp)) / "base"
                    shutil.copytree(self.template, self.base)
                    mine = self.half(3, whole) / place
                    mine.parent.mkdir(parents=True, exist_ok=True)
                    mine.write_bytes(b"operator")
                    self.kept(self.base / f".half-{self.commits[3]}-00000000")
                    mine.unlink()  # without it and its own folders the same rest goes
                    if "/new/" in place:
                        shutil.rmtree(mine.parents[1])
                    self.assertEqual(self.prune(3, 2).stuck, ())
                    self.assertEqual(list(self.base.glob(".half-*")), [])

    def test_neg_half_copy_whose_files_no_list_names_is_kept(self):
        half = self.half(3, whole=False)
        names = half / "names.json"
        for body in (b"", b"[", b"{}", b"null", b'"crlf.txt"', b"[1, [], null]", b"\xff", b"[" * 200_000):
            with self.subTest(body[:10]):
                names.write_bytes(body)
                self.kept(half)
        names.unlink()
        self.kept(half)
        (half / "manifest.json").write_bytes(b"{")
        self.kept(half)

    def test_neg_list_that_somebody_put_into_a_half_copy_is_kept(self):
        other = (self.base / self.commits[1] / "manifest.json").read_bytes()
        good = (self.base / self.commits[3] / "manifest.json").read_bytes()
        text, zeros, rows = b"my own notes\n", bytes(40), b'["app/a.py"'
        for case, start, lists in (
            ("both", "empty", {"manifest.json": text, "names.json": text}),
            ("manifest", "empty", {"manifest.json": text}), ("names", "empty", {"names.json": text}),
            ("both with an empty app", "app", {"manifest.json": text, "names.json": text}),
            ("names with an empty app", "app", {"names.json": text}),
            ("JSON that is no list of names", "empty", {"names.json": b'{"mine": 1}'}),
            ("cut JSON", "empty", {"names.json": rows}),
            ("an empty manifest", "empty", {"manifest.json": b""}),
            ("zeros and then text", "empty", {"names.json": zeros + text}),
            ("another commit's manifest", "empty", {"manifest.json": other}),
            ("text beside good names", "names", {"manifest.json": text}),
            ("another commit's manifest beside good names", "names", {"manifest.json": other}),
            ("text after zeros beside good names", "names", {"manifest.json": zeros + text}),
            ("JSON beside good names", "names", {"manifest.json": b'{"mine": 1}'}),
            ("text beside a good manifest", "half", {"names.json": text}),
            ("empty names beside a good manifest", "half", {"names.json": b""}),
            ("a list of notes", "empty", {"names.json": b'["Call Anna: 5pm", "What is this?"]'}),
            ("a list of notes with an empty app", "app", {"names.json": b'["Call Anna: 5pm"]'}),
            ("a path outside", "empty", {"names.json": b'["../a.py"]'}),
            ("a private path", "empty", {"names.json": b'["data/a.txt"]'}),
            ("an empty name", "empty", {"names.json": b'["", "a.py"]'}),
            ("names on lines of their own", "empty", {"names.json": b'[\n "a.py"\n]'}),
            ("names in another order", "empty", {"names.json": b'["b.py", "a.py"]'}),
            ("a name twice", "empty", {"names.json": b'["a.py", "a.py"]'}),
            ("good manifest with a note", "names", {"manifest.json": good[:-1] + b', "note": "keep me"}'}),
            ("good manifest with words for its order", "names", {"manifest.json": re.sub(rb'"order": \d+', b'"order": "mine"', good)}),
            ("good manifest with a field twice", "names", {"manifest.json": good[:-1] + b', "order": 1}'}),
            ("good manifest of other names", "names", {"manifest.json": good[:-2] + b', "z.py": "' + b"0" * 64 + b'"}}'}),
        ):
            with self.subTest(case):
                self.fresh()
                half = self.base / f".half-{self.commits[3]}-00000000"
                if start in ("names", "half"):
                    self.half(3, start == "half")
                else:
                    (half / "app" if start == "app" else half).mkdir(parents=True)
                for name, body in lists.items():
                    (half / name).write_bytes(body)
                self.kept(half)
                self.kept(half)

    def test_half_copy_cut_off_while_a_list_was_written_goes(self):
        whole = (self.base / self.commits[3] / "manifest.json").read_bytes()
        for case, start, lists in (
            ("nothing yet", "empty", {}), ("names not on the disk", "empty", {"names.json": b""}),
            ("names as zeros", "empty", {"names.json": bytes(90)}), ("names only", "empty", {"names.json": b'["a.py"]'}),
            ("manifest not on the disk", "names", {"manifest.json": b""}),
            ("manifest as zeros", "names", {"manifest.json": bytes(90)}),
            ("manifest cut", "names", {"manifest.json": whole[:-30]}),
            ("manifest cut and zeros", "names", {"manifest.json": whole[:-30] + bytes(30)}),
            ("manifest whole", "names", {"manifest.json": whole}),
        ):
            with self.subTest(case):
                self.fresh()
                half = self.base / f".half-{self.commits[3]}-00000000"
                self.half(3, whole=False) if start == "names" else half.mkdir()
                for name, body in lists.items():
                    (half / name).write_bytes(body)
                self.assertEqual(self.prune(3, 2).stuck, ())
                self.assertEqual(list(self.base.glob(".half-*")), [])

    def test_neg_half_copy_with_an_oversized_list_of_names_is_kept(self):
        half = self.half(3, whole=False)
        cap = 10 + max(path.stat().st_size for path in self.base.glob("*/manifest.json"))
        names = half / "names.json"
        names.write_text(json.dumps(sorted([*json.loads(names.read_bytes()), "z" * cap])), encoding="utf-8")
        with patch.object(app_store, "_MAX_LIST", cap):
            self.kept(half)
        self.assertEqual(self.prune(3, 2).stuck, ())

    def test_neg_half_copy_with_a_folder_in_place_of_its_names_is_kept(self):
        half = self.half(3)
        (half / "names.json").mkdir()
        (half / "names.json/mine.txt").write_bytes(b"operator")
        shutil.rmtree(half / "app")
        self.kept(half)

    def test_neg_private_file_is_kept_even_when_a_list_names_it(self):
        half = self.half(3, whole=False)
        (half / "app/data").mkdir()
        (half / "app/data/user.db").write_bytes(b"operator")
        names = json.loads((half / "names.json").read_bytes())
        (half / "names.json").write_text(json.dumps(sorted([*names, "data/user.db"])), encoding="utf-8")
        self.kept(half)

    def meanwhile(self, change):
        """Call ``change`` with the folder that a deletion has just renamed: after its check, before the first file goes."""
        real = os.rename

        def rename(old, new):
            real(old, new)
            change(Path(new))
        return patch.object(app_store.os, "rename", rename)

    def test_neg_lock_file_that_this_process_did_not_create_is_never_deleted(self):
        for whole in (True, False):
            for body in (b"operator", b""):
                with self.subTest(whole=whole, body=body):
                    self.fresh()
                    half = self.half(3, whole)
                    lock = self.base / f"{half.name}.lock"
                    lock.write_bytes(body)
                    self.assertEqual(self.prune(3, 2).stuck, ())
                    self.assertFalse(half.exists())
                    self.assertEqual(lock.read_bytes(), body)
                    self.assertEqual(self.prune(3, 2), Pruned((), ()))
                    self.assertEqual(lock.read_bytes(), body)

    def test_half_copy_whose_lock_goes_away_during_the_look_is_left_for_the_next_prune(self):
        half = self.half(3, whole=False)
        with patch("_winapi.CreateFile", side_effect=[FileExistsError(), FileNotFoundError()]):
            self.assertEqual(self.prune(1, 0).stuck, ())
        self.assertTrue(half.is_dir())
        self.prune(1, 0)
        self.assertFalse(half.exists())

    def test_neg_empty_folder_that_the_list_does_not_name_stays(self):
        for start in ("copy", "old", "half", "names"):
            for place in ("app/mine", "app/jarvis/mine", "app/new/deep", "mine", "app/my__pycache__"):
                with self.subTest(place, start=start):
                    self.fresh()
                    index = 3 if start in ("half", "names") else 0
                    folder = self.base / self.commits[index]
                    if index:
                        folder = self.half(3, start == "half")
                    elif start == "old":
                        os.rename(folder, self.base / f".old-{self.commits[0]}-00000000")
                        folder = self.base / f".old-{self.commits[0]}-00000000"
                    (folder / place).mkdir(parents=True)
                    before = sorted(folder.rglob("*"))
                    for _ in range(2):
                        self.assertIn(self.commits[index], self.prune(3, 2).stuck)
                        self.assertEqual(sorted(folder.rglob("*")), before)
                    (folder / place).rmdir()
                    if place == "app/new/deep":
                        (folder / "app/new").rmdir()
                    self.assertEqual(self.prune(3, 2).stuck, ())
                    self.assertFalse(folder.exists())

    def test_neg_empty_pycache_that_somebody_added_stays(self):
        for place in ("app/__pycache__", "app/jarvis/__pycache__", "app/mine/__pycache__"):
            with self.subTest(place):
                self.fresh()
                (self.base / self.commits[0] / place).mkdir(parents=True)
                for _ in range(2):
                    self.assertEqual(self.prune(3, 2).stuck, (self.commits[0],))
                    self.assertTrue((self.base / self.commits[0] / place).is_dir())
                    self.assertEqual(self.listed(), [3, 2, 1, 0])

    def test_empty_pycache_that_a_cut_off_deletion_left_goes(self):
        rest = self.base / f".old-{self.commits[0]}-00000000"
        os.rename(self.base / self.commits[0], rest)
        (rest / "app/jarvis/__pycache__").mkdir()
        self.assertEqual(self.prune(3, 2).stuck, ())
        self.assertFalse(rest.exists())

    def test_very_deep_name_in_a_list_costs_no_memory_for_its_folders(self):
        deep = {"x/" * 3000 + "y"}
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertEqual(sorted(app_store._unneeded({"x/", "x/x/", "x/z/", "w/", "y/"}, deep)), ["w/", "x/z/", "y/"])
        self.assertLess(tracemalloc.get_traced_memory()[1], 1_000_000)  # every prefix would be 9 MB

    def test_neg_empty_folder_added_after_the_check_stays(self):
        for half in (True, False):
            for place in ("app/mine", "app/new/deep", "mine"):
                with self.subTest(place, half=half):
                    one, prune_args = self.start(half)
                    added = []

                    def add(folder, place=place, added=added):
                        added.append(folder / place)
                        added[0].mkdir(parents=True, exist_ok=True)
                    with self.meanwhile(add):
                        self.assertEqual(self.prune(*prune_args), Pruned((), (one,)))
                    self.assertTrue(added[0].is_dir())
                    self.assertEqual(self.prune(*prune_args), Pruned((), (one,)))
                    self.assertTrue(added[0].is_dir())

    def test_file_added_after_the_check_is_never_deleted(self):
        for index, start in ((3, "half"), (3, "names"), (0, "copy")):
            for place in ("app/mine.txt", "app/jarvis/mine.py", "app/new/deep/mine.txt", "mine.txt"):
                with self.subTest(place, start=start):
                    self.fresh()
                    if start != "copy":
                        self.half(index, start == "half")
                    active, previous = (3, 2) if start == "copy" else (2, 1)
                    if start != "copy":
                        shutil.rmtree(self.base / self.commits[3])
                    added = []

                    def add(folder, place=place, added=added):
                        added.append(folder / place)
                        added[0].parent.mkdir(parents=True, exist_ok=True)
                        added[0].write_bytes(b"operator")
                    with self.meanwhile(add):
                        self.assertEqual(self.prune(active, previous), Pruned((), (self.commits[index],)))
                    self.assertEqual(added[0].read_bytes(), b"operator")
                    self.assertEqual(self.prune(active, previous), Pruned((), (self.commits[index],)))
                    self.assertEqual(added[0].read_bytes(), b"operator")
                    added[0].unlink()  # without it and its own folders the same rest goes
                    if "/new/" in place:
                        shutil.rmtree(added[0].parents[1])
                    self.assertEqual(self.prune(active, previous).stuck, ())
                    self.assertEqual([one for one in os.listdir(self.base) if one.startswith(".")], [])

    def test_neg_link_put_in_after_the_check_is_never_followed_or_deleted(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "a.py").write_bytes(b"operator")

        def hard_link(folder):
            (folder / "app/jarvis/a.py").unlink()
            os.link(outside / "a.py", folder / "app/jarvis/a.py")

        def folder_link(folder):
            os.rename(folder / "app/jarvis", self.base.parent / "jarvis")
            self.junction(folder / "app/jarvis", outside)

        def app_link(folder):
            os.rename(folder / "app", self.base.parent / "app")
            self.junction(folder / "app", outside)
        for change in (hard_link, folder_link, app_link):
            for half in (True, False):
                with self.subTest(change.__name__, half=half):
                    self.fresh()
                    if half:
                        self.half(3)
                        shutil.rmtree(self.base / self.commits[3])
                    done = []

                    def once(folder, change=change, done=done):
                        if not done:  # the renames of the change itself go through here too
                            done.append(folder)
                            change(folder)
                    with self.meanwhile(once):
                        result = self.prune(*((2, 1) if half else (3, 2)))
                    self.assertEqual(result, Pruned((), (self.commits[3 if half else 0],)))
                    self.assertEqual((outside / "a.py").read_bytes(), b"operator")
                    self.assertTrue(os.path.lexists(done[0] / ("app" if change is app_link else "app/jarvis")))
                    self.assertTrue((done[0] / "manifest.json").is_file())

    def test_neg_symlink_put_in_after_the_check_is_never_deleted(self):
        real = os.lstat

        def linked(path):
            info = real(path)
            if Path(path).name != "a.py":
                return info
            return os.stat_result((0o120777, *info[1:]))  # a symlink needs a right that tests may lack
        for half in (True, False):
            with self.subTest(half=half):
                self.fresh()
                if half:
                    self.half(3)
                    shutil.rmtree(self.base / self.commits[3])
                with patch.object(app_store.os, "lstat", linked):
                    result = self.prune(*((2, 1) if half else (3, 2)))
                self.assertEqual(result, Pruned((), (self.commits[3 if half else 0],)))
                self.assertEqual(len(list(self.base.glob(".*/app/jarvis/a.py"))), 1)

    def outside_tree(self):
        """A folder outside the store with the same names as copy 0 and as the half-made copy 3."""
        outside = self.tmp / "outside"
        shutil.copytree(self.base / self.commits[0], outside)
        (outside / "names.json").write_bytes(b"operator")
        return outside, lambda: sorted((str(one), one.is_file() and one.read_bytes()) for one in outside.rglob("*"))

    def start(self, half):
        """A fresh base with one thing to delete: its commit, and what ``self.prune`` needs."""
        self.fresh()
        if half:
            self.half(3)
            shutil.rmtree(self.base / self.commits[3])
        return self.commits[3 if half else 0], (2, 1) if half else (3, 2)

    def test_neg_folder_changed_for_a_link_before_it_is_held_is_never_followed(self):
        outside, inside = self.outside_tree()
        before = inside()
        for place in ("", "app", "app/jarvis"):
            for half in (True, False):
                with self.subTest(place, half=half):
                    one, prune_args = self.start(half)
                    done = []

                    def swap(folder, place=place, done=done):
                        if not done:  # the rename of the swap itself goes through here too
                            done.append(folder / place)
                            os.rename(folder / place, self.base.parent / "aside")
                            self.junction(folder / place, outside / place)
                    with self.meanwhile(swap):
                        self.assertEqual(self.prune(*prune_args), Pruned((), (one,)))
                    self.assertEqual(inside(), before)
                    self.assertTrue(os.path.isjunction(done[0]))

    def test_app_put_back_before_the_lists_go_keeps_them_for_the_next_call(self):
        real = os.rmdir
        for half in (True, False):
            with self.subTest(half=half):
                one, prune_args = self.start(half)
                added = []

                def rmdir(path, added=added):
                    real(path)
                    if Path(path).name == "app" and not added:
                        added.append(Path(path) / "mine.txt")
                        os.mkdir(path)
                        added[0].write_bytes(b"operator")
                with patch.object(app_store.os, "rmdir", rmdir):
                    self.assertEqual(self.prune(*prune_args), Pruned((), (one,)))
                self.assertEqual(added[0].read_bytes(), b"operator")
                self.assertTrue((added[0].parents[1] / "manifest.json").is_file())
                added[0].unlink()  # without it the same rest goes
                self.assertEqual(self.prune(*prune_args).stuck, ())
                self.assertEqual([one for one in os.listdir(self.base) if one.startswith(".")], [])

    def test_folders_nested_deeper_than_calls_can_go_are_deleted(self):
        top, depth = self.base / "deep", 60  # short enough for a machine without long paths
        inner = "d/" * depth
        os.makedirs(top / inner)
        (top / inner / "x.py").write_bytes(b"")
        frame, used = sys._getframe(), 0
        while frame:
            frame, used = frame.f_back, used + 1
        limit = sys.getrecursionlimit()
        self.addCleanup(sys.setrecursionlimit, limit)
        sys.setrecursionlimit(used + depth - 10)
        app_store._remove(top, {inner + "x.py"}, app_store._folders({inner + "x.py"}))
        sys.setrecursionlimit(limit)
        self.assertFalse(top.exists())

    def test_deletion_cut_off_at_any_step_is_finished_by_the_next_call(self):
        for start in ("copy", "half"):
            for step in ("unlink", "rmdir"):
                cuts = 0
                while True:
                    self.fresh()
                    if start == "half":
                        self.half(3)
                        shutil.rmtree(self.base / self.commits[3])
                    active, previous = (3, 2) if start == "copy" else (2, 1)
                    real, left = getattr(os, step), [cuts]

                    def cut(path, real=real, left=left):
                        if not left[0]:
                            raise OSError("cut")
                        left[0] -= 1
                        real(path)
                    with patch.object(app_store.os, step, cut):
                        result = self.prune(active, previous)
                    if not result.stuck:
                        break
                    with self.subTest(start=start, step=step, cuts=cuts):
                        self.assertEqual(self.prune(active, previous).stuck, ())
                        self.assertEqual([one for one in os.listdir(self.base) if one.startswith(".")], [])
                    cuts += 1
                self.assertGreater(cuts, 1)

    def test_neg_list_of_names_with_an_entry_that_is_no_text_is_refused_whole(self):
        half = self.half(3, whole=False)
        names = json.loads((half / "names.json").read_bytes())
        for odd in (None, 1, True, [], {}, ["crlf.txt"]):
            for body in ([*names, odd], [odd, *names]):
                with self.subTest(odd=odd):
                    (half / "names.json").write_text(json.dumps(body), encoding="utf-8")
                    self.kept(half)

    def test_neg_list_of_names_longer_than_the_limit_is_refused_though_its_start_reads(self):
        half = self.half(3, whole=False)
        names = half / "names.json"
        cap = 10 + max(path.stat().st_size for path in self.base.glob("*/manifest.json"))
        good = names.read_bytes()[:-1] + b', "'  # one more name, up to the limit
        good = good.ljust(cap - 2, b"z") + b'"]'
        with patch.object(app_store, "_MAX_LIST", cap):
            for tail in (b" ", b"x"):
                names.write_bytes(good + tail)
                self.kept(half)
            names.write_bytes(good)  # exactly the limit
            self.assertEqual(self.prune(3, 2).stuck, ())

    def test_neg_list_of_names_exchanged_before_it_is_opened_is_refused(self):
        half = self.half(3, whole=False)
        names, other, real = half / "names.json", self.tmp / "other.json", open
        other.write_bytes(names.read_bytes())

        def exchanged(path, *args, **kw):
            return real(other if Path(path) == names else path, *args, **kw)
        with patch.object(app_store, "open", exchanged, create=True):
            self.kept(half)

    def test_rest_of_a_real_make_copy_goes_wherever_it_was_cut_off(self):
        real = app_store.export_commit

        def some(repo, one, dest):
            real(repo, one, dest)
            next(path for path in dest.rglob("*") if path.is_file()).unlink()
            raise OSError("cut")
        for name, cut in (("export_commit", some), ("_sha256", OSError("cut")), ("json.dump", OSError("cut")),
                          ("os.rename", OSError("cut"))):
            with self.subTest(name):
                self.base = Path(tempfile.mkdtemp(dir=self.tmp)) / "base"
                shutil.copytree(self.template, self.base, ignore=shutil.ignore_patterns(self.commits[3]))
                with patch.object(app_store, "_clear"), patch(f"jarvis.app_store.{name}", side_effect=cut):
                    self.assertEqual(make_copy(self.repo, self.commits[3], self.base), StoreRefused("copy_failed"))
                (half,) = self.base.glob(".half-*")
                self.assertTrue(any(path.is_file() for path in (half / "app").rglob("*")))
                (half / "app/mine.txt").write_bytes(b"operator")
                self.kept(half, 2, 1)
                (half / "app/mine.txt").unlink()
                self.assertEqual(self.prune(2, 1), Pruned((), ()))
                self.assertEqual(sorted(os.listdir(self.base)), sorted(self.commits[:3]))

    def test_rest_of_a_cut_off_copy_goes_and_is_no_removed_copy(self):
        for index, whole in ((3, True), (0, False)):
            self.half(index, whole)
        (self.base / f".half-{ABSENT}-00000000").mkdir()  # cut off before the first file
        self.assertEqual(self.prune(3, 2), Pruned((self.commits[0],), ()))
        self.assertEqual(sorted(os.listdir(self.base)), sorted(self.commits[1:]))

    def test_neg_rest_of_a_cut_off_copy_with_a_foreign_file_stays_and_is_reported(self):
        for number, place in enumerate(("beside.txt", "app/data/user.db", "app/.env", "app/sub/.env.local")):
            with self.subTest(place):
                self.base = Path(tempfile.mkdtemp(dir=self.tmp)) / "base"
                shutil.copytree(self.template, self.base)
                foreign = self.half(3) / place
                foreign.parent.mkdir(exist_ok=True)
                foreign.write_bytes(b"operator")
                self.assertEqual(self.prune(3, 2), Pruned((self.commits[0],), (self.commits[3],)))
                self.assertEqual(foreign.read_bytes(), b"operator")
                self.assertTrue((foreign.parents[place.count("/")] / "app/jarvis/a.py").is_file())

    def test_neg_folder_with_almost_the_name_of_a_cut_off_copy_stays(self):
        one = self.commits[0]
        names = [f".half-{one}", f".half-{one}-0000000", f".half-{one}-00000000x", f"x.half-{one}-00000000",
                 f".half-{one[:-1]}-00000000", f"-half-{one}-00000000"]
        for name in names:
            (self.base / name).mkdir()
        self.assertEqual(self.prune(3, 2), Pruned((one,), ()))
        self.assertEqual(sorted(os.listdir(self.base)), sorted([*self.commits[1:], *names]))

    def test_neg_copy_that_is_being_made_stays_whole_and_goes_when_its_maker_is_gone(self):
        half = self.half(3)
        with open(half / "app/jarvis/a.py", "rb"):
            self.assertEqual(self.prune(3, 2), Pruned((self.commits[0],), (self.commits[3],)))
            self.assertEqual({path.relative_to(half) for path in half.rglob("*")},
                             {path.relative_to(self.app(3).parent) for path in self.app(3).parent.rglob("*")})
        self.assertEqual(self.prune(3, 2), Pruned((), ()))
        self.assertFalse(half.exists())

    def test_neg_prune_never_removes_a_copy_in_the_making(self):
        """The maker stands between two file operations, with no file open: only its lock tells."""
        seen, real, sha = [], app_store.export_commit, app_store._sha256
        shutil.rmtree(self.base / self.commits[0])

        def prune_now():
            half = [path for path in self.base.glob(".half-*") if path.is_dir()]
            whole = [sorted(path.rglob("*")) for path in half]
            seen.append((len(half), self.prune(3, 2), [sorted(path.rglob("*")) for path in half] == whole))

        def export(repo, one, dest):
            prune_now()  # the folder is there and still empty
            real(repo, one, dest)
            prune_now()

        def read(path):
            prune_now()
            return sha(path)
        with patch.object(app_store, "export_commit", export), patch.object(app_store, "_sha256", read):
            made = make_copy(self.repo, self.commits[0], self.base)
        self.assertGreater(len(seen), 3)
        self.assertEqual(set(map(repr, seen)), {repr((1, Pruned((), ()), True))})
        self.assertEqual(made, check_copy(self.base, self.commits[0]))
        self.assertEqual(sorted(os.listdir(self.base)), sorted(self.commits))

    def test_neg_copy_that_ends_before_prune_has_its_lock_is_left_alone(self):
        half, real = self.half(0), app_store._at_work
        shutil.rmtree(self.base / self.commits[0])

        def maker_ends_first(path):
            os.rename(half, self.base / self.commits[0])
            return real(path)
        with patch.object(app_store, "_at_work", maker_ends_first), patch.object(app_store, "KEEP", 4):
            self.assertEqual(self.prune(3, 2), Pruned((), ()))
        self.assertEqual(self.listed(), [3, 2, 1, 0])

    def test_neg_rest_whose_lock_cannot_be_opened_stays_and_is_reported(self):
        half = self.half(3)
        lock = self.base / f"{half.name}.lock"
        lock.mkdir()
        self.assertEqual(self.prune(3, 2), Pruned((self.commits[0],), (self.commits[3],)))
        self.assertTrue((half / "app/jarvis/a.py").is_file())
        lock.rmdir()
        self.assertEqual(self.prune(3, 2), Pruned((), ()))
        self.assertEqual(sorted(os.listdir(self.base)), sorted(self.commits[1:]))

    def test_neg_rest_with_a_folder_in_place_of_its_list_stays(self):
        half = self.half(3, whole=False)
        (half / "manifest.json").mkdir()
        (half / "manifest.json/mine.txt").write_bytes(b"operator")
        self.assertEqual(self.prune(3, 2).stuck, (self.commits[3],))
        self.assertEqual((half / "manifest.json/mine.txt").read_bytes(), b"operator")

    def test_neg_copy_that_ends_while_its_folder_goes_is_never_listed(self):
        half, real = self.half(0), app_store._clear
        shutil.rmtree(self.base / self.commits[0])
        def maker_ends(*args):
            with self.assertRaises(OSError):  # the last step of make_copy
                os.rename(half, self.base / self.commits[0])
            real(*args)
        with patch.object(app_store, "_clear", maker_ends):
            self.assertEqual(self.prune(3, 2), Pruned((), ()))
        self.assertEqual(self.listed(), [3, 2, 1])

    def test_two_leftovers_of_one_copy_are_reported_once(self):
        shutil.rmtree(self.base / self.commits[0])
        for tail in "01":
            shutil.copytree(self.template / self.commits[0], self.base / f".old-{self.commits[0]}-{tail * 8}")
            (self.base / f".old-{ABSENT}-{tail * 8}").mkdir()
            (self.base / f".old-{ABSENT}-{tail * 8}" / "x").write_bytes(b"x")
        self.assertEqual(self.prune(3, 2), Pruned((self.commits[0],), (ABSENT,)))

    def test_neg_copy_that_cannot_be_looked_at_is_not_reported_removed(self):
        (self.base / f".old-{self.commits[3]}-00000000").mkdir()
        real = os.lstat
        def denied(path, **kw):
            if Path(path) == self.base / self.commits[3] and not list(self.base.glob(".old-*")):
                raise PermissionError
            return real(path, **kw)
        with patch.object(app_store.os, "lstat", denied), patch.object(app_store, "KEEP", 4):
            self.assertEqual(self.prune(3, 2), Pruned((), (self.commits[3],)))

    def test_neg_cut_off_deletion_rounds_never_share_a_base(self):
        """FLAKERMTREE3: no round of the test above copies to a name that was used before."""
        used = [self.base]
        real = shutil.copytree
        def copytree(source, target, *args, **kw):
            if Path(source) == self.template:
                used.append(Path(target))
            return real(source, target, *args, **kw)
        with patch.object(shutil, "copytree", copytree):
            self.test_cut_off_deletion_is_not_listed_and_the_next_call_finishes_it()
        self.assertEqual(len(used), 4)
        self.assertEqual(len(set(used)), 4)


class LinkTests(StoreCase):
    def test_neg_junction_or_symlink_is_refused(self):
        outside = self.tmp / "outside"
        shutil.copytree(self.base / self.commits[0], outside)
        whole = Path(self.commits[0])
        for case, place, target in (("copy", whole, outside), ("app", whole / "app", outside / "app"),
                                    ("inner", whole / "app" / "jarvis" / "more", outside)):
            with self.subTest(case):
                # A new base per round, made without the link's place: a removed folder can stay for a moment.
                self.base = Path(tempfile.mkdtemp(dir=self.tmp)) / "base"  # covered by test_neg_junction_or_symlink_is_refused
                shutil.copytree(self.template, self.base, ignore=lambda folder, names: [
                    name for name in names if Path(folder, name) == self.template / place])
                link = self.base / place
                self.junction(link, target)
                self.refused("linked", check_copy(self.base, self.commits[0]))
                self.assertNotIn(self.commits[0], self.prune(3, 2).removed)
                self.assertTrue((outside / "app/jarvis/a.py").is_file())
                os.rmdir(link)
                self.assertEqual(self.listed()[:3], [3, 2, 1])
        self.assertEqual(self.listed(), [3, 2, 1, 0])

    def test_neg_linked_copy_or_app_is_not_listed(self):
        outside = self.tmp / "outside"
        os.rename(self.base / self.commits[0], outside)
        self.junction(self.base / self.commits[0], outside)
        os.rename(self.app(1), self.tmp / "app1")
        self.junction(self.app(1), self.tmp / "app1")
        self.assertEqual(self.listed(), [3, 2])

    def test_neg_linked_manifest_is_refused(self):
        real = os.lstat
        def linked(path, **kw):
            info = real(path, **kw)
            if Path(path).name != "manifest.json":
                return info
            return os.stat_result((0o120777, *info[1:]))  # a symlink needs a right that tests may lack
        with patch.object(app_store.os, "lstat", linked):
            self.refused("linked", check_copy(self.base, self.commits[0]))

    def test_neg_linked_leftover_is_not_followed(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        self.junction(self.base / f".old-{ABSENT}-00000000", outside)
        self.assertIn(ABSENT, self.prune(3, 2).stuck)
        self.assertTrue(outside.is_dir())
        self.assertTrue(os.path.lexists(self.base / f".old-{ABSENT}-00000000"))

    def test_neg_linked_rest_of_a_cut_off_copy_is_not_followed(self):
        outside = self.tmp / "outside"
        shutil.copytree(self.base / self.commits[3], outside)
        link = self.base / f".half-{ABSENT}-00000000"
        self.junction(link, outside)
        inner = self.base / f".half-{self.commits[3]}-00000000"
        inner.mkdir()
        self.junction(inner / "app", outside / "app")
        self.assertEqual(self.prune(3, 2).stuck, tuple(sorted((ABSENT, self.commits[3]))))
        self.assertTrue((outside / "app/jarvis/a.py").is_file())
        self.assertTrue(os.path.lexists(link))

    def test_neg_base_must_be_an_existing_plain_real_folder(self):
        self.junction(self.tmp / "link", self.base)
        (self.tmp / "file").write_text("x")
        (self.base / "sub").mkdir()
        bad = {self.tmp / "link": "bad_base", self.tmp / "link" / "sub": "bad_base", self.base / "sub" / "..": "bad_base",
               None: "bad_base", 7: "bad_base", "": "bad_base", "base": "bad_base", "C:\\": "bad_base",
               "C:base": "bad_base", r"\\localhost\c$\x": "bad_base", "\\\\?\\" + str(self.base): "bad_base",
               str(self.base) + ":s": "bad_base", str(self.base) + "\0": "bad_base", str(self.base) + ".": "bad_base",
               self.tmp / "absent": "base_missing", self.tmp / "file": "base_missing"}
        real = os.path.realpath
        def local_only(path, **kw):
            self.assertFalse(str(path).startswith("\\\\"), "a network or device path was resolved")
            return real(path, **kw)
        for base, reason in bad.items():
            with self.subTest(base=str(base)[-30:]), patch.object(app_store.os.path, "realpath", local_only):
                self.refused(reason, list_copies(base))
                self.refused(reason, check_copy(base, self.commits[0]))
                self.refused(reason, prune(base, active=self.commits[0], previous=None))
                self.refused(reason, make_copy(self.repo, self.commits[0], base))


class CheckTests(StoreCase):
    def test_neg_changed_file_fails_the_check(self):
        (self.app(0) / "jarvis/a.py").write_bytes(b"a = 9\n")  # the same size
        self.refused("changed_file", check_copy(self.base, self.commits[0]))
        self.assertIsInstance(check_copy(self.base, self.commits[1]), AppCopy)

    def test_neg_missing_file_fails_the_check(self):
        (self.app(0) / "hidden.md").unlink()
        self.refused("missing_file", check_copy(self.base, self.commits[0]))

    def test_neg_unlisted_file_fails_the_check(self):
        for place in ("app/json.py", "app/jarvis/__pycache__/a.cpython-313.pyc", "app/jarvis/marker.json", "beside.txt"):
            with self.subTest(place):
                path = self.base / self.commits[0] / place
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(b"x")
                self.refused("extra_file", check_copy(self.base, self.commits[0], extra=("marker.json",)))
                path.unlink()

    def test_neg_extra_permits_only_root_names_and_never_excuses_a_listed_file(self):
        for extra in (["m"], "m", None, ("a/b",), ("a\\b",), (1,), ("",), ("m\n",)):
            with self.subTest(extra=extra):
                self.refused("bad_extra", check_copy(self.base, self.commits[0], extra=extra))
        (self.app(0) / "hidden.md").write_bytes(b"KEPT\n")
        self.refused("changed_file", check_copy(self.base, self.commits[0], extra=("hidden.md",)))

    def test_neg_unknown_or_malformed_commit(self):
        self.refused("no_copy", check_copy(self.base, ABSENT))
        for bad in (None, 1, "", "HEAD", "..", self.commits[0][:12], self.commits[0].upper(), self.commits[0] + "\n"):
            with self.subTest(bad=bad):
                self.refused("bad_commit", check_copy(self.base, bad))
                self.refused("bad_commit", make_copy(self.repo, bad, self.base))

    def test_neg_unreadable_disk_is_a_refusal(self):
        with patch.object(app_store.os, "scandir", side_effect=PermissionError("C:/secret")):
            self.refused("unreadable", check_copy(self.base, self.commits[0]))
        with patch.object(app_store.os, "listdir", side_effect=PermissionError("C:/secret")):
            self.refused("unreadable", list_copies(self.base))
            self.refused("unreadable", self.prune(3))

    def test_marker_named_by_the_caller_is_accepted(self):
        (self.app(0) / "marker.json").write_bytes(b"{}")
        self.assertEqual(check_copy(self.base, self.commits[0], extra=("marker.json",)),
                         AppCopy(self.commits[0], self.app(0), 1))


class Cut(BaseException):
    """The power is gone."""


class MakeTests(StoreCase):
    def cut_at(self, step, base, one):
        """Run make_copy until ``step`` and cut the power there: what no fsync reached is empty afterwards."""
        flushed, owner, name = set(), app_store.os, "rename"
        if step in ("export", "list"):
            owner, name = (app_store, "export_commit") if step == "export" else (app_store.json, "dump")
        real, sync, before = getattr(owner, name), os.fsync, {path.stat().st_ino for path in base.rglob("*")}

        def point(*args, **kw):
            last = name != "rename" or Path(args[1]).name == one
            if step == "before the rename" and last:
                raise Cut
            real(*args, **kw)
            if step != "after the move aside" and last or step == "after the move aside" and not last:
                raise Cut

        def fsync(number):
            flushed.add(os.fstat(number).st_ino)
            sync(number)
        with patch.object(owner, name, point), patch.object(app_store.os, "fsync", fsync), \
                patch.object(app_store, "_clear"), self.assertRaises(Cut):
            make_copy(self.repo, one, base)
        for path in base.rglob("*"):
            if path.is_file() and b"operator" not in path.read_bytes() and path.stat().st_ino not in before | flushed:
                path.write_bytes(b"")

    def test_commit_becomes_active_after_a_power_cut_at_any_step(self):
        one = self.commits[0]
        for damaged in (False, True):
            for step in ("export", "list", "before the rename", "after the rename", "after the move aside")[:4 + damaged]:
                with self.subTest(step, damaged=damaged):
                    base = Path(tempfile.mkdtemp(dir=self.tmp))
                    mine = {b"operator 1": base / "mine.txt", b"operator 2": base / "my folder/mine.txt"}
                    if damaged:
                        shutil.copytree(self.base / one, base / one)
                        (base / one / "manifest.json").write_bytes(b"")
                        mine[b"operator 3"] = base / one / "app/jarvis/mine.txt"
                    for body, path in mine.items():
                        path.parent.mkdir(exist_ok=True)
                        path.write_bytes(body)
                    self.cut_at(step, base, one)
                    started = base.with_name(base.name + "-started")  # the same rest, met by a start of the app
                    shutil.copytree(base, started)
                    switch = self.tmp / f"{started.name}.json"
                    ready = app_release.newest(self.repo, started, switch, one, home=self.tmp, wait=0,
                                               logon=lambda folder: app_home.write(folder, home=self.tmp) and None)
                    (started / one / "app" / app_home.MARKER).unlink()  # the copy is compared as git has it
                    self.assertEqual(ready, app_release.Ready(one, started / one / "app", None, None))
                    self.assertEqual(json.loads(switch.read_bytes())["active"], one)
                    self.assertEqual(check_copy(started, one), AppCopy(one, started / one / "app", 1))
                    self.assertEqual(sorted(path.read_bytes() for path in started.rglob("mine.txt")), sorted(mine))
                    again = make_copy(self.repo, one, base)
                    if step == "after the rename":
                        self.refused("exists", again)
                    else:
                        self.assertIsInstance(again, AppCopy)
                    self.assertEqual(check_copy(base, one), AppCopy(one, base / one / "app", 1))
                    self.assertEqual(list_copies(base), (check_copy(base, one),))
                    self.assertEqual(sorted(path.read_bytes() for path in base.rglob("mine.txt")), sorted(mine))
                    self.assertEqual(prune(base, active=one, previous=None), Pruned((), ()))
                    self.assertEqual(sorted(path.read_bytes() for path in base.rglob("mine.txt")), sorted(mine))

    def test_copy_with_a_damaged_list_is_moved_aside_whole_and_made_again(self):
        def folder(path):
            path.unlink()
            path.mkdir()
            (path / "mine.txt").write_bytes(b"operator")
        for case, damage in {
            "missing": lambda path: path.unlink(), "empty": lambda path: path.write_bytes(b""),
            "short": lambda path: path.write_bytes(path.read_bytes()[:-9]), "folder": folder,
            "zeros": lambda path: path.write_bytes(bytes(path.stat().st_size)),
            "other commit": lambda path: path.write_bytes((self.base / self.commits[1] / path.name).read_bytes()),
            "no app": lambda path: os.rename(path.parent / "app", path.parent / "mine"),
        }.items():
            with self.subTest(case):
                self.fresh()
                one = self.base / self.commits[0]
                (one / "app/mine.txt").write_bytes(b"operator")
                damage(one / "manifest.json")
                inside = {str(path.relative_to(one)): path.is_file() and path.read_bytes() for path in one.rglob("*")}
                copy = make_copy(self.repo, self.commits[0], self.base)
                self.assertIsInstance(copy, AppCopy)
                self.assertEqual(check_copy(self.base, self.commits[0]), copy)
                (aside,) = self.base.glob(".bad-*")
                self.assertRegex(aside.name, rf"\A\.bad-{self.commits[0]}-[0-9a-f]{{8}}\Z")
                self.prune(1, 0)
                self.assertEqual({str(path.relative_to(aside)): path.is_file() and path.read_bytes()
                                  for path in aside.rglob("*")}, inside)

    def test_neg_copy_whose_list_cannot_be_read_just_now_is_not_moved(self):
        with patch.object(app_store, "open", side_effect=PermissionError, create=True):
            self.refused("exists", make_copy(self.repo, self.commits[0], self.base))
        self.assertEqual(sorted(os.listdir(self.base)), sorted(self.commits))

    def lost(self, call, code):
        """The disk cannot give back the list of commit 1: Python's own calls say only an errno, as they really do."""
        listed, python, windows = self.base / self.commits[1] / "manifest.json", open, _winapi.CreateFile
        error = PermissionError(13, "Permission denied") if code in (5, 23, 32, 33) else OSError(22, "Invalid argument")

        def opens(path, *args, **kw):
            if Path(path) != listed or not listed.exists() or list(self.base.glob(".bad-*")):
                return python(path, *args, **kw)
            if call == "open":
                raise error
            handle = python(path, *args, **kw)
            self.addCleanup(handle.close)
            return MagicMock(wraps=handle, __enter__=lambda me: me, __exit__=lambda me, *_: handle.close(),
                             read=Mock(side_effect=error))

        def creates(path, *args):
            if Path(path) == listed and call == "open":
                raise ctypes.WinError(code)
            return windows(path, *args)
        return (patch.object(app_store, "open", opens, create=True), patch.object(_winapi, "CreateFile", creates),
                patch.object(_winapi, "ReadFile", side_effect=ctypes.WinError(code) if call == "read" else None))

    def test_copy_whose_list_the_disk_lost_is_moved_aside_and_made_again(self):
        for call in ("open", "read"):
            for code in (23, 1117, 1392, 1393):
                python, creates, reads = self.lost(call, code)
                with self.subTest(code, call=call), python, creates, reads:
                    self.assertIsInstance(make_copy(self.repo, self.commits[1], self.base), AppCopy)
                    [aside] = self.base.glob(".bad-*")
                    self.assertTrue((aside / "app/jarvis/a.py").is_file())
                    self.assertTrue((aside / "manifest.json").is_file())
                    shutil.rmtree(aside)

    def test_neg_copy_whose_list_the_disk_did_not_lose_is_not_moved(self):
        for call in ("open", "read"):
            for code in (5, 21, 32, 33, 1006, 0):  # denied, not ready, shared, locked, volume gone; 0: it works again
                python, creates, reads = self.lost(call, code)
                if not code:
                    creates = reads = nullcontext()
                with self.subTest(code, call=call), python, creates, reads:
                    self.refused("exists", make_copy(self.repo, self.commits[1], self.base))
                self.assertEqual(sorted(os.listdir(self.base)), sorted(self.commits))

    def test_neg_copy_whose_list_another_program_locks_is_not_moved(self):
        listed = self.base / self.commits[1] / "manifest.json"
        with open(listed, "r+b") as other:
            msvcrt.locking(other.fileno(), msvcrt.LK_NBLCK, 10)
            try:
                with self.assertRaises(OSError) as raised, open(listed, "rb") as handle:
                    handle.read()
                self.assertEqual((raised.exception.errno, raised.exception.winerror), (13, None))
                self.assertEqual(app_store._why(listed), 33)
                self.refused("exists", make_copy(self.repo, self.commits[1], self.base))
            finally:
                other.seek(0)
                msvcrt.locking(other.fileno(), msvcrt.LK_UNLCK, 10)
        self.assertEqual(app_store._why(listed), 0)
        self.assertEqual(sorted(os.listdir(self.base)), sorted(self.commits))

    def test_neg_copy_that_is_finished_during_the_call_is_not_moved(self):
        base, real = self.tmp / "new", app_store.export_commit
        base.mkdir()

        def export(repo, commit, dest):
            real(repo, commit, dest)
            if not (base / commit).exists():
                shutil.copytree(self.base / commit, base / commit)
                (base / commit / "app/mine.txt").write_bytes(b"kept")
        with patch.object(app_store, "export_commit", export):
            self.refused("exists", make_copy(self.repo, self.commits[0], base))
        self.assertEqual(os.listdir(base), [self.commits[0]])
        self.assertEqual((base / self.commits[0] / "app/mine.txt").read_bytes(), b"kept")

    def test_neg_commit_that_names_another_repository_leaves_nothing_behind(self):
        repo, base = new_repo(self.tmp / "repo"), self.tmp / "new"
        base.mkdir()
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendor/lib")
        git(repo, "commit", "-q", "-m", "x")
        self.refused("incomplete", make_copy(repo, git(repo, "rev-parse", "HEAD"), base))
        self.assertEqual(os.listdir(base), [])

    def test_neg_name_that_windows_cannot_create_is_refused_before_anything_is_written(self):
        repo, base = new_repo(self.tmp / "repo"), self.tmp / "new"
        base.mkdir()
        blob = git(repo, "hash-object", "-w", __file__)
        for name in ("a?b.py", "a*.py", "a|b.py", "a<b", "a>b", 'a"b', "a\x01b", "a/b\tc.py", "a\x7fb", "a\x85b"):
            with self.subTest(name):
                git(repo, "read-tree", "--empty")
                git(repo, "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
                git(repo, "commit", "-q", "-m", "x")
                with patch.object(app_store, "export_commit", side_effect=AssertionError("exported")):
                    self.refused("bad_name", make_copy(repo, git(repo, "rev-parse", "HEAD"), base))
                self.assertEqual(os.listdir(base), [])

    def test_neg_half_made_copy_is_never_listed(self):
        base = self.tmp / "new"
        base.mkdir()
        seen = []

        def during(step):
            def call(*args, **kw):
                seen.append((step, list_copies(base), len(os.listdir(base))))
                raise OSError("cut")
            return call
        for owner, step in ((app_store, "export_commit"), (app_store, "_sha256"), (app_store.json, "dump"),
                            (app_store.os, "rename")):
            with patch.object(owner, step, during(step)):
                self.refused("copy_failed", make_copy(self.repo, self.commits[0], base))
            self.assertEqual(os.listdir(base), [], step)  # its own unfinished folder is gone
        self.assertEqual(seen, [(step, (), 2) for step in ("export_commit", "_sha256", "dump", "rename")])  # with its lock
        # A killed process cleans nothing up: the leftover is not listed and does not block the next call.
        with patch.object(app_store.os, "rename", side_effect=OSError), patch.object(app_store, "_clear"):
            make_copy(self.repo, self.commits[0], base)
        self.assertEqual((list_copies(base), len(os.listdir(base))), ((), 1))
        self.assertIsInstance(make_copy(self.repo, self.commits[0], base), AppCopy)

    def test_failed_copy_with_an_open_file_goes_once_the_file_is_released(self):
        for whole in (False, True):
            with self.subTest(whole=whole):
                base = Path(tempfile.mkdtemp(dir=self.tmp))
                held = []

                def fails(*args, base=base, held=held, **kw):
                    (half,) = (one for one in base.glob(".half-*") if one.is_dir())
                    held.append(open(half / "app/jarvis/a.py", "rb"))
                    raise OSError("cut")
                owner, step = (app_store.os, "rename") if whole else (app_store, "_sha256")
                try:
                    with patch.object(owner, step, fails):
                        self.refused("copy_failed", make_copy(self.repo, self.commits[0], base))
                    (half,) = base.glob(".half-*")
                    self.assertTrue((half / ("manifest.json" if whole else "names.json")).is_file())
                    self.assertTrue((half / "app/jarvis/a.py").is_file())
                finally:
                    for one in held:
                        one.close()
                self.assertIsInstance(make_copy(self.repo, self.commits[1], base), AppCopy)
                self.assertEqual(prune(base, active=self.commits[1], previous=None), Pruned((), ()))
                self.assertEqual(os.listdir(base), [self.commits[1]])

    def test_neg_failed_copy_keeps_a_file_that_somebody_added(self):
        base = self.tmp / "new"
        base.mkdir()

        def fails(old, new):
            (Path(old) / "app/jarvis/mine.txt").write_bytes(b"operator")
            raise OSError("cut")
        with patch.object(app_store.os, "rename", fails):
            self.refused("copy_failed", make_copy(self.repo, self.commits[0], base))
        (mine,) = base.rglob("mine.txt")
        self.assertEqual(mine.read_bytes(), b"operator")

    def test_neg_failed_copy_keeps_a_list_that_somebody_added(self):
        base, real = self.tmp / "new", app_store.export_commit
        base.mkdir()

        def adds(repo, commit, target):
            real(repo, commit, target)
            (Path(target).parent / "manifest.json").write_bytes(b"operator")
        with patch.object(app_store, "export_commit", adds):
            self.refused("copy_failed", make_copy(self.repo, self.commits[0], base))
        (mine,) = base.rglob("manifest.json")
        self.assertEqual(mine.read_bytes(), b"operator")
        make_copy(self.repo, self.commits[1], base)
        self.assertEqual(prune(base, active=self.commits[1], previous=None), Pruned((), (self.commits[0],)))
        self.assertEqual(mine.read_bytes(), b"operator")

    def test_neg_finished_copy_leaves_a_folder_at_its_old_name_alone(self):
        base, real, put = self.tmp / "new", os.rename, []
        base.mkdir()

        def rename(old, new):
            real(old, new)
            shutil.copytree(new, old)
            (Path(old) / "names.json").write_bytes(b"operator")
            put.append(Path(old))
        with patch.object(app_store.os, "rename", rename):
            self.assertIsInstance(make_copy(self.repo, self.commits[0], base), AppCopy)
        for name in ("app/jarvis/a.py", "manifest.json", "names.json"):
            self.assertTrue((put[0] / name).is_file(), name)

    def test_neg_name_of_a_windows_device_is_refused_before_anything_is_written(self):
        repo, base = new_repo(self.tmp / "repo"), self.tmp / "new"
        base.mkdir()
        blob = git(repo, "hash-object", "-w", __file__)  # through the index: such a file may be no file here
        for name in ("aux.py", "NUL", "a/con.txt", "com1/a.py"):
            with self.subTest(name):
                git(repo, "read-tree", "--empty")
                git(repo, "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
                git(repo, "commit", "-q", "-m", "x")
                with patch.object(app_store, "export_commit", side_effect=AssertionError("exported")):
                    self.refused("bad_name", make_copy(repo, git(repo, "rev-parse", "HEAD"), base))
                self.assertEqual(os.listdir(base), [])

    def test_neg_list_too_long_to_be_read_again_is_never_written(self):
        folder = self.base / self.commits[0]
        longest = len((folder / "manifest.json").read_bytes())
        names = len(json.dumps(sorted(json.loads((folder / "manifest.json").read_bytes())["files"])))
        base = self.tmp / "new"
        base.mkdir()
        with patch.object(app_store, "_MAX_LIST", longest - 1), \
                patch.object(app_store.json, "dump", side_effect=AssertionError("the list was written")):
            self.refused("list_too_long", make_copy(self.repo, self.commits[0], base))
        self.assertEqual(os.listdir(base), [])
        with patch.object(app_store, "_MAX_LIST", names - 1), \
                patch.object(app_store, "export_commit", side_effect=AssertionError("the export was started")):
            self.refused("list_too_long", make_copy(self.repo, self.commits[0], base))
        self.assertEqual(os.listdir(base), [])
        with patch.object(app_store, "_MAX_LIST", longest):
            copy = make_copy(self.repo, self.commits[0], base)
            self.assertIsInstance(copy, AppCopy)
            self.assertEqual(check_copy(base, self.commits[0]), copy)

    def test_neg_data_talk_env_and_build_never_copied(self):
        repo, base = new_repo(self.tmp / "repo"), self.tmp / "new"
        base.mkdir()
        for name in ("data/jarvis.db", "Data/x", "data-gws-gmail/t.json", "talk/a.txt", "build/n6/kpi.db", ".env",
                     "scripts/.env.local", ".ENV/x"):
            with self.subTest(name):
                bad = commit(repo, {"ok.py": b"", name: b"private"})
                with patch.object(app_store, "export_commit", side_effect=AssertionError("exported")):
                    self.refused("private_path", make_copy(repo, bad, base))
                self.assertEqual(os.listdir(base), [])
                git(repo, "rm", "-q", "-r", "--cached", ".")
                shutil.rmtree(repo / name.split("/")[0]) if "/" in name else (repo / name).unlink()

    def test_neg_uncommitted_and_untracked_files_never_ship(self):
        repo = self.tmp / "clone"
        shutil.copytree(self.repo, repo)
        base = self.tmp / "new"
        base.mkdir()
        (repo / "jarvis/a.py").write_bytes(b"dirty\n")
        (repo / "new.py").write_bytes(b"dirty\n")
        copy = make_copy(repo, self.commits[3], base)
        self.assertEqual((copy.folder / "jarvis/a.py").read_bytes(), b"a = 4\n")
        self.assertFalse((copy.folder / "new.py").exists())

    def test_neg_incomplete_export_is_refused(self):
        def short(repo, one, dest):
            dest.mkdir()
            (dest / "hidden.md").write_bytes(b"kept\n")
        base = self.tmp / "new"
        base.mkdir()
        with patch.object(app_store, "export_commit", short):
            self.refused("incomplete", make_copy(self.repo, self.commits[0], base))
        self.assertEqual(os.listdir(base), [])

    def test_neg_existing_copy_is_never_touched(self):
        (self.app(0) / "jarvis/a.py").write_bytes(b"broken\n")
        with patch.object(app_store, "run", side_effect=AssertionError("git was started")):
            self.refused("exists", make_copy(self.repo, self.commits[0], self.base))
        self.assertEqual((self.app(0) / "jarvis/a.py").read_bytes(), b"broken\n")

    def test_neg_tag_tree_unknown_object_and_bad_repo_are_refused(self):
        git(self.repo, "tag", "-a", "-f", "-m", "t", "v1", self.commits[0])
        for one, reason in ((git(self.repo, "rev-parse", "v1"), "bad_commit"), (ABSENT, "copy_failed"),
                            (git(self.repo, "rev-parse", "HEAD^{tree}"), "copy_failed")):
            self.refused(reason, make_copy(self.repo, one, self.base))
        for repo, reason in ((None, "bad_repo"), (b"x", "bad_repo"), (self.tmp / "absent", "copy_failed"),
                             ("a\0b", "copy_failed")):
            self.refused(reason, make_copy(repo, ABSENT, self.base))
        self.assertEqual(sorted(os.listdir(self.base)), sorted(self.commits))

    def test_copy_holds_every_committed_byte_and_the_order_grows(self):
        self.assertEqual([copy.order for copy in self.made], [1, 2, 3, 4])
        app = self.app(0)
        self.assertEqual((app / "crlf.txt").read_bytes(), b"a\nb\n")  # as stored, not converted by eol=crlf
        self.assertEqual((app / "hidden.md").read_bytes(), b"kept\n")
        self.assertEqual((app / "docs/\u00e7al\u0131\u015f.md").read_bytes(), "\u011f\n".encode())
        self.assertTrue((app / "dev/talk/words.json").is_file())  # only the ROOT folder talk/ is private
        self.assertEqual(check_copy(self.base, self.commits[0]), AppCopy(self.commits[0], app, 1))


class SizeTests(unittest.TestCase):
    def test_commit_of_real_size(self):
        """As many files as the real repository has (2369 on this base)."""
        with tempfile.TemporaryDirectory(prefix="E7STORE1-", dir=os.environ["TEMP"]) as tmp:
            repo, base = new_repo(Path(tmp).resolve() / "repo"), Path(tmp).resolve() / "new"
            base.mkdir()
            stream = b"commit refs/heads/big\ncommitter t <t@t> 1 +0000\ndata 1\nx\n"
            for n in range(2400):
                data = b"# %d\n" % n * 200
                stream += b"M 100644 inline pkg%d/deep/er/module_%d.py\ndata %d\n%s\n" % (n % 40, n, len(data), data)
            subprocess.run([shutil.which("git"), "-C", str(repo), "fast-import", "--quiet"], input=stream,
                           capture_output=True, check=True)
            one = git(repo, "rev-parse", "refs/heads/big")
            copy = make_copy(repo, one, base)
            self.assertEqual(check_copy(base, one), copy)
            self.assertEqual(len(app_store._files(copy.folder)), 2400)


if __name__ == "__main__":
    unittest.main()
