"""FUAPP1RL: the first real use of app_store, app_switch, app_home and app_version together.

Each test is one journey of a user, in the order and with the values of the start command (E7REL1): copy the
commit, make it active, mark the home, start, record, ask which version runs. Real git, real folders below TEMP
and, for a cut, a real process that dies in the middle; the only fakes are the service's process numbers.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from jarvis import app_home, app_version
from jarvis.app_store import AppCopy, Pruned, StoreRefused, check_copy, list_copies, make_copy, prune
from jarvis.app_switch import Activated, State, SwitchRefused, activate, go_back, read, release
from jarvis.stage_git import run

ROOT = Path(__file__).resolve().parents[1]
EXTRA = ("app_home.json",)  # what the caller passes: the marker lies in the copy, but not in its list
BORN = 133_000_000_000_000_000  # a process creation time

# argv: the step to die in, main checkout, base, state file, commit. The named call ends the process at once.
CUT = """
import os, shutil, sys
from pathlib import Path
from jarvis import app_home, app_store, app_switch, app_version
step, main, base, file, sha = sys.argv[1:]
owner, name = {"copy": (os, "rename"), "marker": (os, "fsync"), "switch": (os, "replace"),
               "record": (os, "replace"), "tidy": (shutil, "rmtree")}[step]
state, extra = app_switch.read(file), ("app_home.json",)
setattr(owner, name, lambda *args, **kwargs: os._exit(9))
if step == "copy":
    app_store.make_copy(main, sha, base)
elif step == "marker":
    app_home.write(Path(base) / sha / "app", home=main)
elif step == "switch":
    app_switch.activate(file, sha, lambda one: app_store.check_copy(base, one, extra=extra),
                        lambda commit, held: False)
elif step == "record":
    app_version.record(main, app_version.Commit(sha), 100, 1)
else:
    app_store.prune(base, active=state.active, previous=state.previous, extra=extra)
"""
STEPS = ("copy", "marker", "switch", "record", "tidy")


class Stopped(Exception):
    """The start ended before this step."""


def stop_before(step):
    def before(now):
        if now == step:
            raise Stopped
    return before


def git(repo, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="t",
               GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run([shutil.which("git"), "-C", str(repo), *args], env=env,
                          capture_output=True, check=True).stdout.decode().strip()


class Journey(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="FUAPP1RL-", dir=os.environ["TEMP"])
        cls.addClassCleanup(tmp.cleanup)
        cls.top = Path(tmp.name).resolve()
        cls.repo = cls.top / "repo"
        (cls.repo / "jarvis").mkdir(parents=True)
        git(cls.repo, "init", "-q")
        (cls.repo / ".gitignore").write_bytes(b"build/\n")
        cls.commits = []
        for number in range(6):
            (cls.repo / "jarvis" / "a.py").write_bytes(b"print(%d)\n" % number)
            (cls.repo / "\u00e7a\u011f.md").write_bytes(b"x\n")
            git(cls.repo, "add", "-A")
            git(cls.repo, "commit", "-q", "-m", "x")
            cls.commits.append(git(cls.repo, "rev-parse", "HEAD"))

    def setUp(self):
        self.site("main")

    def site(self, name):
        """A main checkout of its own; it stands on the first commit until pull()."""
        self.main = Path(tempfile.mkdtemp(prefix="case-", dir=self.top)) / name
        shutil.copytree(self.repo, self.main)
        self.pull(0)
        self.base, self.file = self.main / "build" / "copies", self.main / "build" / "versions.json"
        self.base.mkdir(parents=True)

    def pull(self, index):
        git(self.main, "checkout", "-q", "--detach", self.commits[index])

    def check(self, commit):
        return check_copy(self.base, commit, extra=EXTRA)

    def newer(self, commit, held):
        run(self.main, "merge-base", "--is-ancestor", held, commit)  # raises when it is not
        return True

    def switch(self, index):
        """Copy a commit when it is not there yet and make it active."""
        made = make_copy(self.main, self.commits[index], self.base)
        self.assertIn(getattr(made, "reason", "made"), ("made", "exists"))
        return activate(self.file, self.commits[index], self.check, self.newer)

    def serve(self, commit, pid):
        """Start the service from a stored copy: mark the home, run its code, record what runs."""
        copy = self.check(commit)
        self.assertEqual(copy.commit, commit)
        marker = app_home.write(copy.folder, home=self.main)
        self.assertEqual(marker, app_home.Ok(str(copy.folder / app_home.MARKER)))
        said = subprocess.run([sys.executable, "-B", "jarvis/a.py"], cwd=copy.folder, capture_output=True, check=True)
        self.record(copy.folder, pid)
        self.assertEqual(self.check(commit), copy)  # a start leaves the copy whole
        return int(said.stdout)

    def record(self, code, pid):
        """What the service does first, knowing nothing but its own code folder: say which version it is."""
        home, commit = app_home.find(code), app_version.read_commit(code)
        self.assertEqual((home, commit), (app_home.Home(self.main, True), app_version.Commit(code.parent.name)))
        self.assertIsInstance(app_version.record(home.path, commit, pid, BORN), app_version.Ok)

    def walk(self, index, pid=100, before=lambda step: None):
        """One whole start that marks the home before it switches; ``before`` may end it -> what the tidying said."""
        commit = self.commits[index]
        before("copy")
        made = make_copy(self.main, commit, self.base)
        self.assertIn(getattr(made, "reason", "made"), ("made", "exists"))
        before("marker")
        self.assertIsInstance(app_home.write(self.base / commit / "app", home=self.main), app_home.Ok)
        before("switch")
        self.assertIsInstance(activate(self.file, commit, self.check, self.newer), Activated)
        before("record")
        self.record(self.base / commit / "app", pid)
        before("tidy")
        return self.tidy()

    def start(self, index, pid=100):
        done = self.switch(index)
        self.assertIsInstance(done, Activated)
        self.assertEqual(self.serve(done.state.active, pid), index)
        return done

    def shown(self, pid=100):
        """What the page says about the running service."""
        return app_version.compare(app_version.read_running(self.main, pid, BORN), app_version.read_commit(self.main))

    def cut(self, step, index):
        """Another process does this step and dies in the middle of it."""
        args = [step, str(self.main), str(self.base), str(self.file), self.commits[index]]
        done = subprocess.run([sys.executable, "-B", "-c", CUT, *args], cwd=ROOT, capture_output=True)
        self.assertEqual(done.returncode, 9, done.stderr)

    def listed(self):
        return [self.commits.index(copy.commit) for copy in list_copies(self.base)]

    def on_disk(self):
        """The version of every folder in the base; a name that is no version stays as it is."""
        names = os.listdir(self.base)
        return sorted((self.commits.index(name) if name in self.commits else name for name in names), key=str)

    def disk(self):
        return {path: path.is_file() and path.read_bytes() for path in (self.file, *self.base.rglob("*"))}

    def tidy(self):
        state = read(self.file)
        return prune(self.base, active=state.active, previous=state.previous, extra=EXTRA)


class FirstUseTests(Journey):
    def test_first_start_runs_the_copy_and_shows_the_same_version(self):
        self.assertEqual(read(self.file), State())
        self.assertEqual(self.start(0), Activated(State(self.commits[0]), None))
        self.assertEqual(self.shown(), app_version.SAME)
        self.assertEqual(self.tidy(), Pruned((), ()))
        self.assertEqual(self.on_disk(), [0])
        self.assertIsInstance(self.check(self.commits[0]), AppCopy)  # running wrote nothing into it

    def test_a_service_from_a_stored_copy_knows_its_commit(self):
        for index in (0, 1):
            self.switch(index)
            code = self.base / self.commits[index] / "app"
            self.assertFalse((code / ".git").exists())
            app_home.write(code, home=self.main)
            self.record(code, 100 + index)
            self.assertEqual(app_version.read_running(self.main, 100 + index, BORN),
                             app_version.Running(self.commits[index], 100 + index, BORN))
        self.assertEqual(self.shown(101), app_version.OLD)  # main still stands on the first commit
        self.pull(1)
        self.assertEqual(self.shown(101), app_version.SAME)

    def test_new_commit_shows_old_until_the_next_start(self):
        self.start(0)
        self.pull(1)
        self.assertEqual(self.shown(), app_version.OLD)
        self.assertEqual(self.start(1, pid=200), Activated(State(self.commits[1], self.commits[0]), None))
        self.assertEqual(read(self.file), State(self.commits[1], self.commits[0]))
        self.assertEqual(self.shown(200), app_version.SAME)
        self.assertEqual(self.shown(100), app_version.UNKNOWN)  # the service that ended

    def test_same_commit_again_changes_nothing(self):
        self.start(0)
        self.pull(1)
        first = self.start(1)
        before = self.disk()
        for pid in (200, 300):
            self.assertEqual(self.start(1, pid=pid), first)
            self.assertEqual(self.tidy(), Pruned((), ()))
            self.assertEqual(self.disk(), before)
            self.assertEqual(self.shown(pid), app_version.SAME)
        self.assertEqual(self.on_disk(), [0, 1])

    def test_damaged_new_copy_leaves_the_last_good_version_running(self):
        self.start(0)
        damaged = make_copy(self.main, self.commits[1], self.base)
        (damaged.folder / "jarvis" / "a.py").write_bytes(b"print(7)\n")
        self.assertEqual(self.switch(1), SwitchRefused("copy_changed_file"))
        self.assertEqual(read(self.file), State(self.commits[0]))
        self.assertEqual(self.serve(self.commits[0], 200), 0)
        # The way out is the next commit.
        self.assertEqual(self.start(2), Activated(State(self.commits[2], self.commits[0]), None))

    def test_going_back_runs_the_version_before_until_a_newer_commit(self):
        self.start(0)
        self.start(1)
        self.pull(1)
        back = State(self.commits[0], None, self.commits[1])
        self.assertEqual(go_back(self.file, self.check), back)
        for pid in (200, 300):  # started again, and again: the older one stays
            self.assertEqual(self.switch(1), SwitchRefused("held"))
            self.assertEqual(read(self.file), back)
            self.assertEqual(self.serve(self.commits[0], pid), 0)
            self.assertEqual(self.shown(pid), app_version.OLD)
        self.assertEqual(go_back(self.file, self.check), SwitchRefused("no_previous"))
        self.assertEqual(self.tidy(), Pruned((), ()))
        self.assertEqual(self.start(2), Activated(State(self.commits[2], self.commits[0]), None))

    def test_version_left_by_going_back_starts_again_after_release(self):
        self.start(0)
        self.start(1)
        go_back(self.file, self.check)
        self.assertEqual(release(self.file), State(self.commits[0]))
        self.assertEqual(self.start(1), Activated(State(self.commits[1], self.commits[0]), None))

    def test_four_old_copies_shrink_to_three_and_the_way_back_still_starts(self):
        for index in range(5):  # nobody tidied up in between
            self.start(index)
        self.assertEqual(self.listed(), [4, 3, 2, 1, 0])
        with open(self.base / self.commits[0] / "app" / "jarvis" / "a.py", "rb"):  # its service still runs
            self.assertEqual(self.tidy(), Pruned((self.commits[1],), (self.commits[0],)))
        self.assertEqual(self.tidy(), Pruned((self.commits[0],), ()))
        self.assertEqual((self.listed(), self.on_disk()), ([4, 3, 2], [2, 3, 4]))
        self.assertEqual(go_back(self.file, self.check), State(self.commits[3], None, self.commits[4]))
        self.assertEqual(self.serve(self.commits[3], 200), 3)

    def test_folder_with_a_space_and_turkish_letters_starts_updates_and_goes_back(self):
        self.site("Yeni Klas\u00f6r \u0130\u015f \u0131\u011f\u00fc\u00e7\u015e")
        self.start(0)
        self.pull(1)
        self.start(1)
        self.assertEqual(self.shown(), app_version.SAME)
        for index in (0, 1):
            named = self.base / self.commits[index] / "app" / "\u00e7a\u011f.md"
            self.assertEqual(named.read_bytes(), b"x\n")
        self.assertEqual(go_back(self.file, self.check).active, self.commits[0])
        self.assertEqual(self.serve(self.commits[0], 200), 0)


class CutOffTests(Journey):
    def test_copy_that_was_cut_off_is_made_again_and_its_rest_goes(self):
        self.start(0)
        self.cut("copy", 1)
        self.assertEqual(self.listed(), [0])  # the half-made one is no version
        rest = [name for name in self.on_disk() if name != 0]
        self.assertEqual(len(rest), 1)  # and no lock file: it went with its process
        self.assertRegex(rest[0], rf"\A\.half-{self.commits[1]}-[0-9a-f]{{8}}\Z")
        self.assertTrue((self.base / rest[0] / "app" / "jarvis" / "a.py").is_file())  # a whole copy in size
        self.assertEqual(self.start(1), Activated(State(self.commits[1], self.commits[0]), None))
        self.assertEqual(self.tidy(), Pruned((), ()))
        self.assertEqual((self.listed(), self.on_disk()), ([1, 0], [0, 1]))

    def test_stopped_between_any_two_steps_the_next_start_opens(self):
        for step in STEPS:
            with self.subTest(step):
                self.site("main")
                self.pull(1)
                self.walk(0)
                with self.assertRaises(Stopped):
                    self.walk(1, before=stop_before(step))
                self.assertEqual(self.walk(1, pid=200), Pruned((), ()))
                self.assertEqual(self.shown(200), app_version.SAME)
                self.assertEqual(read(self.file), State(self.commits[1], self.commits[0]))
                self.assertEqual(self.on_disk(), [0, 1])

    def test_switch_record_or_tidying_that_was_cut_off_opens_next_time(self):
        for step in ("switch", "record", "tidy"):
            with self.subTest(step):
                self.site("main")
                self.pull(5)
                for index in (1, 2, 3):
                    self.walk(index)
                with self.assertRaises(Stopped):
                    self.walk(5, before=stop_before(step))
                self.cut(step, 5)
                self.walk(5, pid=200)
                self.assertEqual(self.shown(200), app_version.SAME)
                self.assertEqual(read(self.file), State(self.commits[5], self.commits[3]))
                self.assertEqual(self.on_disk(), [2, 3, 5])

    def test_restart_after_a_cut_while_the_version_was_switched(self):
        self.start(0)
        make_copy(self.main, self.commits[1], self.base)
        self.cut("switch", 1)
        self.assertEqual(read(self.file), State(self.commits[0]))  # the old state, whole
        self.assertEqual(self.start(1), Activated(State(self.commits[1], self.commits[0]), None))
        self.assertEqual(sorted(path.name for path in self.file.parent.glob("versions.json*")),
                         ["versions.json", "versions.json.lock"])

    def test_restart_after_a_cut_while_the_home_was_marked(self):
        self.switch(0)
        self.cut("marker", 0)
        code = self.base / self.commits[0] / "app"
        self.assertEqual([name for name in os.listdir(code) if name.startswith(app_home.MARKER)], [])  # and no rest
        self.assertEqual(self.check(self.commits[0]).commit, self.commits[0])  # not refused for good
        self.assertEqual(self.start(0), Activated(State(self.commits[0]), None))
        self.assertEqual([name for name in os.listdir(code) if name.startswith(app_home.MARKER)], [app_home.MARKER])
        self.assertEqual(self.shown(), app_version.SAME)

    def test_old_copy_whose_marking_was_cut_off_can_still_be_deleted(self):
        self.switch(0)
        self.cut("marker", 0)
        for index in (1, 2, 3):
            self.start(index)
        self.assertEqual(self.tidy(), Pruned((self.commits[0],), ()))
        self.assertEqual(check_copy(self.base, self.commits[0]), StoreRefused("no_copy"))


if __name__ == "__main__":
    unittest.main()
