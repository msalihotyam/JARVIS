"""E7VER1: jarvis/app_version.py - the commit of a checkout, the running record, same / old / unknown.

Every test owns a fresh temp root; only RealGitTests starts git, on a repository it makes there itself.
"""
import json
import ntpath
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import app_version as V
from jarvis import run_registry

A, B = "a1" * 20, "b2" * 20
PID, CT = 1234, 5678
MAIN = "ref: refs/heads/main\n"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="e7ver1 ş ")
        self.addCleanup(shutil.rmtree, self.tmp)  # not ignore_errors: a folder left behind is a failure
        self.root = os.path.join(os.path.realpath(self.tmp), "app")
        os.mkdir(self.root)
        self.file = os.path.join(self.root, "build", "app", "running.json")

    def put(self, name, data):
        path = Path(self.root, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if type(data) is bytes else data.encode("utf-8"))
        return path

    def link(self, target, link):
        """A folder link: a junction on Windows (needs no privilege), a symlink elsewhere."""
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(target, link)
        else:
            os.symlink(target, link, target_is_directory=True)
        self.addCleanup(self.unlink, link)

    @staticmethod
    def unlink(link):
        """Take a folder link away, never its target; nothing to do when the test already did."""
        if os.path.lexists(link):
            (os.rmdir if os.name == "nt" else os.unlink)(link)

    def unknown(self, reason, checkout=None):
        """read_commit refuses for this reason, and compare then says UNKNOWN whatever is running."""
        got = V.read_commit(self.root if checkout is None else checkout)
        self.assertEqual(got, V.Refused(reason))
        self.assertEqual(V.compare(V.Running(A, PID, CT), got), V.UNKNOWN)

    def commit_is(self, sha, checkout=None):
        self.assertEqual(V.read_commit(self.root if checkout is None else checkout), V.Commit(sha))


class ReadCommitTests(Base):
    def test_neg_missing_or_broken_head_is_unknown_not_same(self):
        self.unknown("no .git")
        os.mkdir(os.path.join(self.root, ".git"))
        self.unknown("no HEAD")
        self.put(".git/refs/heads/main", A + "\n")
        for head in ("", "\n", A, A[:-1] + "\n", A + "0\n", A.upper() + "\n", A + "\r\n", A + "\n\n", " " + A + "\n",
                     "0" * 40 + "\n", "ref: refs/heads/main", "ref: refs/heads/main\r\n", "ref:refs/heads/main\n",
                     "REF: refs/heads/main\n", "ref: refs/heads/main\n" + A + "\n", "ref: refs/remotes/origin/main\n",
                     "ref: refs/heads/\n", "ref: refs/heads/.invalid\n", b"\xff\xfe" + A.encode(), b"\0" * 41, A + "x"):
            with self.subTest(head=head):
                self.put(".git/HEAD", head)
                self.unknown("HEAD")
        self.put(".git/HEAD", MAIN)
        self.commit_is(A)  # the same folder with a good HEAD does answer

    def stored(self, sha=A, name="app", body=None):
        """The code folder of a stored copy below a new folder; its list says body."""
        code = Path(tempfile.mkdtemp(dir=os.path.realpath(self.tmp)), sha, name)
        code.mkdir(parents=True)
        if body is not None:
            code.with_name("manifest.json").write_bytes(body)
        return str(code)

    def test_stored_copy_without_git_names_its_own_commit(self):
        good = {"schema": 1, "commit": A, "order": 1, "files": {}}
        self.commit_is(A, self.stored(body=json.dumps(good).encode()))
        for case, body in {
            "other commit": {**good, "commit": B}, "no commit": {"schema": 1}, "schema": {**good, "schema": 2},
            "schema bool": {**good, "schema": True}, "no schema": {"commit": A}, "list": [good], "text": A,
        }.items():
            with self.subTest(case):
                self.unknown("copy list", self.stored(body=json.dumps(body).encode()))
        for body in (b"", b"{", b"\xff\xfe", b"[" * 200_000, b'{"schema": 1, "commit": "%s", "commit": "%s"}' % (
                B.encode(), A.encode())):
            with self.subTest(body=body[:20]):
                self.unknown("copy list", self.stored(body=body))
        self.unknown("no copy list", self.stored())

    def test_broken_manifest_names_no_commit(self):
        good = {"schema": 1, "commit": A, "order": 1, "files": {"jarvis/a.py": "0" * 64}}
        self.commit_is(A, self.stored(body=json.dumps(good).encode()))
        for case, body in {
            "no order": {key: good[key] for key in ("schema", "commit", "files")},
            "no files": {key: good[key] for key in ("schema", "commit", "order")},
            "one more key": {**good, "note": ""}, "order 0": {**good, "order": 0}, "order bool": {**good, "order": True},
            "order text": {**good, "order": "1"}, "files list": {**good, "files": []}, "files null": {**good, "files": None},
            "short hash": {**good, "files": {"a": "0" * 63}}, "long hash": {**good, "files": {"a": "0" * 65}},
            "hash upper": {**good, "files": {"a": "A" * 64}}, "hash number": {**good, "files": {"a": 1}},
            "one bad hash of two": {**good, "files": {"a": "0" * 64, "b": None}},
        }.items():
            with self.subTest(case):
                self.unknown("copy list", self.stored(body=json.dumps(body).encode()))

    def test_file_name_outside_the_copy_names_no_commit(self):
        good = {"schema": 1, "commit": A, "order": 1}
        for name in ("jarvis/a.py", ".github/x.yml", "docs/çalışma notu.md", "a..b/c...d", "a\xa0b"):
            with self.subTest(name):
                self.commit_is(A, self.stored(body=json.dumps({**good, "files": {name: "0" * 64}}).encode()))
        for name in ("", ".", "..", "/", "../outside", "a/../b", "a/..", "./a", "/a", "a/", "a//b", "C:/a", "C:a", "a\\b",
                     "..\\outside", "a.py:stream", "a\0b", "a. ", "a /b", "a./b", ".. /b",
                     "a?b", "a*", "a|b", "a<b", "a>b", 'a"b', "a\x01b", "a\tb", "a\nb", "a\x1fb", "d?/a.py",
                     "a\x7fb", "a\x80b", "a\x85b", "a\x9fb"):
            with self.subTest(name):
                files = {"jarvis/a.py": "0" * 64, name: "0" * 64}
                self.unknown("copy list", self.stored(body=json.dumps({**good, "files": files}).encode()))

    def test_neg_name_of_a_windows_device_names_no_commit(self):
        good = {"schema": 1, "commit": A, "order": 1}
        for name in ("console.py", "nul_test.py", "com10.txt", "com/a.py", "auxiliary/a.py", "a/x.nul", "lpt.txt"):
            with self.subTest(name):
                self.commit_is(A, self.stored(body=json.dumps({**good, "files": {name: "0" * 64}}).encode()))
        for name in ("NUL", "CON.txt", "con", "Aux.py", "prn.tar.gz", "COM1", "lpt9.txt", "com\u00b9", "LPT\u00b3.x", "CONIN$",
                     "conout$.txt", "nul .txt", "nul/a.py", "a/aux/b.py", "jarvis/nul", "a/com3.py"):
            with self.subTest(name):
                files = {"jarvis/a.py": "0" * 64, name: "0" * 64}
                self.unknown("copy list", self.stored(body=json.dumps({**good, "files": files}).encode()))

    def test_neg_commit_that_is_no_text_is_refused(self):
        for commit, sha in ((False, 0), (0, 0), (1, True), (None, None), (b"a", b"a"), ([A], [A])):
            with self.subTest(commit=commit):
                self.assertIsNone(V.copy_list({"schema": 1, "commit": commit, "order": 1, "files": {}}, sha))

    def test_neg_file_name_that_is_no_text_is_refused(self):
        good = {"schema": 1, "commit": A, "order": 1}
        for name in (1, None, True, b"a", ("a",)):
            with self.subTest(name=name):
                self.assertIsNone(V.copy_list({**good, "files": {"a": "0" * 64, name: "0" * 64}}, A))

    def test_neg_manifest_exchanged_for_a_link_after_the_look_is_refused(self):
        body = json.dumps({"schema": 1, "commit": A, "order": 1, "files": {}}).encode()
        code, other = self.stored(body=body), os.path.dirname(self.stored(sha=B, body=body))
        path, target, real = os.path.join(os.path.dirname(code), "manifest.json"), os.path.join(other, "manifest.json"), os.stat

        def followed(name, *args, **kw):  # as if the path were a link to the other file from now on
            return real(target if os.fspath(name) == path else name, *args, **kw)

        def opened(name, *args, **kw):
            return open(target if os.fspath(name) == path else name, *args, **kw)
        with mock.patch.object(V.os, "stat", followed), mock.patch.object(V, "open", opened, create=True):
            self.unknown("file changed", code)
        self.commit_is(A, code)

    def test_linked_manifest_is_refused(self):
        code = self.stored(body=json.dumps({"schema": 1, "commit": A, "order": 1, "files": {}}).encode())
        self.commit_is(A, code)
        path, real = os.path.join(os.path.dirname(code), "manifest.json"), os.lstat

        def linked(mode, attributes):
            def lstat(name, *args, **kw):  # a symlink needs a right that tests may lack
                info = real(name, *args, **kw)
                if os.fspath(name) != path:
                    return info
                return mock.Mock(st_mode=mode or info.st_mode, st_file_attributes=attributes)
            return lstat
        for case, form in {"symlink": (0o120777, 0), "reparse point": (0, stat.FILE_ATTRIBUTE_REPARSE_POINT)}.items():
            with self.subTest(case), mock.patch.object(V.os, "lstat", linked(*form)):
                self.unknown("copy list linked", code)
        with mock.patch.object(V.os, "lstat", side_effect=PermissionError):
            self.assertIs(type(V.read_commit(code)), V.Refused)

    def test_neg_only_a_finished_copy_answers_from_its_list(self):
        for sha, name in ((f".half-{A}-00000000", "app"), (f".old-{A}-00000000", "app"), (A.upper(), "app"),
                          ("0" * 40, "app"), (A[:-1], "app"), (A, "src")):
            with self.subTest(sha=sha, name=name):
                self.unknown("no .git", self.stored(sha, name, json.dumps({"schema": 1, "commit": sha}).encode()))

    def test_neg_a_manifest_with_another_commit_is_refused(self):
        for folder, named in ((A, B), (B, A)):
            with self.subTest(folder=folder[:4]):
                body = {"schema": 1, "commit": named, "order": 1, "files": {}}
                self.unknown("copy list", self.stored(folder, body=json.dumps(body).encode()))
                body["commit"] = folder
                self.commit_is(folder, self.stored(folder, body=json.dumps(body).encode()))

    def test_neg_git_of_a_folder_comes_before_a_list_beside_it(self):
        code = self.stored(body=json.dumps({"schema": 1, "commit": A}).encode())
        os.mkdir(os.path.join(code, ".git"))
        self.unknown("no HEAD", code)

    def test_neg_oversized_copy_list_is_not_read_whole(self):
        code = self.stored(body=json.dumps({"schema": 1, "commit": A}).encode())
        with mock.patch.object(V, "LIST_CAP", 10):
            self.unknown("too large", code)

    def test_neg_branch_name_cannot_leave_the_branch_folder(self):
        self.put(".git/config", A + "\n")
        self.put(".git/refs/heads/x.lock", A + "\n")
        self.put(".git/refs/heads/d/y", A + "\n")
        for name in ("../../config", "d/../d/y", "/d/y", "d//y", "d/", "d\\y", "x.lock", "x.lock/y", "d/.y", "d/y.",
                     "d y", "C:y", "d/y:s", "d/y~1", "ş"):
            with self.subTest(name=name):
                self.put(".git/HEAD", f"ref: refs/heads/{name}\n")
                self.unknown("HEAD")
        self.put(".git/HEAD", "ref: refs/heads/d/y\n")
        self.commit_is(A)

    def test_neg_detached_packed_and_worktree_heads_are_read_or_unknown(self):
        self.put(".git/HEAD", A + "\n")
        self.commit_is(A)  # detached
        self.put(".git/HEAD", MAIN)
        self.unknown("no ref")  # a branch without a commit
        header = "# pack-refs with: peeled fully-peeled sorted \n"
        self.put(".git/packed-refs", f"{header}{B} refs/heads/main2\n{A} refs/heads/main\n^{B}\n{B} refs/tags/ş\n")
        self.commit_is(A)
        self.put(".git/refs/heads/main", B + "\n")
        self.commit_is(B)  # the loose ref is the newer one
        for loose in ("", B, B[:10] + "\n", "ref: refs/heads/other\n", "0" * 40 + "\n"):
            with self.subTest(loose=loose):  # never the older packed value instead
                self.put(".git/refs/heads/main", loose)
                self.unknown("ref")
        os.remove(os.path.join(self.root, ".git", "refs", "heads", "main"))
        good = f"{A} refs/heads/main\n"
        for packed, reason in ((f"{B} refs/heads/other\n", "no ref"), ("", "no ref"),
                               (f"{A} refs/heads/main", "packed-refs"), (f"{good}{B} refs/he", "packed-refs"),
                               (f"{good}{B} refs/heads/main\n", "packed-refs"), (f"{good}junk\n", "packed-refs"),
                               (f"{good}\n", "packed-refs"), (f"{good}# pack-refs with: x\n", "packed-refs"),
                               (good.replace("\n", "\r\n"), "packed-refs"),
                               ("0" * 40 + " refs/heads/main\n", "packed-refs")):
            with self.subTest(packed=packed):
                self.put(".git/packed-refs", packed)
                self.unknown(reason)

    def test_neg_broken_worktree_pointers_are_unknown(self):
        main, tree = os.path.join(self.tmp, "main ş"), self.root
        meta = Path(main, ".git", "worktrees", "app")
        (meta.parents[1] / "refs" / "heads").mkdir(parents=True)
        meta.mkdir(parents=True)
        (meta.parents[1] / "refs" / "heads" / "lane").write_bytes(A.encode() + b"\n")
        (meta / "HEAD").write_bytes(b"ref: refs/heads/lane\n")
        (meta / "commondir").write_bytes(b"../..\n")
        for pointer in (meta.as_posix(), "../main ş/.git/worktrees/app"):  # absolute and relative
            self.put(".git", f"gitdir: {pointer}\n")
            self.commit_is(A, tree)
        good = f"gitdir: {meta.as_posix()}"
        for text, reason in (("", "gitdir"), (good, "gitdir"), (good + "\r\n", "gitdir"), ("gitdir: \n", "gitdir"),
                             (good[8:] + "\n", "gitdir"), (good + "\n\n", "gitdir"), (good + "\0\n", "gitdir"),
                             (b"gitdir: \xff\n", "gitdir"), ("gitdir: //host/share/x\n", "gitdir"),
                             ("gitdir: \\\\host\\share\\x\n", "gitdir"), ("gitdir: \\/host/share\n", "gitdir"),
                             ("gitdir: ../gone\n", "no HEAD")):
            with self.subTest(text=text):
                self.put(".git", text)
                self.unknown(reason, tree)
        self.put(".git", good + "\n")
        for text, reason in (("", "commondir"), ("../..", "commondir"), ("//host/share\n", "commondir"),
                             ("../../gone\n", "no ref")):
            with self.subTest(common=text):
                (meta / "commondir").write_bytes(text.encode())
                self.unknown(reason, tree)
        os.remove(meta / "commondir")
        self.unknown("no ref", tree)
        (meta / "commondir").mkdir()
        self.unknown("not a file", tree)

    def test_neg_oversized_and_unreadable_git_files_are_unknown(self):
        head = self.put(".git/HEAD", MAIN)
        ref = self.put(".git/refs/heads/main", A + "\n")
        os.truncate(ref, V.CAP + 1)
        self.unknown("too large")
        ref.unlink()
        packed = self.put(".git/packed-refs", f"{A} refs/heads/main\n")
        os.truncate(packed, V.PACKED_CAP + 1)  # sparse
        self.unknown("too large")
        packed.unlink()
        ref.mkdir()
        self.unknown("not a file")
        with mock.patch.object(V, "open", side_effect=PermissionError(13, str(head)), create=True):
            self.unknown("read: PermissionError")  # a file that cannot be read is not a missing one

    def test_neg_bad_checkout_argument_is_refused_without_raising(self):
        class Bad:
            def __fspath__(self):
                raise RuntimeError("private text")

        for value in (None, 5, "", ".", "app", b"C:\\x", ["x"], os.fsencode(self.root)):
            with self.subTest(value=value):
                self.assertEqual(V.read_commit(value), V.Refused("root"))
                self.assertEqual(V.record(value, V.Commit(A), PID, CT), V.Refused("root"))
                self.assertEqual(V.read_running(value, PID, CT), V.Refused("root"))
        for got in (V.read_commit(Bad()), V.record(Bad(), V.Commit(A), PID, CT), V.read_running(Bad(), PID, CT)):
            self.assertEqual(got, V.Refused("unexpected: RuntimeError"))
        self.assertIs(type(V.read_commit(self.root + "\0x")), V.Refused)
        self.assertEqual(os.listdir(self.root), [])

    def root_refused(self, value):
        self.assertEqual(V.read_commit(value), V.Refused("root"))
        self.assertEqual(V.record(value, V.Commit(A), PID, CT), V.Refused("root"))
        self.assertEqual(V.read_running(value, PID, CT), V.Refused("root"))

    def test_neg_checkout_root_on_a_share_or_device_path_is_refused(self):
        self.put(".git/HEAD", A + "\n")
        with mock.patch.object(V.os.path, "realpath", side_effect=AssertionError("the path was opened")):
            for value in ("\\\\host\\share\\app", "//host/share/app", "\\/host/share/app", "/\\host\\share\\app",
                          "\\\\?\\" + self.root, "//?/" + self.root, "\\\\.\\" + self.root,
                          "\\\\?\\UNC\\host\\share\\app"):
                with self.subTest(value=value):
                    self.root_refused(value)
        for real in ("\\\\host\\share\\app", "//host/share/app"):  # a mapped drive or a link to a share
            with self.subTest(real=real), mock.patch.object(V.os.path, "realpath", return_value=real):
                self.root_refused(self.root)
        self.commit_is(A)

    def test_neg_pointer_with_a_drive_but_no_root_is_refused(self):
        base = "C:\\app"
        with mock.patch.object(V.os, "path", ntpath):  # the drive rules of Windows on every system
            for text in ("D:meta", "C:meta", "c:meta/x", "D:", "C:", "D:..\\meta", "D:.", "C:../x"):
                with self.subTest(text=text):
                    self.assertIsNone(V._follow(f"gitdir: {text}\n".encode(), b"gitdir: ", base))
            for text, path in (("D:/meta", "D:/meta"), ("D:\\meta", "D:\\meta"), ("meta", "C:\\app\\meta")):
                self.assertEqual(V._follow(f"gitdir: {text}\n".encode(), b"gitdir: ", base), path)
        if os.name == "nt":  # through the public function, on the drive of the checkout itself
            drive = os.path.splitdrive(self.root)[0]
            self.put("meta/HEAD", A + "\n")
            self.put(".git", f"gitdir: {drive}meta\n")
            self.unknown("gitdir")
            self.put(".git", "gitdir: meta\n")
            self.commit_is(A)
            self.put("meta/HEAD", MAIN)
            self.put("meta/commondir", f"{drive}.\n")
            self.unknown("commondir")

    def test_neg_dangling_link_at_the_loose_ref_is_refused(self):
        self.put(".git/HEAD", "ref: refs/heads/lane/x\n")
        self.put(".git/packed-refs", f"{A} refs/heads/lane/x\n")
        self.commit_is(A)
        heads = os.path.join(self.root, ".git", "refs", "heads")
        gone = os.path.join(self.tmp, "gone")
        for name in ("lane", "lane/x"):  # a folder on the way to the ref, then the ref itself
            with self.subTest(name=name):
                link = os.path.join(heads, *name.split("/"))
                os.makedirs(os.path.dirname(link), exist_ok=True)
                os.mkdir(gone)
                self.link(gone, link)
                os.rmdir(gone)
                self.unknown("dangling link")
                self.unlink(link)
        self.commit_is(A)

    def test_neg_head_that_changes_while_the_ref_is_read_is_refused(self):
        self.put(".git/refs/heads/main", A + "\n")
        real = V._read_ref
        for head in ("ref: refs/heads/other\n", B + "\n", ""):
            def switched(common, name, head=head):
                found = real(common, name)
                self.put(".git/HEAD", head)
                return found

            with self.subTest(head=head):
                self.put(".git/HEAD", MAIN)
                with mock.patch.object(V, "_read_ref", side_effect=switched):
                    self.unknown("HEAD changed")
        self.put(".git/HEAD", MAIN)
        self.commit_is(A)


    def test_ref_changed_during_read_refused(self):
        self.put(".git/HEAD", MAIN)
        real = V._read_ref
        for after in (B + "\n", "broken", None):
            def moved(common, name, after=after):
                found = real(common, name)
                if after is None:
                    Path(common, "refs/heads/main").unlink(missing_ok=True)
                else:
                    self.put(".git/refs/heads/main", after)
                return found

            with self.subTest(after=after):
                self.put(".git/refs/heads/main", A + "\n")
                with mock.patch.object(V, "_read_ref", side_effect=moved):
                    self.unknown("ref changed")
        self.put(".git/refs/heads/main", B + "\n")
        self.commit_is(B)

    def test_neg_file_replaced_or_gone_while_it_is_read_is_refused(self):
        self.put(".git/HEAD", MAIN)
        ref = self.put(".git/refs/heads/main", A + "\n")
        stat_now, seen = os.stat, []
        for error in (None, FileNotFoundError()):
            def later(path, *args, error=error, **kw):
                if os.fspath(path) != str(ref):
                    return stat_now(path, *args, **kw)
                seen.append(path)
                if len(seen) % 2:  # the look before the file is opened
                    return stat_now(path, *args, **kw)
                if error:
                    raise error
                return stat_now(ref.parent.parent.parent / "HEAD")

            with self.subTest(error=error), mock.patch.object(V.os, "stat", later):
                self.unknown("file changed")
        self.assertEqual(len(seen), 4)
        self.commit_is(A)


class RecordTests(Base):
    def body(self, **kw):
        return {"schema": 1, "commit": A, "pid": PID, "create_time": CT, "root": self.root, **kw}

    def refused(self, reason, data=None):
        if data is not None:
            self.put("build/app/running.json", data)
        got = V.read_running(self.root, PID, CT)
        self.assertEqual(got, V.Refused(reason))
        self.assertEqual(V.compare(got, V.Commit(A)), V.UNKNOWN)

    def test_neg_forged_or_oversized_record_is_refused(self):
        self.refused("no record")
        good = json.dumps(self.body())
        self.put("build/app/running.json", good)
        self.assertEqual(V.read_running(self.root, PID, CT), V.Running(A, PID, CT))
        for key, reason, values in (
                ("schema", "schema", (True, 1.0, "1", 2, None)),
                ("commit", "commit", (None, 5, [A], "", A[:-1], A + "\n", A.upper(), "0" * 40, "ş" * 40)),
                ("pid", "pid", (True, 1234.0, "1234", 0, 4, -8, 2 ** 32, None)),
                ("create_time", "create_time", (True, 5678.0, "5678", 0, -1, 2 ** 64, None)),
                ("root", "root", (None, 5, [self.root], self.tmp, self.root + os.sep))):
            for value in values:
                with self.subTest(key=key, value=value):
                    self.refused(reason, json.dumps(self.body(**{key: value})))
        self.refused("keys", json.dumps(self.body(extra=1)))
        self.refused("keys", json.dumps({k: v for k, v in self.body().items() if k != "root"}))
        for text in ("[]", "null", "5", '"x"'):
            self.refused("not an object", text)
        for data in (b"", b"{", b"\xff" + good.encode(), good[:-1].encode(), b"[" * 4000,
                     good.replace('"pid"', '"commit": "' + B + '", "pid"')):  # cut off, too deep, a key twice
            self.refused("bad json", data)
        self.refused("bom", V.BOM + good.encode())
        self.refused("too large", good + " " * (V.CAP + 1 - len(good)))

    def test_record_proves_nothing_about_who_wrote_it_and_the_docstring_says_so(self):
        self.assertEqual(V.record(self.root, V.Commit(A), PID, CT), V.Ok(self.file))
        self.put("build/app/running.json", json.dumps(self.body(commit=B)))  # another writer, not record()
        got = V.read_running(self.root, PID, CT)
        self.assertEqual(got, V.Running(B, PID, CT))
        self.assertEqual(V.compare(got, V.Commit(B)), V.SAME)
        self.assertIn("The record proves nothing about who wrote it: anyone who can write that file can name any "
                      "commit.", " ".join(V.__doc__.split()))

    def test_neg_record_of_another_pid_or_create_time_is_unknown(self):
        self.assertEqual(V.record(self.root, V.Commit(A), PID, CT), V.Ok(self.file))
        for pid, created in ((PID + 1, CT), (PID, CT + 1), (CT, PID)):
            with self.subTest(pid=pid, created=created):
                got = V.read_running(self.root, pid, created)
                self.assertEqual(got, V.Refused("other process"))
                self.assertEqual(V.compare(got, V.Commit(A)), V.UNKNOWN)
        for pid, created, reason in ((None, CT, "pid"), (float(PID), CT, "pid"), (PID, None, "create_time"),
                                     (PID, float(CT), "create_time")):
            self.assertEqual(V.read_running(self.root, pid, created), V.Refused(reason))

    def test_neg_bad_values_are_never_recorded(self):
        for commit, pid, created, reason in (
                (V.Refused("HEAD"), PID, CT, "commit"), (A, PID, CT, "commit"), (None, PID, CT, "commit"),
                (V.Commit(None), PID, CT, "commit"), (V.Commit("x"), PID, CT, "commit"),
                (V.Commit(A), True, CT, "pid"), (V.Commit(A), 4, CT, "pid"), (V.Commit(A), PID, 0, "create_time")):
            with self.subTest(commit=commit, pid=pid, created=created):
                self.assertEqual(V.record(self.root, commit, pid, created), V.Refused(reason))
        self.assertEqual(os.listdir(self.root), [])
        with mock.patch.object(V, "CAP", 10):  # what could not be read back is not written
            self.assertEqual(V.record(self.root, V.Commit(A), PID, CT), V.Refused("too large"))
        self.assertEqual(os.listdir(self.root), [])

    def test_neg_failed_write_keeps_the_old_record_and_leaves_no_tmp(self):
        V.record(self.root, V.Commit(A), PID, CT)
        with mock.patch.object(V.os, "replace", side_effect=PermissionError(13, self.root)):
            self.assertEqual(V.record(self.root, V.Commit(B), PID + 1, CT), V.Refused("write: PermissionError"))
        self.assertEqual(os.listdir(os.path.dirname(self.file)), ["running.json"])
        self.assertEqual(V.read_running(self.root, PID, CT), V.Running(A, PID, CT))
        self.assertEqual(V.read_running(self.root, PID + 1, CT), V.Refused("other process"))

    def test_neg_linked_record_folder_is_refused(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        os.mkdir(os.path.join(self.root, "build"))
        self.link(outside, os.path.join(self.root, "build", "app"))
        self.assertEqual(V.record(self.root, V.Commit(A), PID, CT), V.Refused("link"))
        self.assertEqual(os.listdir(outside), [])
        Path(outside, "running.json").write_text(json.dumps(self.body()), encoding="utf-8")
        self.refused("link")

    def test_neg_link_put_in_after_the_first_check_is_refused(self):
        outside, folder = os.path.join(self.tmp, "outside"), os.path.dirname(self.file)
        os.makedirs(outside)
        os.mkdir(os.path.dirname(folder))
        read = V._read

        with mock.patch.object(V.os, "makedirs", side_effect=lambda path, exist_ok: self.link(outside, path)):
            self.assertEqual(V.record(self.root, V.Commit(A), PID, CT), V.Refused("link"))
        self.assertEqual(os.listdir(outside), ["running.json"])  # the write went through the link, and says so
        self.unlink(folder)

        def swapped(path, cap):
            self.link(outside, folder)
            return read(path, cap)

        with mock.patch.object(V, "_read", side_effect=swapped):
            self.refused("link")

    def test_link_placed_during_read_refused(self):
        """The link is there only while the file is opened: both looks at the path find the real folder."""
        folder = os.path.dirname(self.file)
        outside, aside = os.path.join(self.tmp, "outside"), os.path.join(self.tmp, "aside")
        os.makedirs(outside)
        Path(outside, "running.json").write_text(json.dumps(self.body(commit=B)), encoding="utf-8")
        self.put("build/app/running.json", json.dumps(self.body()))

        link = os.path.join(self.tmp, "link")
        self.link(outside, link)

        def through_link(path, mode):
            os.rename(folder, aside)
            os.rename(link, folder)
            src = open(path, mode)
            os.rename(folder, link)
            os.rename(aside, folder)
            return src

        with mock.patch.object(V, "open", through_link, create=True):
            self.assertEqual(V.read_running(self.root, PID, CT), V.Refused("file changed"))
        self.assertEqual(V.read_running(self.root, PID, CT), V.Running(A, PID, CT))

    def test_neg_tmp_file_that_cannot_be_created_is_a_write_refusal(self):
        with mock.patch.object(V, "open", side_effect=PermissionError(13, self.root), create=True):
            self.assertEqual(V.record(self.root, V.Commit(A), PID, CT), V.Refused("write: PermissionError"))
        self.assertEqual(os.listdir(os.path.dirname(self.file)), [])

    def test_record_does_not_disturb_the_process_registry(self):
        self.assertEqual(run_registry.register(self.root, "watch", pid=PID, create_time=CT).__class__, V.Ok)
        self.assertEqual(V.record(self.root, V.Commit(A), PID, CT), V.Ok(self.file))
        self.assertEqual([r.kind for r in run_registry.read_all(self.root).records], ["watch"])


class CompareTests(Base):
    def test_same_and_old_are_told_apart(self):
        self.put(".git/HEAD", MAIN)
        self.put(".git/refs/heads/main", A + "\n")
        V.record(self.root, V.read_commit(self.root), PID, CT)
        running = V.read_running(self.root, PID, CT)
        self.assertEqual(V.compare(running, V.read_commit(self.root)), V.SAME)
        self.put(".git/refs/heads/main", B + "\n")
        self.assertEqual(V.compare(running, V.read_commit(self.root)), V.OLD)

    def test_neg_compare_never_calls_two_bad_values_same(self):
        for running, commit in ((None, None), (A, A), (V.Refused("x"), V.Refused("x")), (V.Commit(A), V.Commit(A)),
                                (V.Running(A, PID, CT), A), (A, V.Commit(A)),
                                (V.Running(None, PID, CT), V.Commit(None)), (V.Running("", PID, CT), V.Commit("")),
                                (V.Running("x", PID, CT), V.Commit(A)), (V.Running(A, PID, CT), V.Commit([]))):
            with self.subTest(running=running, commit=commit):
                self.assertEqual(V.compare(running, commit), V.UNKNOWN)

    def test_neg_hand_built_running_with_odd_fields_is_unknown(self):
        for pid, created in ((True, 0), (True, CT), (PID, 0), (PID, True), ("1234", CT), (float(PID), CT), (0, CT),
                             (4, CT), (2 ** 32, CT), (None, None), (PID, "5678"), (PID, 2 ** 64), (PID, [CT])):
            with self.subTest(pid=pid, created=created):
                self.assertEqual(V.compare(V.Running(A, pid, created), V.Commit(A)), V.UNKNOWN)
                self.assertEqual(V.compare(V.Running(A, pid, created), V.Commit(B)), V.UNKNOWN)
        self.assertEqual(V.compare(V.Running(A, PID, CT), V.Commit(A)), V.SAME)


class RealGitTests(Base):
    def git(self, *args, cwd=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                              cwd=cwd or self.root, env=env, capture_output=True, text=True, timeout=60, check=True)
        return done.stdout.strip()

    def unlock(self):
        """git's object files are read-only, and Windows does not delete those."""
        for path in Path(self.root, ".git", "objects").rglob("*"):
            if path.is_file():
                path.chmod(stat.S_IREAD | stat.S_IWRITE)

    def test_files_written_by_git_itself_are_read(self):
        self.addCleanup(self.unlock)
        self.git("init", "-q", "-b", "main")
        self.unknown("no ref")
        self.git("commit", "-q", "--allow-empty", "-m", "one")
        first = self.git("rev-parse", "HEAD")
        self.commit_is(first)
        self.git("pack-refs", "--all")
        self.assertFalse(os.path.exists(os.path.join(self.root, ".git", "refs", "heads", "main")))
        self.commit_is(first)
        tree = os.path.join(self.tmp, "tree ş")
        self.git("worktree", "add", "-q", "-b", "worktree-E7/x.1", tree)
        self.git("commit", "-q", "--allow-empty", "-m", "two", cwd=tree)
        second = self.git("rev-parse", "HEAD", cwd=tree)
        self.assertNotEqual(first, second)
        self.commit_is(second, tree)
        self.commit_is(first)
        self.git("checkout", "-q", "--detach", first, cwd=tree)
        self.commit_is(first, tree)


if __name__ == "__main__":
    unittest.main()
