"""E7STORE1: code copies of commits. Real git and real folders below TEMP; nothing else is opened."""
import _winapi
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import mock_open, patch

from jarvis import app_store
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
        with patch.object(app_store, "open", opened, create=True):
            self.refused("bad_list", check_copy(self.base, self.commits[0]))
        opened().read.assert_called_once_with(app_store._MAX_LIST + 1)  # never the whole file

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
                foreign = self.base / self.commits[0] / place
                foreign.parent.mkdir(exist_ok=True)
                foreign.write_bytes(b"operator")
                self.assertEqual(self.prune(3, 2), Pruned((), (self.commits[0],)))
                self.assertEqual(foreign.read_bytes(), b"operator")
                self.assertEqual(self.listed(), [3, 2, 1, 0])
                foreign.unlink()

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
        for step in ("shutil.rmtree", "os.unlink", "os.rmdir"):
            with self.subTest(step):
                # A new base per round: a removed folder can stay for a moment.
                self.base = Path(tempfile.mkdtemp(dir=self.tmp)) / "base"  # covered by test_neg_cut_off_deletion_rounds_never_share_a_base
                shutil.copytree(self.template, self.base)
                with patch.object(app_store, step.split(".")[0], wraps=getattr(app_store, step.split(".")[0])) as module:
                    getattr(module, step.split(".")[1]).side_effect = OSError("cut")
                    self.assertEqual(self.prune(3, 2), Pruned((), (self.commits[0],)))
                self.assertEqual(self.listed(), [3, 2, 1])
                self.assertEqual(self.prune(3, 2), Pruned((self.commits[0],), ()))
                self.assertEqual(sorted(os.listdir(self.base)), sorted(self.commits[1:]))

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


class MakeTests(StoreCase):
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
        self.assertEqual(seen, [(step, (), 1) for step in ("export_commit", "_sha256", "dump", "rename")])
        # A killed process cleans nothing up: the leftover is not listed and does not block the next call.
        with patch.object(app_store.os, "rename", side_effect=OSError), patch.object(app_store.shutil, "rmtree"):
            make_copy(self.repo, self.commits[0], base)
        self.assertEqual((list_copies(base), len(os.listdir(base))), ((), 1))
        self.assertIsInstance(make_copy(self.repo, self.commits[0], base), AppCopy)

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
