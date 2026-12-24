"""E7ROLL1: active, previous and held version. Temp folders only; one test uses real app_store copies."""
import _winapi
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jarvis import app_store, app_switch
from jarvis.app_store import AppCopy, StoreRefused
from jarvis.app_switch import Activated, State, SwitchRefused, activate, go_back, read, release

A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)


def whole(commit):
    return AppCopy(commit, Path("app"), 1)


def damaged(*bad):
    return lambda commit: StoreRefused("changed_file") if commit in bad else whole(commit)


def newer(commit, held):
    return commit > held


class Crash(BaseException):
    """Stands for the end of the process."""


class SwitchCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="E7ROLL1-", dir=os.environ["TEMP"])
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.file = self.tmp / "switch.json"

    def put(self, active, previous=None, held=None):
        self.file.write_text(json.dumps(
            {"schema": 1, "active": active, "previous": previous, "held": held}), encoding="utf-8")
        self.assertEqual(read(self.file), State(active, previous, held))

    def refused(self, answer, reason):
        self.assertEqual(answer, SwitchRefused(reason))

    def unchanged(self, call, reason):
        """The call is refused with this reason and the file keeps its exact bytes."""
        before = self.file.read_bytes()
        self.refused(call(), reason)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertFalse(Path(f"{self.file}.half").exists())


class RefusalTests(SwitchCase):
    def test_neg_no_previous_is_refused_and_state_unchanged(self):
        self.refused(go_back(self.file, whole), "no_previous")
        self.assertFalse(self.file.exists())
        self.put(A)
        self.unchanged(lambda: go_back(self.file, whole), "no_previous")

    def test_neg_previous_failing_its_check_is_refused(self):
        self.put(B, A)
        self.unchanged(lambda: go_back(self.file, damaged(A)), "copy_changed_file")

    def test_neg_a_damaged_version_never_becomes_active(self):
        self.put(A)
        self.unchanged(lambda: activate(self.file, B, damaged(B), newer), "copy_changed_file")
        self.unchanged(lambda: activate(self.file, A, damaged(A), newer), "copy_changed_file")

    def test_neg_only_a_clear_yes_for_this_commit_counts_as_whole(self):
        def fails(_commit):
            raise RuntimeError("private text")

        class Like(AppCopy):
            pass

        self.put(A)
        for check, reason in (
                (lambda _c: True, "copy_check_unclear"),
                (lambda _c: None, "copy_check_unclear"),
                (lambda _c: whole(A), "copy_check_unclear"),
                (lambda c: Like(c, Path("app"), 1), "copy_check_unclear"),
                (lambda _c: StoreRefused("C:\\private\\file"), "copy_check_unclear"),
                (lambda _c: StoreRefused(None), "copy_check_unclear"),
                (None, "copy_check_failed"),
                (fails, "copy_check_failed")):
            with self.subTest(reason=reason):
                self.unchanged(lambda check=check: activate(self.file, B, check, newer), reason)

    def test_neg_held_commit_is_not_chosen_again(self):
        self.put(A, None, B)
        self.unchanged(lambda: activate(self.file, B, whole, lambda _c, _h: True), "held")

    def test_neg_a_commit_not_known_to_be_newer_does_not_end_the_hold(self):
        self.put(A, None, C)
        for answer in (False, None, 1, "yes"):
            with self.subTest(answer=answer):
                self.unchanged(lambda answer=answer: activate(self.file, B, whole, lambda _c, _h: answer),
                               "not_newer_than_held")
        self.unchanged(lambda: activate(self.file, B, whole, None), "not_newer_than_held")

    def test_neg_a_bad_commit_id_is_refused(self):
        self.put(A)
        for commit in ("B" * 40, "b" * 39, "b" * 41, B + "\n", "..", "", None, 7, B.encode()):
            with self.subTest(commit=commit):
                self.unchanged(lambda commit=commit: activate(self.file, commit, whole, newer), "bad_commit")

    def test_neg_release_without_a_hold_is_refused(self):
        self.put(B, A)
        self.unchanged(lambda: release(self.file), "nothing_held")


class FileTests(SwitchCase):
    def every(self, reason, file=None):
        """Every public function refuses with this reason."""
        file = self.file if file is None else file
        for call in (lambda: read(file), lambda: activate(file, D, whole, newer),
                     lambda: go_back(file, whole), lambda: release(file)):
            self.refused(call(), reason)

    def test_neg_broken_state_file_is_refused_not_reset(self):
        good = {"schema": 1, "active": B, "previous": A, "held": None}
        text = json.dumps(good)
        for name, raw in {
                "empty": b"", "cut off": text[:-5].encode(), "not utf-8": b"\xff" + text.encode(),
                "bom": b"\xef\xbb\xbf" + text.encode(), "too long": text.encode() + b" " * 4096,
                "deep": b"[" * 4000, "list": b"[]", "null": b"null",
                "key twice": text.replace("{", '{"active": "%s", ' % C, 1).encode(),
                "key missing": json.dumps({"schema": 1, "active": B, "previous": A}).encode(),
                "key more": json.dumps({**good, "x": 1}).encode(),
                "schema 2": json.dumps({**good, "schema": 2}).encode(),
                "schema true": json.dumps({**good, "schema": True}).encode(),
                "upper case": json.dumps({**good, "active": "B" * 40}).encode(),
                "wrong type": json.dumps({**good, "previous": 7}).encode(),
                "list id": json.dumps({**good, "held": [C]}).encode(),
                "no active": json.dumps({**good, "active": None}).encode(),
                "previous is active": json.dumps({**good, "previous": B}).encode(),
                "held is active": json.dumps({**good, "held": B}).encode(),
                "held is previous": json.dumps({**good, "held": A}).encode()}.items():
            with self.subTest(name):
                self.file.write_bytes(raw)
                self.every("broken_state")
                self.assertEqual(self.file.read_bytes(), raw)

    def test_neg_an_unreadable_file_is_not_an_empty_state(self):
        self.file.mkdir()
        self.every("unreadable")

    def test_neg_crash_between_write_and_replace_keeps_the_old_state(self):
        self.put(B, A)
        before = self.file.read_bytes()
        half = Path(f"{self.file}.half")
        seen = []

        def crash(source, target):
            seen.append((Path(source).read_bytes(), Path(target)))
            raise Crash

        with patch.object(app_switch.os, "replace", crash), \
                patch.object(Path, "unlink"), \
                self.assertRaises(Crash):  # the process ends: nothing is cleaned up
            activate(self.file, C, whole, newer)
        self.assertEqual(json.loads(seen[0][0])["active"], C)  # the new text was complete
        self.assertEqual(seen[0][1], self.file)
        self.assertTrue(half.exists())
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(read(self.file), State(B, A))
        self.assertEqual(activate(self.file, C, whole, newer), Activated(State(C, B), None))
        self.assertFalse(half.exists())

    def test_neg_a_failed_write_is_refused_and_leaves_nothing(self):
        self.put(B, A)
        for name in ("replace", "fsync"):
            with self.subTest(name), patch.object(app_switch.os, name, side_effect=PermissionError("private")):
                self.unchanged(lambda: activate(self.file, C, whole, newer), "not_written")

    def test_non_os_error_from_activation_refused(self):
        errors = (RuntimeError("private"), ValueError("private"), MemoryError(), RecursionError("private"))
        self.put(B, A)
        for name in ("replace", "fsync"):
            for error in errors:
                with self.subTest(name, error=type(error)), patch.object(app_switch.os, name, side_effect=error):
                    self.unchanged(lambda: activate(self.file, C, whole, newer), "not_written")
                    self.unchanged(lambda: go_back(self.file, whole), "not_written")
        self.put(A, None, B)
        with patch.object(app_switch.os, "replace", side_effect=errors[0]):
            self.unchanged(lambda: release(self.file), "not_written")
        with patch.object(app_switch, "_locked", side_effect=errors[0]):
            self.unchanged(lambda: release(self.file), "not_written")

    def test_neg_a_path_object_that_fails_is_a_bad_path(self):
        class Odd(os.PathLike):
            def __fspath__(self):
                raise RuntimeError("private")

        self.every("bad_path", Odd())

    def test_previous_and_held_together_refused(self):
        raw = json.dumps({"schema": 1, "active": C, "previous": B, "held": A}).encode()
        self.file.write_bytes(raw)
        self.every("broken_state")
        self.assertEqual(self.file.read_bytes(), raw)

    def test_neg_a_second_switch_at_the_same_time_is_refused(self):
        self.put(B, A)
        inner = []

        def check(commit):
            inner.append(release(self.file))
            return whole(commit)

        self.assertEqual(go_back(self.file, check), State(A, None, B))
        self.assertEqual(inner, [SwitchRefused("busy")])

    def test_neg_a_path_that_is_not_plain_and_local_is_refused(self):
        for file in ("switch.json", "\\\\host\\share\\switch.json", "\\\\?\\" + str(self.file),
                     str(self.file) + ":x", str(self.file) + "\0", "", None, 7, b"C:\\x"):
            with self.subTest(file=file):
                self.every("bad_path", "" if file is None else file)
        self.refused(read(None), "bad_path")

    def test_neg_a_link_on_the_way_is_refused(self):
        real, link = self.tmp / "real", self.tmp / "link"
        real.mkdir()
        _winapi.CreateJunction(str(real), str(link))
        self.addCleanup(os.rmdir, link)
        self.every("link", link / "switch.json")
        self.every("link", f"{real}\\..\\switch.json")
        self.assertEqual(os.listdir(real), [])

    def test_neg_a_missing_folder_is_refused_and_not_made(self):
        self.every("no_folder", self.tmp / "none" / "switch.json")
        self.assertFalse((self.tmp / "none").exists())


class SwitchTests(SwitchCase):
    def test_reading_without_a_file_is_empty_and_creates_nothing(self):
        self.assertEqual(read(self.file), State())
        self.assertEqual(os.listdir(self.tmp), [])

    def test_activate_keeps_the_version_before_as_the_way_back(self):
        self.assertEqual(activate(self.file, A, whole, newer), Activated(State(A), None))
        self.assertEqual(activate(str(self.file), B, whole, newer), Activated(State(B, A), None))
        self.assertEqual(activate(self.file, C, whole, newer), Activated(State(C, B), None))
        self.assertEqual(read(self.file), State(C, B))

    def test_the_active_version_again_changes_nothing(self):
        for state in ((B, A, None), (A, None, B)):
            with self.subTest(state=state):
                self.put(*state)
                before = self.file.read_bytes()
                with patch.object(app_switch.os, "replace") as written:
                    self.assertEqual(activate(self.file, state[0], whole, newer), Activated(State(*state), None))
                written.assert_not_called()
                self.assertEqual(self.file.read_bytes(), before)

    def test_a_damaged_version_is_never_named_as_the_way_back(self):
        for bad, previous in (((B,), A), ((A, B), None)):
            with self.subTest(bad=bad):
                self.put(B, A)
                self.assertEqual(activate(self.file, C, damaged(*bad), newer),
                                 Activated(State(C, previous), "copy_changed_file"))
                self.assertEqual(read(self.file), State(C, previous))

    def test_activating_the_previous_version_never_names_it_twice(self):
        self.put(B, A)
        self.assertEqual(activate(self.file, A, damaged(B), newer), Activated(State(A), "copy_changed_file"))

    def test_going_back_holds_the_version_it_left(self):
        self.put(B, A)
        self.assertEqual(go_back(self.file, whole), State(A, None, B))
        self.assertEqual(read(self.file), State(A, None, B))

    def test_a_newer_commit_than_the_held_one_ends_the_hold(self):
        self.put(A, None, B)
        asked = []

        def record(commit, held):
            asked.append((commit, held))
            return True

        self.assertEqual(activate(self.file, C, whole, record), Activated(State(C, A), None))
        self.assertEqual(asked, [(C, B)])
        self.assertEqual(read(self.file), State(C, A))

    def test_after_a_release_the_version_may_be_chosen_again(self):
        self.put(A, None, B)
        self.assertEqual(release(self.file), State(A))
        self.assertEqual(activate(self.file, B, whole, newer), Activated(State(B, A), None))

    def test_with_real_copies_and_the_real_check(self):
        repo, base = self.tmp / "repo", self.tmp / "base"
        repo.mkdir()
        base.mkdir()
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="t",
                   GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")

        def git(*args):
            return subprocess.run([shutil.which("git"), "-C", str(repo), *args], env=env,
                                  capture_output=True, check=True).stdout.decode().strip()

        git("init", "-q")
        commits = []
        for text in ("one", "two"):
            (repo / "a.py").write_text(text, encoding="utf-8")
            git("add", "a.py")
            git("commit", "-q", "-m", text)
            commits.append(git("rev-parse", "HEAD"))
            self.assertIs(type(app_store.make_copy(repo, commits[-1], base)), AppCopy)
        old, new = commits

        def check(commit):
            return app_store.check_copy(base, commit)

        self.assertEqual(activate(self.file, old, check, newer), Activated(State(old), None))
        self.assertEqual(activate(self.file, new, check, newer), Activated(State(new, old), None))
        self.refused(activate(self.file, D, check, newer), "copy_no_copy")
        (base / old / "app" / "a.py").write_text("changed", encoding="utf-8")
        self.unchanged(lambda: go_back(self.file, check), "copy_changed_file")
        (base / old / "app" / "a.py").write_text("one", encoding="utf-8")
        self.assertEqual(go_back(self.file, check), State(old, None, new))


if __name__ == "__main__":
    unittest.main()
