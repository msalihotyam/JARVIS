"""E7CTL1: Başlat opens the newest main commit out of a stored copy, geri opens the one before it, and the old
copies go only after the new one answers. Real git, app_release, app_home and run records on temp folders; the
processes, the port, the clock and the logon entry are played by World of tests.test_jarvis_ctl."""
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import jarvis_ctl as C  # noqa: E402
from jarvis import app_home, app_release, app_switch, app_version  # noqa: E402
from jarvis.app_store import StoreRefused  # noqa: E402
from jarvis.n6_lease import _locked  # noqa: E402
from tests.test_app_store import commit, git, new_repo  # noqa: E402
from tests.test_face_autostart import FakeReg  # noqa: E402
from tests.test_jarvis_ctl import PARENT, SELF, World, rec  # noqa: E402

LAUNCH = "jarvis/face/launch.py"
PRIVATE = {"data/jarvis.db": b"db", "talk/day.md": b"talk", "talk/state/note.json": b"{}"}


class Case(unittest.TestCase):
    """A main checkout with the commits c[0]..c[4] (HEAD = c[0] until self.land) and a service that is played."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="E7CTL1 ", dir=os.environ["TEMP"])
        cls.addClassCleanup(tmp.cleanup)
        cls.top = Path(tmp.name).resolve()
        cls.template = cls.top / "template"
        new_repo(cls.template)
        git(cls.template, "symbolic-ref", "HEAD", "refs/heads/main")
        cls.c = [commit(cls.template, {LAUNCH: b"# %d\n" % n}) for n in range(5)]
        git(cls.template, "update-ref", "refs/heads/main", cls.c[0])

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="home ", dir=self.top)).resolve() / "main"
        shutil.copytree(self.template, self.root)
        for name, data in PRIVATE.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_bytes(data)
        self.store, self.switch = self.root / C.STORE, self.root / C.SWITCH
        self.w, self.pid, self.up, self.logon = World(), 5000, True, []
        self.w.on_spawn = self.serve

    def tearDown(self):
        self.assertEqual(self.w.errors, [])

    def land(self, n):
        git(self.root, "update-ref", "refs/heads/main", self.c[n])

    def serve(self):
        """What the spawned launcher does: the service registers and records the commit of its folder."""
        if self.service():  # a live service: the launcher only opens a window
            return
        folder = Path(self.w.spawns[-1][1])
        sha = folder.parent.name if folder != self.root else app_version.read_commit(self.root).sha
        self.pid += 1
        self.w.procs[self.pid] = [self.pid * 10, True]
        rec(self.root, "service_host", self.pid, self.pid * 10)
        got = app_version.record(self.root, app_version.Commit(sha), self.pid, self.pid * 10)
        self.assertIs(type(got), app_version.Ok)

    def service(self):
        return self.pid in self.w.procs and self.w.procs[self.pid][1]

    def renew(self, folder):
        self.logon.append(Path(folder))

    def run_cmd(self, *cmd, parent=PARENT, **kw):
        self.w.lines.clear()
        self.w.alerts.clear()
        kw = {"port_up": lambda _port: self.up and self.service(), "renew": self.renew} | kw
        with mock.patch.object(C.os, "getpid", return_value=SELF), \
                mock.patch.object(C.os, "getppid", return_value=parent):
            return C.main([*cmd[:1], "--root", str(self.root), *cmd[1:]], self.w.deps(**kw))

    def opened(self):
        """The commit whose stored copy the last spawn ran from, or "checkout"."""
        argv, cwd = self.w.spawns[-1]
        self.assertEqual(argv, [sys.executable, "-m", "jarvis.face.launch", "--root", str(self.root)])
        folder = Path(cwd)
        if folder == self.root:
            self.assertEqual(self.w.extras[-1], ())
            return "checkout"
        self.assertEqual(folder, self.store / folder.parent.name / "app")
        self.assertEqual(self.w.extras[-1], app_release.ENV)
        return folder.parent.name

    def state(self):
        now = app_switch.read(self.switch)
        return now.active, now.previous, now.held

    def copies(self):
        return {p.name for p in self.store.iterdir() if p.is_dir() and not p.name.startswith(".")}

    def starts(self, *numbers):
        """Başlat after each of these commits landed, the service ended in between."""
        for n in numbers:
            self.land(n)
            self.assertEqual(self.run_cmd("restart"), 0, self.w.lines)
            self.assertEqual(self.opened(), self.c[n])

    def damage(self, n):
        (self.store / self.c[n] / "app" / LAUNCH).write_bytes(b"# broken\n")

    def dead(self, *numbers):
        """The launcher of the copies of these commits starts and ends without a service."""
        bad = {self.c[n] for n in numbers}
        self.w.on_spawn = lambda: None if Path(self.w.spawns[-1][1]).parent.name in bad else self.serve()

    def name(self, n):
        return f"son sağlam sürüm ({self.c[n][:C.SHORT]})"

    def falls(self, n, to):
        """The line of a stored version that did not open, and what opens instead."""
        return f"sürüm ({self.c[n][:C.SHORT]}) açılmadı; {to} açılıyor"

    def private(self):
        """Every file of data and talk: bytes and time."""
        return {p.relative_to(self.root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
                for top in ("data", "talk") for p in (self.root / top).rglob("*") if p.is_file()}


class StartTests(Case):
    def test_neg_failed_copy_opens_the_last_good_version_and_says_so(self):
        self.starts(0)
        self.land(1)
        with mock.patch.object(app_release, "make_copy", return_value=StoreRefused("no_space")):
            self.assertEqual(self.run_cmd("restart"), 0)
        line = f"yeni sürüm hazırlanamadı (no_space); son sağlam sürüm ({self.c[0][:C.SHORT]}) açılıyor"
        self.assertEqual(self.opened(), self.c[0])
        self.assertEqual(self.w.lines.count(line), 1)
        self.assertEqual(self.w.alerts, [line])  # a link has no console: the box says it too
        self.assertEqual(self.state(), (self.c[0], None, None))

    def test_neg_first_switch_that_fails_opens_the_checkout_as_today(self):
        """Nothing is stored yet; each failure gives today's start and one line."""
        for why, patch in (
                ("no_space", mock.patch.object(app_release, "make_copy", return_value=StoreRefused("no_space"))),
                ("PermissionError", mock.patch.object(app_release, "newest", side_effect=PermissionError("C:/secret"))),
                ("no_git", mock.patch.object(app_version, "read_commit", return_value=app_version.Refused("no_git"))),
                ("FileExistsError", None)):
            with self.subTest(why):
                self.setUp()
                before = self.private()
                if patch is None:  # a file lies where the store folder goes
                    self.store.parent.mkdir(parents=True)
                    self.store.write_bytes(b"")
                # serve() needs the commit of the checkout, which the no_git case hides
                self.w.on_spawn = lambda: (setattr(self, "pid", 5001), self.w.procs.update({5001: [50010, True]}),
                                           rec(self.root, "service_host", 5001, 50010))
                with patch or mock.MagicMock():
                    self.assertEqual(self.run_cmd("start"), 0)
                self.assertEqual(self.opened(), "checkout")
                line = f"yeni sürüm hazırlanamadı ({why}); ana klasördeki kod açılıyor"
                self.assertEqual(self.w.lines, [line, "açıldı"])
                self.assertEqual(self.w.alerts, [line])
                self.assertEqual(self.private(), before)
                self.tearDown()

    def test_neg_checkout_not_on_main_makes_no_new_version(self):
        self.starts(0)
        git(self.root, "update-ref", "refs/heads/work", self.c[1])
        git(self.root, "symbolic-ref", "HEAD", "refs/heads/work")
        self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual((self.opened(), self.copies()), (self.c[0], {self.c[0]}))
        self.assertIn(f"ana klasör main dalında değil; kayıtlı sürüm açılıyor ({self.c[0][:C.SHORT]})", self.w.lines)
        self.assertEqual(self.w.alerts, [])

    def test_neg_checkout_not_on_main_and_nothing_stored_opens_as_today(self):
        git(self.root, "symbolic-ref", "HEAD", "refs/heads/work")
        git(self.root, "update-ref", "refs/heads/work", self.c[1])
        self.assertEqual(self.run_cmd("start"), 0)
        self.assertEqual((self.opened(), self.w.lines), ("checkout", ["açıldı"]))
        self.assertFalse(self.store.exists())

    def test_neg_only_a_small_head_file_that_names_main_is_main(self):
        head = self.root / ".git" / "HEAD"
        for raw, want in ((b"ref: refs/heads/main\n", True), (b"ref: refs/heads/main\r\n", True),
                          (b"ref: refs/heads/main2\n", False), (b"ref: refs/heads/\xff\n", False), (b"", False),
                          (self.c[0].encode(), False), (C.MAIN + b"\n" * C.HEAD_CAP, False)):
            with self.subTest(raw[:30]):
                head.write_bytes(raw)
                self.assertIs(C._on_main(self.root), want)
        self.assertFalse(C._on_main(self.root / "nowhere"))

    def test_neg_cleanup_never_runs_before_the_new_version_answers(self):
        self.starts(0, 1, 2)
        before = self.state()
        self.land(3)
        self.up = False  # the process is there, its port is silent
        self.assertEqual(self.run_cmd("restart"), 5)  # c[3], c[2] and the checkout were silent
        self.assertEqual((self.opened(), self.state()), ("checkout", before))
        self.assertEqual(self.copies(), set(self.c[:4]))
        seen = []
        tidy = app_release.tidy
        self.up = True
        self.land(4)  # a version that did not answer is not tried again: a newer one is
        with mock.patch.object(app_release, "tidy", side_effect=lambda *a, **k: (
                seen.append(self.service()), tidy(*a, **k))[1]):
            self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual((self.opened(), seen, self.copies()), (self.c[4], [True], set(self.c[2:5])))

    def test_neg_no_cleanup_when_another_version_answers_or_none_opens(self):
        self.starts(0, 1, 2)
        with mock.patch.object(app_release, "tidy") as tidy:
            self.land(3)
            serve = self.serve

            def older():  # the service that came up runs another commit
                serve()
                app_version.record(self.root, app_version.Commit(self.c[0]), self.pid, self.pid * 10)
            self.w.on_spawn = older
            self.assertEqual(self.run_cmd("restart"), 5)  # E7CTL1FIX2: nor is it the HEAD of the checkout
            self.assertEqual(self.opened(), "checkout")  # neither copy: what answered was not the one it opened
            self.w.on_spawn = None  # no service at all
            self.assertEqual(self.run_cmd("restart"), 5)
            self.w.on_spawn, spawns = lambda: (serve(), self.w.procs[self.pid].__setitem__(1, False)), len(self.w.spawns)
            # the service is gone and something else answers on the port
            self.assertEqual(self.run_cmd("restart", port_up=lambda _port: len(self.w.spawns) > spawns), 7)
        tidy.assert_not_called()

    def test_neg_marker_that_cannot_be_written_leaves_the_logon_entry_alone(self):
        self.starts(0)
        before = list(self.logon)
        self.land(1)
        with mock.patch.object(app_home, "write", return_value=app_home.Refused("locked")):
            self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual((self.logon, self.opened()), (before, self.c[0]))
        self.assertIn(f"yeni sürüm hazırlanamadı (locked); son sağlam sürüm ({self.c[0][:C.SHORT]}) açılıyor",
                      self.w.lines)

    def test_neg_no_cleanup_after_a_failed_logon_step_and_it_is_said(self):
        self.starts(0, 1, 2)
        self.land(3)
        with mock.patch.object(app_release, "tidy") as tidy:
            self.assertEqual(self.run_cmd("restart", renew=lambda _f: app_home.Refused("denied")), 0)
        tidy.assert_not_called()
        self.assertEqual(self.opened(), self.c[3])
        self.assertIn("oturum açılışı kaydı yenilenemedi (denied)", self.w.lines)

    def test_neg_copy_without_a_marker_for_this_home_is_not_opened(self):
        self.starts(0)
        self.land(1)
        other = self.root.parent / "other"
        write = app_home.write
        for home, why in ((other, "marker"), (None, "disk")):
            with self.subTest(why), mock.patch.object(app_home, "write", side_effect=lambda f, home_=home, **k: (
                    write(f, home=home_) if home_ else app_home.Refused("disk"))):
                other.mkdir(exist_ok=True)
                self.assertEqual(self.run_cmd("restart"), 0)
                self.assertNotEqual(self.opened(), self.c[1])
                self.assertTrue(any(x.startswith("yeni sürüm hazırlanamadı (") for x in self.w.lines), self.w.lines)

    def test_neg_cleanup_that_fails_is_said_and_never_an_exit_code(self):
        T = app_release.Tidied
        for got, want in ((app_release.Refused("busy"), ["eski sürümler temizlenemedi (busy)"]),
                          (T(("a",), ("b", "c"), (), ()), ["silinemeyen eski sürüm: 2"]),
                          (T((), (), ("a",), ("b",)), ["silinemeyen yarım klasör: 1"]),
                          (T(("a",), (), ("a",), ()), [])):
            with self.subTest(got), mock.patch.object(app_release, "tidy", return_value=got):
                self.assertEqual(self.run_cmd("restart"), 0)
                self.assertEqual(self.w.lines[self.w.lines.index("açıldı") + 1:], want)

    def test_start_copies_the_newest_commit_activates_and_opens_it(self):
        before = self.private()
        self.starts(0, 1)
        self.assertEqual(self.state(), (self.c[1], self.c[0], None))
        self.assertEqual(self.logon[-1], self.store / self.c[1] / "app")
        self.assertEqual(app_home.find(self.logon[-1]), app_home.Home(self.root, True))
        self.assertEqual(self.private(), before)
        self.assertEqual(self.w.alerts, [])

    def test_live_service_gets_its_window_out_of_its_own_version(self):
        self.starts(0)
        self.land(1)
        self.assertEqual(self.run_cmd("start"), 0)
        self.assertEqual((self.opened(), self.w.lines), (self.c[0], ["zaten çalışıyor", C.OLD_LINE]))
        self.assertEqual(self.copies(), {self.c[0]})
        self.damage(0)  # its copy is not whole any more: the window opens out of the checkout
        self.assertEqual(self.run_cmd("start"), 0)
        self.assertEqual(self.opened(), "checkout")


class BackTests(Case):
    def quiet(self, before, code, line):
        """geri that changes nothing: its code and line, no process ended or started, the switch as it was."""
        spawns, ended, switch = len(self.w.spawns), len(self.w.terminated()), self.switch_bytes()
        self.assertEqual(self.run_cmd("geri"), code)
        self.assertEqual((self.w.lines, self.w.alerts), ([line], [line]))
        self.assertEqual((len(self.w.spawns), len(self.w.terminated())), (spawns, ended))
        self.assertEqual((self.switch_bytes(), self.private()), (switch, before))

    def switch_bytes(self):
        return self.switch.read_bytes() if self.switch.exists() else None

    def test_neg_no_previous_changes_nothing(self):
        none = "önceki sürüm yok, bir şey değişmedi"
        self.quiet(self.private(), 8, none)  # nothing was ever stored
        self.starts(0)
        self.quiet(self.private(), 8, none)  # the first stored version has nothing before it
        self.assertTrue(self.service())
        self.starts(1)
        self.assertEqual(self.run_cmd("geri"), 0)
        self.quiet(self.private(), 8, none)  # one step back, no second one
        self.switch.write_bytes(b"{")
        self.quiet(self.private(), 8, none)

    def test_neg_damaged_previous_is_refused_before_anything_ends(self):
        self.starts(0, 1)
        self.damage(0)
        self.quiet(self.private(), 8, "önceki sürüm bozuk, bir şey değişmedi")
        self.assertTrue(self.service())

    def test_neg_going_back_never_touches_data_or_talk(self):
        self.starts(0, 1)
        before = self.private()
        self.assertTrue(set(PRIVATE) <= set(before))
        self.assertEqual(self.run_cmd("geri"), 0, self.w.lines)
        self.assertEqual(self.opened(), self.c[0])
        self.assertEqual(self.state(), (self.c[0], None, self.c[1]))
        self.assertEqual(self.private(), before)
        self.assertFalse([p for p in ("data", "talk") if (self.store / self.c[0] / "app" / p).exists()])
        self.assertEqual(app_home.find(self.store / self.c[0] / "app"), app_home.Home(self.root, True))

    def late(self, reason):
        """VXBACK1FIX3: app_release.back that runs the step (JARVIS ends there) and is refused after it."""
        def back(store, _switch, *, logon, **_kw):
            self.assertIsNone(logon(Path(store) / self.c[0] / "app"))
            self.assertFalse(self.service())
            return app_release.Refused(reason)
        return mock.patch.object(app_release, "back", side_effect=back)

    def test_neg_back_that_fails_after_the_stop_opens_the_version_he_had(self):
        self.starts(0, 1)
        for reason in ("busy", "disk"):
            with self.subTest(reason), self.late(reason):
                self.assertEqual(self.run_cmd("geri"), 8)
                line = f"önceki sürüme dönülemedi ({reason}); son sağlam sürüm ({self.c[1][:C.SHORT]}) açık"
                self.assertEqual((self.w.lines[-1], self.w.alerts), (line, [line]))
                self.assertEqual((self.opened(), self.service()), (self.c[1], True))
                self.assertEqual(self.state(), (self.c[1], self.c[0], None))

    def test_neg_back_that_fails_and_opens_nothing_never_says_a_version_is_open(self):
        self.starts(0, 1)
        self.w.on_spawn = None
        with self.late("busy"):
            self.assertEqual(self.run_cmd("geri"), 5)
        self.assertNotIn("eldeki sürüm açık", " ".join(self.w.lines))
        self.assertEqual([x for x in self.w.lines if x.endswith(" açık")], [])

    def test_neg_a_damaged_switch_file_has_no_previous_version(self):
        self.starts(0, 1)
        self.switch.write_bytes(b"{")
        spawns = len(self.w.spawns)
        self.assertEqual(self.run_cmd("geri"), 8)
        self.assertEqual((self.w.lines, len(self.w.spawns), self.service()),
                         (["önceki sürüm yok, bir şey değişmedi"], spawns, True))

    def test_neg_back_to_a_copy_whose_marker_names_another_home_opens_the_checkout(self):
        """Only when nothing else is there (E7CTL1FIX): the version he had opens before the checkout."""
        self.starts(0, 1)
        other = self.root.parent / "other"
        other.mkdir()
        real = app_release.back

        def back(*args, **kw):
            got = real(*args, **kw)
            (Path(got.folder) / app_home.MARKER).write_text(json.dumps({"schema": 1, "home": str(other)}))
            return got
        with mock.patch.object(app_release, "back", side_effect=back):
            self.assertEqual(self.run_cmd("geri"), 8)
        self.assertEqual(self.w.lines[-1],
                         f"önceki sürüme dönülemedi (marker); son sağlam sürüm ({self.c[1][:C.SHORT]}) açık")
        self.assertEqual((self.opened(), self.state()), (self.c[1], (self.c[1], self.c[0], None)))

    def test_neg_a_stop_that_fails_keeps_the_version(self):
        self.starts(0, 1)
        spawns, before, logon = len(self.w.spawns), self.switch.read_bytes(), list(self.logon)
        with mock.patch.object(C, "stop", return_value=4):
            self.assertEqual(self.run_cmd("geri"), 4)
        self.assertEqual((self.switch.read_bytes(), self.logon), (before, logon))  # VXBACK1FIX3: written back
        self.assertEqual((len(self.w.spawns), self.state()), (spawns, (self.c[1], self.c[0], None)))

    def test_neg_the_version_that_does_not_open_after_going_back_is_said(self):
        self.starts(0, 1)
        self.w.on_spawn = None
        self.assertEqual(self.run_cmd("geri"), 5)
        self.assertEqual(self.w.alerts, ["servis açılmadı"])

    def test_neg_no_cleanup_after_going_back(self):
        self.starts(0, 1)
        with mock.patch.object(app_release, "tidy") as tidy:
            self.assertEqual(self.run_cmd("geri"), 0)
        tidy.assert_not_called()

    def test_back_renews_the_logon_entry_for_the_old_version_and_says_when_it_cannot(self):
        self.starts(0, 1)
        self.assertEqual(self.run_cmd("geri"), 0)
        self.assertEqual(self.logon[-1], self.store / self.c[0] / "app")
        self.starts(2)
        self.assertEqual(self.run_cmd("geri", renew=lambda _f: app_home.Refused("denied")), 0)
        self.assertIn("oturum açılışı kaydı yenilenemedi (denied)", self.w.lines)
        self.assertEqual(self.opened(), self.c[0])

    def test_back_then_start_stays_on_the_old_version(self):
        self.starts(0, 1)
        self.assertEqual(self.run_cmd("geri"), 0)
        self.assertEqual(self.run_cmd("start"), 0)  # alive: its window only
        self.assertEqual((self.opened(), self.w.lines), (self.c[0], ["zaten çalışıyor", C.HELD_LINE]))
        for cmd in ("restart", "restart"):
            self.assertEqual(self.run_cmd(cmd), 0)
            self.assertEqual(self.opened(), self.c[0])
            self.assertIn(C.HELD_LINE, self.w.lines)
        self.assertEqual(self.run_cmd("stop"), 0)
        self.assertEqual(self.run_cmd("start"), 0)
        self.assertEqual(self.opened(), self.c[0])
        self.assertEqual((self.state(), self.w.alerts), ((self.c[0], None, self.c[1]), []))

    def test_newer_commit_opens_after_going_back(self):
        self.starts(0, 1)
        self.assertEqual(self.run_cmd("geri"), 0)
        self.starts(2)
        self.assertEqual(self.state()[:2], (self.c[2], self.c[0]))
        self.assertNotIn(C.HELD_LINE, self.w.lines)
        self.assertEqual(self.run_cmd("geri"), 0)
        self.assertEqual(self.opened(), self.c[0])

    def test_neg_geri_takes_only_its_own_arguments(self):
        for bad in (("x",), ("--from-window",), ("--from-window", "x"), ("--from-window", "12", "y")):
            with self.subTest(bad):
                self.assertEqual(self.run_cmd("geri", *bad), 2)
        self.assertEqual(self.w.spawns, [])

    def test_geri_out_of_a_window_waits_for_that_window_first(self):
        """The way of the tray: the window asks, starts the command with its pid and closes itself."""
        self.starts(0, 1)
        self.w.procs[700] = [7000, True]
        rec(self.root, "shell", 700, 7000)
        waited = []

        def wait(handle, ms):
            waited.append(self.service())
            self.w.procs[700][1] = False
            return self.w.wait(handle, ms)
        self.assertEqual(self.run_cmd("geri", "--from-window", "700", wait=wait), 0, self.w.lines)
        self.assertEqual(waited[0], True)  # the service still ran while the window was going
        self.assertNotIn(700, self.w.terminated())
        self.assertEqual(self.opened(), self.c[0])


CHECKOUT = "ana klasördeki kod"


class FallBackTests(Case):
    """E7CTL1FIX: the version asked for, the one before it, the checkout; each at most once per command."""

    def test_neg_a_copy_that_does_not_open_falls_back_to_the_checkout_and_is_not_chosen_again(self):
        self.dead(0)
        self.assertEqual(self.run_cmd("start"), 0)
        line = self.falls(0, CHECKOUT)
        self.assertEqual((self.opened(), self.w.lines, self.w.alerts), ("checkout", [line, "açıldı"], [line]))
        self.assertEqual((self.state(), C._failed(self.root)), ((None, None, None), (self.c[0],)))
        spawns = len(self.w.spawns)
        self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual((self.opened(), len(self.w.spawns)), ("checkout", spawns + 1))
        self.assertIn(f"yeni sürüm ({self.c[0][:C.SHORT]}) daha önce açılmadı; {CHECKOUT} açılıyor", self.w.lines)
        self.assertEqual(self.w.alerts, [])
        self.starts(1)  # a newer commit is a new try
        self.assertEqual(self.state(), (self.c[1], None, None))

    def test_neg_a_launcher_that_does_not_start_falls_back_too(self):
        self.starts(0)
        self.land(1)
        real, bad = self.w.spawner, self.c[1]
        self.w.spawner = lambda argv, cwd, extra=(): False if bad in str(cwd) else real(argv, cwd, extra)
        self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual(self.w.lines[-2:], [self.falls(1, self.name(0)), "açıldı"])
        self.assertEqual((self.opened(), self.state()), (self.c[0], (self.c[0], None, None)))

    def test_neg_the_version_before_opens_and_the_dead_one_is_not_met_again(self):
        self.starts(0, 1, 2)
        self.land(3)
        self.dead(3)
        with mock.patch.object(app_release, "tidy") as tidy:
            self.assertEqual(self.run_cmd("restart"), 0)
            self.assertEqual((self.opened(), self.w.alerts), (self.c[2], [self.falls(3, self.name(2))]))
            spawns = len(self.w.spawns)
            self.assertEqual(self.run_cmd("restart"), 0)
        tidy.assert_not_called()
        self.assertEqual((self.opened(), len(self.w.spawns)), (self.c[2], spawns + 1))
        self.assertEqual(self.logon[-1], self.store / self.c[2] / "app")  # Windows opens the good one as well
        self.assertEqual(self.state()[0], self.c[2])

    def test_neg_three_tries_and_no_more(self):
        self.starts(0, 1, 2)
        self.land(3)
        self.dead(1, 2, 3)
        spawns = len(self.w.spawns)
        self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual([Path(cwd).parent.name for _argv, cwd in self.w.spawns[spawns:-1]], [self.c[3], self.c[2]])
        self.assertEqual((self.opened(), self.state()), ("checkout", (None, None, None)))
        self.assertEqual([x for x in self.w.lines if "açılmadı" in x],
                         [self.falls(3, self.name(2)), self.falls(2, CHECKOUT)])

    def test_neg_nothing_opens_keeps_what_was_there(self):
        self.starts(0, 1)
        before = self.switch.read_bytes()
        self.land(2)
        self.w.on_spawn = None
        self.assertEqual(self.run_cmd("restart"), 5)
        self.assertEqual((self.opened(), self.w.lines[-1]), ("checkout", "servis açılmadı"))
        self.assertEqual((self.switch.read_bytes(), C._failed(self.root)), (before, ()))

    def test_neg_a_damaged_active_copy_opens_the_one_before_it_by_its_name(self):
        self.starts(0, 1)
        self.damage(1)
        self.land(2)
        with mock.patch.object(app_release, "newest", return_value=app_release.Refused("disk")):
            self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual((self.opened(), self.w.alerts),
                         (self.c[0], [f"yeni sürüm hazırlanamadı (disk); {self.name(0)} açılıyor"]))

    def test_neg_a_silent_service_that_cannot_be_ended_ends_the_command(self):
        self.starts(0)
        self.land(1)
        serve = self.serve
        for change in ("stubborn", "denied"):
            with self.subTest(change):
                def stuck():
                    serve()
                    getattr(self.w, change).add(self.pid)
                self.w.on_spawn, self.up, spawns = stuck, False, len(self.w.spawns)
                self.assertNotEqual(self.run_cmd("restart"), 0)
                self.assertEqual(len(self.w.spawns), spawns + 1)  # no second one beside it
                self.w.stubborn.clear()
                self.w.denied.clear()

    def test_neg_another_commit_on_the_port_is_no_success(self):
        self.starts(0)
        self.land(1)
        serve = self.serve

        def other():
            serve()
            if self.opened() == self.c[1]:
                app_version.record(self.root, app_version.Commit(self.c[0]), self.pid, self.pid * 10)
        self.w.on_spawn = other
        self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual((self.opened(), self.w.lines[-2:]), (self.c[0], [self.falls(1, self.name(0)), "açıldı"]))

    def test_neg_a_silent_port_is_no_success(self):
        self.starts(0)
        self.land(1)
        self.assertEqual(self.run_cmd("restart", port_up=lambda _port: self.service() and self.opened() != self.c[1]),
                         0)
        self.assertEqual(self.opened(), self.c[0])

    def test_neg_a_service_that_ends_is_not_tidied_behind(self):
        self.starts(0, 1, 2)
        self.land(3)
        spawns, serve = len(self.w.spawns), self.serve

        def ends():
            serve()
            self.w.procs[self.pid][1] = False
        self.w.on_spawn = ends
        with mock.patch.object(app_release, "tidy") as tidy:
            self.assertEqual(self.run_cmd("restart", port_up=lambda _port: len(self.w.spawns) > spawns), 7)
        tidy.assert_not_called()
        self.assertNotIn("açıldı", self.w.lines)

    def test_neg_a_switch_that_cannot_be_put_back_is_said(self):
        self.starts(0)
        self.land(1)
        self.dead(1)
        with mock.patch.object(app_release, "restore", return_value=app_release.Refused("busy")):
            self.assertEqual(self.run_cmd("restart"), 10)
        self.assertEqual(self.opened(), self.c[0])
        self.assertIn("sürüm kaydı yazılamadı (busy)", self.w.lines)

    def test_neg_a_damaged_note_of_failures_counts_as_none(self):
        note = self.root / C.FAILED
        note.parent.mkdir(parents=True, exist_ok=True)
        good = f"{self.c[0]}\n".encode()
        for data in (b"", b"x", good * 9, good + b"z", good[:-1], good.upper().replace(b"\n", b"\r\n"), b"\xff" * 41,
                     b"0" * 5_000_000):
            with self.subTest(data[:50]):
                note.write_bytes(data)
                self.assertEqual(C._failed(self.root), ())
        note.write_bytes(good * 8)
        self.assertEqual(set(C._failed(self.root)), {self.c[0]})
        note.unlink()
        note.mkdir()
        self.assertEqual(C._failed(self.root), ())
        self.starts(0)  # and it opens

    def test_neg_the_note_keeps_the_last_ones_only(self):
        self.switch.parent.mkdir(parents=True, exist_ok=True)
        for n in range(C.FAILED_KEEP + 3):
            C._note_failed(self.root, [f"{n:040x}"], None)
        want = tuple(f"{n:040x}" for n in range(3, C.FAILED_KEEP + 3))
        self.assertEqual(C._failed(self.root), want)
        C._note_failed(self.root, [], want[0])  # it opened
        self.assertEqual(C._failed(self.root), want[1:])


class GeriFallBackTests(Case):
    def test_neg_geri_that_does_not_open_reopens_the_version_he_had(self):
        self.starts(0, 1)
        real, bad = self.w.spawner, self.c[0]
        for how in ("dead", "no start"):
            with self.subTest(how):
                self.dead(0)
                if how == "no start":
                    self.w.spawner = lambda argv, cwd, extra=(): False if bad in str(cwd) else real(argv, cwd, extra)
                self.assertEqual(self.run_cmd("geri"), 8)
                line = f"önceki sürüme dönülemedi (açılmadı); {self.name(1)} açık"
                self.assertEqual((self.w.lines[-1], self.w.alerts), (line, [line]))
                self.assertEqual((self.opened(), self.service()), (self.c[1], True))
                self.assertEqual(self.state(), (self.c[1], self.c[0], None))
                self.assertEqual(self.run_cmd("restart"), 0)
                self.assertEqual((self.opened(), self.w.alerts), (self.c[1], []))

    def test_neg_geri_with_two_dead_versions_opens_the_checkout_by_its_name(self):
        self.starts(0, 1)
        self.dead(0, 1)
        self.assertEqual(self.run_cmd("geri"), 8)
        self.assertEqual((self.opened(), self.w.lines[-1]),
                         ("checkout", f"önceki sürüme dönülemedi (açılmadı); {CHECKOUT} açık"))

    def test_neg_a_dead_version_whose_switch_stayed_is_not_opened_by_the_next_start(self):
        self.starts(0, 1)
        self.dead(0)
        with mock.patch.object(C.app_release, "restore", return_value=C.app_release.Refused("busy")):
            self.assertEqual(self.run_cmd("geri"), 10)
        self.assertEqual((self.opened(), self.state()), (self.c[1], (self.c[0], None, self.c[1])))
        self.w.spawns.clear()
        self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual((self.opened(), len(self.w.spawns)), (self.c[1], 1))
        line = f"sürüm ({self.c[0][:C.SHORT]}) daha önce açılmadı; {self.name(1)} açılıyor"
        self.assertEqual([x for x in self.w.lines if "açılmadı" in x], [line])
        self.assertEqual(self.state(), (self.c[1], None, None))

    def test_neg_a_version_that_loses_its_record_after_geri_is_not_kept(self):
        self.starts(0, 1)
        self.dead(0)
        self.assertEqual(self.run_cmd("geri", port_up=lambda _port: self.opened() == self.c[0]), 7)
        self.assertEqual(self.state(), (self.c[1], self.c[0], None))
        self.assertEqual(self.run_cmd("start"), 0)
        self.assertEqual(self.opened(), self.c[1])

    def test_neg_a_held_version_that_opens_later_no_more_falls_back_to_the_one_he_left(self):
        self.starts(0, 1)
        self.assertEqual(self.run_cmd("geri"), 0)
        self.dead(0)
        self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual((self.opened(), self.state()), (self.c[1], (self.c[1], None, None)))
        self.assertNotIn(C.HELD_LINE, self.w.lines)  # it is not the version before that is open

    def test_neg_an_unrecorded_port_holder_stops_geri_before_the_switch_changes(self):
        self.starts(0, 1)
        before, spawns = self.switch.read_bytes(), len(self.w.spawns)
        self.assertEqual(self.run_cmd("geri", port_up=lambda _port: True), 7)
        self.assertEqual((self.switch.read_bytes(), len(self.w.spawns)), (before, spawns))

    def test_neg_an_older_main_after_geri_keeps_the_held_version_without_a_line(self):
        self.starts(0, 1, 2)
        self.assertEqual(self.run_cmd("geri"), 0)
        tree = git(self.root, "rev-parse", f"{self.c[0]}^{{tree}}").strip()
        aside = git(self.root, "commit-tree", tree, "-p", self.c[0], "-m", "aside").strip()
        for head in (self.c[0], aside):  # older than the version he left, and beside it
            with self.subTest(head[:C.SHORT]):
                git(self.root, "update-ref", "refs/heads/main", head)
                self.assertEqual(self.run_cmd("restart"), 0)
                self.assertEqual((self.opened(), self.state()), (self.c[1], (self.c[1], None, self.c[2])))
                self.assertEqual((self.w.alerts, [x for x in self.w.lines if "hazırlanamadı" in x]), ([], []))
                self.assertIn(C.HELD_LINE, self.w.lines)

    def test_neg_a_held_version_that_does_not_answer_is_never_said_to_be_open(self):
        self.starts(0, 1, 2)
        self.assertEqual(self.run_cmd("geri"), 0)
        serve = self.serve

        def stuck():
            serve()
            self.w.stubborn.add(self.pid)
        self.w.on_spawn, self.up = stuck, False
        self.assertNotEqual(self.run_cmd("restart"), 0)
        self.assertEqual(self.opened(), self.c[1])
        self.assertNotIn(C.HELD_LINE, self.w.lines)


class LineTests(Case):
    """What a start beside a live, older service says: a restart is named only when it opens another version."""

    def says(self, line):
        self.assertEqual(self.run_cmd("start"), 0)
        self.assertEqual(self.w.lines, ["zaten çalışıyor", line])

    def test_neg_off_main_no_restart_is_advised(self):
        self.starts(0)
        git(self.root, "update-ref", "refs/heads/topic", self.c[1])
        git(self.root, "symbolic-ref", "HEAD", "refs/heads/topic")
        with mock.patch.object(C, "_last", return_value=C.Version(self.root, self.c[1])):
            self.says(C.OLD_LINE)  # here a restart opens another one
        self.says(C.OFF_LINE)
        self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual(self.opened(), self.c[0])  # what the line says

    def test_neg_after_geri_a_main_beside_it_is_no_reason_to_restart(self):
        self.starts(0, 1, 2)
        self.assertEqual(self.run_cmd("geri"), 0)
        with mock.patch.object(C, "_last", return_value=C.Version(self.root, self.c[0])):
            self.says(C.OLD_LINE)  # here a restart opens another one
        self.says(C.HELD_LINE)
        self.land(0)
        self.says(C.HELD_LINE)
        self.land(3)
        self.says(C.OLD_LINE)
        self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual(self.opened(), self.c[3])

    def test_neg_a_new_version_that_did_not_open_is_no_reason_to_restart(self):
        self.starts(0)
        self.land(1)
        self.dead(1)
        self.assertEqual(self.run_cmd("restart"), 0)
        self.says(C.FAILED_LINE)

    def test_neg_no_restart_is_advised_that_opens_an_older_version(self):
        self.starts(0, 1)
        self.land(2)
        self.dead(2)
        self.assertEqual(self.run_cmd("restart"), 0)
        with mock.patch.object(C, "_last", return_value=C.Version(self.root, self.c[0])):  # his own copy is damaged
            self.says(C.FAILED_LINE)

    def test_neg_the_window_of_a_version_whose_copy_failed_comes_out_of_the_checkout(self):
        self.dead(0)
        self.assertEqual(self.run_cmd("start"), 0)  # the service of the checkout runs c[0]
        self.assertEqual(self.run_cmd("start"), 0)
        self.assertEqual((self.opened(), self.w.lines), ("checkout", ["zaten çalışıyor"]))


class OneCommandTests(Case):
    """One command of this home at a time, from its first look to the end of tidy."""

    def second(self, cmd):
        """Another process starts ``cmd`` now: it waits on its own played clock and changes nothing."""
        w = World()
        code = C.main([cmd, "--root", str(self.root)], w.deps(port_up=lambda _port: self.service()))
        self.assertEqual((code, w.lines, w.alerts), (9, [C.BUSY_LINE], [C.BUSY_LINE]))
        self.assertEqual((w.spawns, w.terminated(), w.errors), ([], [], []))
        self.assertGreaterEqual(w.t, C.COMMAND_WAIT)
        self.seen.append(cmd)

    def test_neg_two_commands_never_work_at_once(self):
        self.starts(0, 1, 2)
        self.seen = []
        serve, tidy = self.serve, app_release.tidy
        cmds = ("start", "restart", "stop", "geri")

        def opening():
            for cmd in cmds:
                self.second(cmd)
            serve()

        def tidying(*args, **kw):
            for cmd in cmds:
                self.second(cmd)
            return tidy(*args, **kw)
        self.w.on_spawn = opening
        self.land(3)
        with mock.patch.object(app_release, "tidy", side_effect=tidying):
            self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual((self.seen, self.opened()), ([*cmds, *cmds], self.c[3]))
        self.seen = []
        self.assertEqual(self.run_cmd("geri"), 0)
        self.assertEqual((self.seen, self.opened()), ([*cmds], self.c[2]))
        self.seen, end = [], C.stop
        with mock.patch.object(C, "stop", side_effect=lambda *a, **k: (self.second("start"), end(*a, **k))[1]):
            self.assertEqual(self.run_cmd("stop"), 0)
        self.assertEqual((self.seen, self.service()), (["start"], False))

    def test_neg_a_second_command_works_once_the_first_is_done(self):
        folder, w, freed = self.switch.parent, self.w, []
        folder.mkdir(parents=True, exist_ok=True)

        def sleep(seconds):  # the first ends while the second waits
            w.t += seconds
            if not freed and w.t > 5:
                freed.append(first.__exit__(None, None, None))
        first = app_release.command(folder, wait=0)
        self.assertIsNone(first.__enter__())
        self.assertEqual(self.run_cmd("start", sleep=sleep), 0)
        self.assertEqual((len(freed), self.opened()), (1, self.c[0]))

    def test_neg_a_lock_of_a_dead_process_does_not_block(self):
        folder = self.switch.parent
        folder.mkdir(parents=True, exist_ok=True)
        code = ("import os, sys\nfrom jarvis import app_release\n"
                "got = app_release.command(sys.argv[1], wait=0)\n"
                "os._exit(7 if got.__enter__() is None else 1)\n")
        child = subprocess.run([sys.executable, "-c", code, str(folder)], cwd=ROOT, capture_output=True)
        self.assertEqual(child.returncode, 7, child.stderr)
        left = [p for p in folder.iterdir() if p.suffix == ".lock"]
        self.assertEqual(len(left), 1)  # the file of the dead one is still there
        self.assertEqual(self.run_cmd("start"), 0)
        self.assertEqual((self.opened(), self.w.lines), (self.c[0], ["açıldı"]))
        self.assertLess(self.w.t, C.COMMAND_WAIT)
        left[0].write_bytes(b"4711 somebody\n")
        self.assertEqual(self.run_cmd("stop"), 0)

    def test_neg_a_lock_that_cannot_be_made_is_said_and_jarvis_opens(self):
        with mock.patch.object(app_release, "command", lambda *a, **k: contextlib.nullcontext(
                app_release.Refused("lock_linked"))):
            self.assertEqual(self.run_cmd("start"), 0)
        self.assertEqual((self.w.lines[0], self.opened()), ("komut kilidi alınamadı (lock_linked)", self.c[0]))


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class RuleCase(Case):
    """Versions that do not open in one of three ways, and the button of the window that starts the command."""
    HOW = ("gone", "silent", "launcher only")

    def setUp(self):
        super().setUp()
        self.bad, self.how, self.window, self.helper = set(), "gone", 700, 6000
        self.w.on_spawn = self.play

    def play(self):
        if self.opened() not in self.bad or self.how == "silent":
            self.serve()
        elif self.how == "launcher only" and not self.service():
            self.helper += 1
            self.w.procs[self.helper] = [self.helper * 10, True]
            rec(self.root, "launch", self.helper, self.helper * 10)

    def answers(self, _port=None):
        return self.up and self.service() and not (self.how == "silent" and self.opened() in self.bad)

    def run_cmd(self, *cmd, **kw):
        return super().run_cmd(*cmd, **{"port_up": self.answers} | kw)

    def from_window(self, cmd, **kw):
        """A button of the window: the window is the parent of the command, is recorded and closes by itself."""
        self.window += 1
        pid = self.window
        self.w.procs[pid] = [pid * 10, True]
        rec(self.root, "shell", pid, pid * 10)

        def wait(handle, ms):
            self.w.procs[pid][1] = False
            return self.w.wait(handle, ms)
        return self.run_cmd(cmd, "--from-window", str(pid), parent=pid, **{"wait": wait} | kw)

    def check_open(self, what):
        """what answers, alone, and the switch file and the logon entry name it."""
        self.assertEqual((self.opened(), self.answers()), (what, True), self.w.lines)
        alive = [p for p, (_ct, live) in self.w.procs.items() if live]
        self.assertEqual(alive, [self.pid])
        if what == "checkout":
            self.assertEqual(self.state(), (None, None, None))
            self.assertEqual(self.logon[-1], self.root)
        else:
            self.assertEqual(self.state()[0], what)
            self.assertEqual(self.logon[-1], self.store / what / "app")

    def tried(self):
        """The folder of every spawn, as a commit or "checkout"."""
        folders = [Path(cwd) for _argv, cwd in self.w.spawns]
        return ["checkout" if f == self.root else f.parent.name for f in folders]


class WindowTests(RuleCase):
    def test_neg_restart_from_the_window_with_a_dead_new_version_opens_the_old_one(self):
        for self.how in self.HOW:
            with self.subTest(self.how):
                self.setUp_as(self.how)
                self.starts(0)
                self.land(1)
                self.bad = {self.c[1]}
                self.w.spawns.clear()
                self.assertEqual(self.from_window("restart"), 0, self.w.lines)
                self.check_open(self.c[0])
                self.assertEqual(self.tried(), [self.c[1], self.c[0]])
                self.assertIn(self.falls(1, self.name(0)), self.w.lines)

    def test_neg_geri_from_the_window_with_a_dead_old_version_reopens_the_present_one(self):
        for self.how in self.HOW:
            with self.subTest(self.how):
                self.setUp_as(self.how)
                self.starts(0, 1)
                self.bad = {self.c[0]}
                self.w.spawns.clear()
                self.assertEqual(self.from_window("geri"), 8, self.w.lines)
                self.check_open(self.c[1])
                self.assertEqual(self.tried(), [self.c[0], self.c[1]])
                self.assertEqual(self.w.lines[-1], f"önceki sürüme dönülemedi (açılmadı); {self.name(1)} açık")

    def setUp_as(self, how):
        self.setUp()
        self.how = how

    def test_neg_a_parent_that_is_recorded_and_lives_still_stops_the_command(self):
        """Only what ended is known as ended: a live parent is never ended and is no window that closed."""
        self.starts(0)
        self.w.procs[PARENT] = [900, True]
        rec(self.root, "shell", PARENT, 900)
        self.w.spawns.clear()
        self.assertEqual(self.run_cmd("restart"), 4)
        self.assertNotIn(PARENT, self.w.terminated())
        self.assertEqual(self.w.spawns, [])


class AskedCommitTests(RuleCase):
    """VXBACK1FIX2: geri from the question in the window, which named one version by its full commit."""
    OTHER = "şimdi başka bir önceki sürüm var, bir şey değişmedi; istersen yeniden sor"

    def setUp(self):
        super().setUp()
        self.sign, self.waits = self.root / C.SIGN, []

    def ask(self, commit, **kw):
        """Evet: the window waits for the sign, reads it while ctl waits for the window, and closes then."""
        def wait(handle, ms):
            if ms == C.WINDOW_WAIT_MS:  # a wait of 0 ms only asks whether it lives
                self.waits.append(self.sign.read_bytes() if self.sign.is_file() else None)
                self.w.procs[self.window][1] = False
            return self.w.wait(handle, ms)
        self.window += 1
        self.w.procs[self.window] = [self.window * 10, True]
        rec(self.root, "shell", self.window, self.window * 10)
        return self.run_cmd("geri", "--from-window", str(self.window), "--commit", commit,
                            parent=self.window, **{"wait": wait} | kw)

    def refused(self, commit, code, line, **kw):
        """Nothing ended, nothing opened, the same switch file, the window never told to close, one line in one box."""
        before = self.switch.read_bytes()
        alive = [p for p, (_ct, live) in self.w.procs.items() if live]
        self.w.spawns.clear()
        self.assertEqual(self.ask(commit, **kw), code, self.w.lines)
        self.assertEqual((self.w.lines, self.w.alerts), ([line], [line]))
        self.assertEqual((self.waits, self.w.spawns, self.sign.exists()), ([], [], False))
        self.assertEqual([p for p, (_ct, live) in self.w.procs.items() if live], [*alive, self.window])
        self.assertEqual(self.switch.read_bytes(), before)

    def test_neg_another_previous_version_at_the_yes_ends_nothing(self):
        self.starts(0, 1, 2)  # he was asked about 0, another start put 1 there
        for asked in (self.c[0], self.c[2], self.c[3], self.c[1][:7] + "0" * 33, "0" * 40):
            with self.subTest(asked):
                self.refused(asked, 8, self.OTHER)
        self.assertEqual((self.state()[0], self.service()), (self.c[2], True))

    def test_neg_the_version_that_changes_while_geri_waits_for_its_turn_ends_nothing(self):
        """Two at once: the other command holds the lock, makes 1 the version before and lets go."""
        self.starts(0, 1)
        asked, folder, freed = self.c[0], self.switch.parent, []
        first = app_release.command(folder, wait=0)
        self.assertIsNone(first.__enter__())

        def sleep(seconds):
            self.w.t += seconds
            if not freed and self.w.t > 5:
                was = json.loads(self.switch.read_bytes())
                self.switch.write_bytes(json.dumps(was | {"active": self.c[2], "previous": self.c[1]}).encode())
                freed.append(first.__exit__(None, None, None))
        self.w.t = 0
        self.w.spawns.clear()
        self.assertEqual(self.ask(asked, sleep=sleep), 8, self.w.lines)
        self.assertEqual((self.w.lines, self.waits, self.w.spawns), ([self.OTHER], [], []))
        self.assertEqual((len(freed), self.state()[:2]), (1, (self.c[2], self.c[1])))
        self.assertTrue(self.w.procs[self.window][1])

    BUSY = "sürüm kaydı şu an kullanımda, bir şey değişmedi; biraz sonra yeniden dene"

    def nothing_ended(self, code, line, *cmd, **kw):
        """The command without a question: nothing ended, nothing opened, the same switch file, its line said."""
        before = self.switch.read_bytes(), {p: list(v) for p, v in self.w.procs.items()}
        self.w.spawns.clear()
        self.assertEqual(self.run_cmd(*cmd, **kw), code, self.w.lines)
        self.assertEqual((self.w.lines, self.w.spawns), ([line], []))
        self.assertEqual((self.switch.read_bytes(), self.w.procs), before)

    def test_neg_a_switch_that_cannot_be_written_ends_nothing(self):
        self.starts(0, 1)
        line = "sürüm kaydı yazılamıyor, bir şey değişmedi"
        self.switch.chmod(0o444)  # a real read-only file
        try:
            self.refused(self.c[0], 8, line)
            self.nothing_ended(8, line, "geri")
        finally:
            self.switch.chmod(0o666)
        self.w.procs[self.window][1] = False  # the window of the refused question
        self.assertEqual(self.ask(self.c[0]), 0, self.w.lines)  # the same question opens it once it can be written
        self.check_open(self.c[0])

    def test_neg_a_switch_or_store_that_another_holds_ends_nothing(self):
        self.starts(0, 1)
        for held in (self.switch, self.store / app_release._LOCK):
            with self.subTest(held.name), _locked(held) as mine:
                self.assertTrue(mine)
                self.refused(self.c[0], 8, self.BUSY)
                self.nothing_ended(8, self.BUSY, "geri")

    def test_neg_nobody_else_switches_between_the_check_and_the_end(self):
        """A second caller while the window closes: the record is written and held, so nothing can fail after it."""
        self.starts(0, 1)
        seen = []

        def wait(handle, ms):
            if ms == C.WINDOW_WAIT_MS:
                seen.append(app_release.back(self.store, self.switch, home=self.root, wait=0, logon=self.fail))
                seen.append(app_release.restore(self.store, self.switch, app_switch.State(), wait=0))
                self.w.procs[self.window][1] = False
            return self.w.wait(handle, ms)
        self.assertEqual(self.ask(self.c[0], wait=wait), 0, self.w.lines)
        self.assertEqual([getattr(s, "reason", s) for s in seen], ["busy", "busy"])
        self.check_open(self.c[0])

    def test_neg_an_end_that_fails_or_breaks_puts_the_version_back(self):
        self.starts(0, 1)
        before, self.w.spawns, logon = self.switch.read_bytes(), [], list(self.logon)
        for name, fake, code in (("fails", mock.Mock(return_value=4), 4),
                                 ("breaks", mock.Mock(side_effect=ValueError("x")), 1)):
            with self.subTest(name), mock.patch.object(C, "_end", fake):
                try:
                    got = self.ask(self.c[0])
                except ValueError:
                    got = 1  # main() is what turns it into the code
                self.assertEqual((got, fake.call_count), (code, 1))
                self.assertEqual((self.switch.read_bytes(), self.w.spawns, self.logon), (before, [], logon))
                self.assertFalse(any("önceki sürüm" in line for line in self.w.lines), self.w.lines)

    def test_neg_an_unreadable_config_ends_nothing(self):
        self.starts(0, 1)
        config = self.root / "talk" / "state" / "service.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_bytes(b"{")
        self.refused(self.c[0], 3, C.CONFIG_LINE)
        self.nothing_ended(3, C.CONFIG_LINE, "geri")
        self.nothing_ended(3, C.CONFIG_LINE, "restart")
        with mock.patch.object(C, "_wake", lambda root, deps, turn: (C._look(root, deps, turn), True)):
            self.nothing_ended(3, C.CONFIG_LINE, "start")  # a silent service is not ended for nothing either
        config.unlink()
        self.w.procs[self.window][1] = False  # the window of the refused question
        self.assertEqual(self.ask(self.c[0]), 0, self.w.lines)
        self.check_open(self.c[0])

    def test_neg_a_foreign_port_holder_ends_nothing(self):
        self.starts(0, 1)
        line, port = "servis portunu başka bir program tutuyor (pid 4242); çalışan sürüm kapatılmadı", C._config(self.root).port
        asked = []

        def holder(number):
            asked.append(number)
            return 4242
        self.refused(self.c[0], 7, line, port_pid=holder)
        self.nothing_ended(7, line, "geri", port_pid=holder)
        self.nothing_ended(7, line, "restart", port_pid=holder)
        self.nothing_ended(7, line, "start", port_pid=holder, port_up=lambda _p: False)
        self.assertEqual(asked, [port] * 4)

    def test_the_service_of_this_home_holds_its_port_and_geri_goes_on(self):
        self.starts(0, 1)  # every other test has an unknown holder (None), which stops nothing either
        self.assertEqual(self.ask(self.c[0], port_pid=lambda _p: self.pid), 0, self.w.lines)
        self.check_open(self.c[0])

    def test_neg_an_odd_commit_argument_is_refused_before_anything_ends(self):
        self.starts(0, 1)
        good, before = self.c[0], self.switch.read_bytes()
        alive = [p for p, (_ct, live) in self.w.procs.items() if live]
        self.w.spawns.clear()
        window = ("--from-window", "700")
        for bad in (*[(*window, "--commit", c) for c in (
                        "", good[:-1], good + "0", good[:-1] + "G", good[:-1] + "A", good + "\n", " " + good[1:],
                        good[:-1] + "\u0661", "0x" + good[2:], "-" + good[1:], None, 7, good.encode())],
                    ("--commit", good), ("--commit", good, *window), (*window, "--commit"), (*window, good),
                    (*window, "--COMMIT", good), (*window, f"--commit={good}"), (*window, "--commit", good, "x"),
                    (*window, "--commit", good, "--commit", good), ("--from-window", "x", "--commit", good),
                    ("--from-window", "--commit", good)):
            with self.subTest(bad):
                self.assertEqual(self.run_cmd("geri", *bad), 2)
        for cmd in ("start", "stop", "restart", "status"):
            with self.subTest(cmd):
                self.assertEqual(self.run_cmd(cmd, *window, "--commit", good), 2)
        self.assertEqual((self.w.spawns, self.switch.read_bytes(), self.sign.exists()), ([], before, False))
        self.assertEqual([p for p, (_ct, live) in self.w.procs.items() if live], alive)

    def test_neg_no_or_a_damaged_version_before_keeps_the_window(self):
        self.starts(0)
        self.refused(self.c[0], 8, "önceki sürüm yok, bir şey değişmedi")
        self.starts(1)
        self.damage(0)
        self.refused(self.c[0], 8, "önceki sürüm bozuk, bir şey değişmedi")

    def test_neg_what_cannot_be_ended_is_found_while_the_window_is_open(self):
        self.starts(0, 1)
        probe = C._probe

        def no_right_to_end(deps, rec, access):  # it can be looked at, but not ended
            return (None, "erişim yok") if access == C.ACCESS else probe(deps, rec, access)

        for name, fake in (("_look", lambda *a: None), ("_probe", no_right_to_end)):
            with self.subTest(name):
                self.waits.clear()
                with mock.patch.object(C, name, fake):
                    self.assertEqual(self.ask(self.c[0]), 3)
                self.assertEqual((self.waits, self.sign.exists(), self.opened()), ([], False, self.c[1]))
                self.assertTrue(self.w.procs[self.window][1])
        for pid in list(self.w.procs):  # no service of this home runs and something unknown holds the port
            self.w.procs[pid][1] = False
        with mock.patch.object(C, "_unrecorded", return_value=True):
            self.assertEqual(self.ask(self.c[0]), 7)
        self.assertEqual((self.waits, self.sign.exists(), self.state()[0]), ([], False, self.c[1]))
        self.assertTrue(self.w.procs[self.window][1])

    def test_neg_only_the_window_and_ctl_itself_need_no_right_to_be_ended(self):
        turn, closed = mock.Mock(self_pid=2, parent_pid=3), []
        deps = mock.Mock(close_handle=closed.append)
        for pid, probe, code in ((1, None, 0), (2, None, 0), (3, None, 0), (4, None, 3), (4, 77, 0)):
            with self.subTest(pid=pid, probe=probe), \
                    mock.patch.object(C, "_look", return_value=[(mock.Mock(pid=pid, kind="service_host"), True)]), \
                    mock.patch.object(C, "_belirsiz", return_value=3), \
                    mock.patch.object(C, "_probe", return_value=(probe, None if probe else "erişim yok")):
                self.assertEqual(C._can_end(self.root, deps, 1, turn), code)
        self.assertEqual(closed, [77])  # the handle that showed the right is not kept

    def test_neg_a_sign_that_cannot_be_written_ends_nothing(self):
        self.starts(0, 1)
        self.sign.mkdir()
        before = self.switch.read_bytes()
        self.w.spawns.clear()
        self.assertEqual(self.ask(self.c[0]), 8)
        self.assertEqual(self.w.lines, ["pencereye haber verilemedi, bir şey değişmedi"])
        self.assertEqual((self.waits, self.w.spawns, self.switch.read_bytes()), ([], [], before))
        self.assertTrue(self.w.procs[self.window][1])

    def test_the_version_that_the_question_named_opens_and_the_sign_goes(self):
        self.starts(0, 1)
        self.assertEqual(self.ask(self.c[0]), 0, self.w.lines)
        self.assertEqual(len(self.waits), 1)
        self.assertEqual(self.waits[0], f"{self.window} {self.c[0]}\n".encode())
        self.assertFalse(self.sign.exists())
        self.check_open(self.c[0])

    def test_neg_geri_without_a_commit_writes_no_sign(self):
        self.starts(0, 1)
        seen = []

        def wait(handle, ms):
            seen.append(self.sign.exists())
            self.w.procs[self.window][1] = False
            return self.w.wait(handle, ms)
        self.assertEqual(self.from_window("geri", wait=wait), 0, self.w.lines)
        self.assertEqual((set(seen), self.sign.exists()), ({False}, False))
        self.check_open(self.c[0])


class TableTests(RuleCase):
    """THE RULE: who started the command x the command x what fails, and what is open at the end. A window has no
    start button, and a logon runs watch.py of the folder in its entry, never this program: check_open asserts
    that the entry names what is open."""

    def cell(self, by, cmd, fails, how, more=()):
        self.setUp()
        self.how = how
        self.starts(*((0, 1) if cmd == "geri" else (0,)))
        self.land(1)
        if cmd == "start":
            self.assertEqual(self.run_cmd("stop"), 0)
        first, second = (0, 1) if cmd == "geri" else (1, 0)
        self.bad = {self.c[n] for n in (first, second)[:fails]} | set(more)
        self.w.spawns.clear()
        code = self.from_window(cmd) if by == "window" else self.run_cmd(cmd)
        want = [self.c[first], self.c[second], "checkout"]
        self.assertEqual(self.tried(), want[:fails + 1])
        return code, want[fails]

    CELLS = (("link", "start"), ("link", "restart"), ("window", "restart"), ("link", "geri"), ("window", "geri"))

    def test_nothing_fails(self):
        for by, cmd in self.CELLS:
            with self.subTest(by=by, cmd=cmd):
                code, what = self.cell(by, cmd, 0, "gone")
                self.assertEqual(code, 0, self.w.lines)
                self.check_open(what)

    def test_neg_the_version_asked_for_fails(self):
        for by, cmd in self.CELLS:
            for how in self.HOW:
                with self.subTest(by=by, cmd=cmd, how=how):
                    code, what = self.cell(by, cmd, 1, how)
                    self.assertEqual(code, 8 if cmd == "geri" else 0, self.w.lines)
                    self.check_open(what)

    def test_neg_both_stored_versions_fail(self):
        for by, cmd in self.CELLS:
            for how in self.HOW:
                with self.subTest(by=by, cmd=cmd, how=how):
                    code, what = self.cell(by, cmd, 2, how)
                    self.assertEqual(code, 8 if cmd == "geri" else 0, self.w.lines)
                    self.check_open(what)

    def test_neg_nothing_opens_is_said_and_no_entry_names_a_dead_copy(self):
        for by, cmd in self.CELLS:
            with self.subTest(by=by, cmd=cmd):
                code, _what = self.cell(by, cmd, 2, "gone", more=("checkout",))
                self.assertEqual(code, 5, self.w.lines)
                self.assertFalse(self.service())
                self.assertEqual(self.logon[-1], self.root)


class CheckoutTests(RuleCase):
    def test_neg_a_silent_checkout_is_no_success(self):
        for cmd in ("start", "restart"):
            with self.subTest(cmd):
                self.setUp()
                self.how, self.bad = "silent", {self.c[0], "checkout"}
                self.assertEqual(self.run_cmd(cmd), 5, self.w.lines)
                self.assertEqual(self.tried(), [self.c[0], "checkout"])

    def test_neg_a_checkout_service_of_another_commit_is_no_success(self):
        self.bad = {self.c[0]}
        serve = self.serve

        def other():
            serve()
            if self.opened() == "checkout":
                app_version.record(self.root, app_version.Commit(self.c[3]), self.pid, self.pid * 10)
        self.serve = other
        self.assertEqual(self.run_cmd("restart"), 5, self.w.lines)

    def test_a_checkout_whose_service_recorded_no_commit_is_open_when_it_answers(self):
        self.bad = {self.c[0]}
        with mock.patch.object(app_version, "record", return_value=app_version.Ok()):
            self.assertEqual(self.run_cmd("restart"), 0, self.w.lines)
        self.check_open("checkout")

    def test_a_commit_that_lands_while_the_checkout_boots_is_no_failure(self):
        """It lands before the service records the commit, or after that and before the first look."""
        serve = self.serve
        for first in (True, False):
            with self.subTest(before_the_record=first):
                self.setUp()
                self.bad = {self.c[0]}

                def late():
                    lands = self.opened() == "checkout"
                    if lands and first:
                        self.land(1)
                    serve()
                    if lands and not first:
                        self.land(1)
                self.serve = late
                self.assertEqual(self.run_cmd("restart"), 0, self.w.lines)
                self.check_open("checkout")

    def test_neg_after_a_fall_back_to_the_checkout_nothing_names_the_dead_copy(self):
        for cmd in ("restart", "geri"):
            with self.subTest(cmd):
                self.setUp()
                self.starts(0, 1)
                self.bad = {self.c[0], self.c[1]}
                self.assertEqual(self.run_cmd(cmd), 8 if cmd == "geri" else 0)
                self.check_open("checkout")
                self.assertEqual(set(self.copies()) & {p.parent.name for p in self.logon[-1:]}, set())
                self.assertEqual([x for x in self.w.lines if "oturum açılışı" in x], [])
                self.assertEqual(list(self.root.glob("*home*")), [])  # the checkout is never marked as a copy

    def test_neg_an_entry_that_cannot_name_the_checkout_is_said_once(self):
        self.starts(0)
        self.bad = {self.c[0]}

        def renew(folder):
            self.renew(folder)
            return C.autostart.Refused("other") if Path(folder) == self.root else None
        self.assertEqual(self.run_cmd("restart", renew=renew), 0)
        self.assertEqual([x for x in self.w.lines if "oturum açılışı" in x],
                         ["oturum açılışı kaydı yenilenemedi (other)"])

    def test_the_real_entry_step_is_the_one_of_the_folder(self):
        turn, deps = C.Turn(SELF, PARENT), self.w.deps(renew=None)
        with mock.patch.object(C, "_renew_checkout", return_value=None) as mine, \
                mock.patch.object(C.autostart, "renew", return_value=None) as copy:
            self.assertIsNone(C._logon(self.root, deps, turn)(self.root))
            self.assertEqual((mine.call_args.args, copy.call_count), ((self.root,), 0))
            folder = self.store / self.c[0] / "app"
            folder.mkdir(parents=True)
            self.assertIsNone(C._logon(self.root, deps, turn)(folder))
            self.assertEqual((copy.call_args.args, mine.call_count), ((folder,), 1))


class SilentTests(RuleCase):
    def test_neg_a_live_but_silent_service_is_replaced(self):
        self.starts(0)
        old, before = self.pid, self.w.t
        self.w.spawns.clear()
        self.assertEqual(self.run_cmd("start", port_up=lambda _p: self.service() and self.pid != old), 0)
        self.assertEqual(self.w.lines.count(C.SILENT_LINE), 1)
        self.assertGreaterEqual(self.w.t - before, C.START_WAIT)
        self.assertFalse(self.w.procs[old][1])
        self.assertEqual(self.tried(), [self.c[0]])
        self.check_open(self.c[0])

    def test_a_service_that_answers_within_the_wait_is_kept(self):
        self.starts(0)
        old, before = self.pid, self.w.t
        self.w.spawns.clear()
        port = lambda _p: self.service() and self.w.t - before >= C.START_WAIT / 2  # noqa: E731
        self.assertEqual(self.run_cmd("start", port_up=port), 0)
        self.assertEqual((self.tried(), self.pid, self.service()), ([self.c[0]], old, True))  # only its window
        self.assertNotIn(C.SILENT_LINE, self.w.lines)

    def test_a_silent_service_that_ends_by_itself_in_the_wait_is_followed_by_a_new_one(self):
        self.starts(0)
        old = self.pid
        self.w.on_sleep = lambda *_a: self.w.procs[old].__setitem__(1, False)
        self.assertEqual(self.run_cmd("start", port_up=lambda _p: self.service() and self.pid != old), 0)
        self.assertNotIn(C.SILENT_LINE, self.w.lines)
        self.check_open(self.c[0])

    def test_neg_a_silent_service_that_cannot_be_ended_is_no_success(self):
        self.starts(0)
        self.w.spawns.clear()
        self.w.stubborn.add(self.pid)
        self.assertNotIn(self.run_cmd("start", port_up=lambda _p: False), (0, 8, 10))
        self.assertEqual(self.w.spawns, [])

    def test_a_service_whose_port_is_not_known_is_left_alone(self):
        self.starts(0)
        self.w.spawns.clear()
        with mock.patch.object(C, "_config", return_value=None):
            self.assertEqual(self.run_cmd("start", port_up=lambda _p: False), 0)
        self.assertEqual((self.pid, self.service(), self.w.terminated()), (5001, True, []))


class OnceTests(RuleCase):
    def test_neg_a_switch_that_cannot_be_put_back_is_a_failure(self):
        for cmd, by in (("restart", "link"), ("geri", "link"), ("geri", "window")):
            with self.subTest(cmd=cmd, by=by):
                self.setUp()
                self.starts(0, 1)
                self.land(2)
                self.bad = {self.c[2 if cmd == "restart" else 0]}
                with mock.patch.object(C.app_release, "restore", return_value=C.app_release.Refused("busy")), \
                        mock.patch.object(C.app_release, "tidy") as tidy:
                    code = self.from_window(cmd) if by == "window" else self.run_cmd(cmd)
                self.assertEqual(code, 10, self.w.lines)
                self.assertEqual(self.w.lines[-1], "sürüm kaydı yazılamadı (busy)")
                self.assertEqual((self.opened(), self.answers()), (self.c[1], True))
                self.assertEqual(tidy.call_count, 0)

    def test_neg_no_version_is_tried_twice_in_one_command(self):
        for cmd in ("start", "restart", "geri"):
            with self.subTest(cmd):
                self.setUp()
                self.starts(0, 1)
                self.land(2)
                self.bad = {*self.c, "checkout"}
                if cmd == "start":
                    self.assertEqual(self.run_cmd("stop"), 0)
                self.w.spawns.clear()
                self.assertEqual(self.run_cmd(cmd), 5)
                self.assertEqual(len(self.tried()), len(set(self.tried())))
                self.assertEqual(self.tried()[-1], "checkout")

    def test_neg_a_version_that_geri_was_refused_is_not_tried_after_it(self):
        self.starts(0, 1)
        self.bad = {self.c[1]}
        self.w.spawns.clear()
        with BackTests.late(self, "damaged"):
            self.assertEqual(self.run_cmd("geri"), 8)
        self.assertEqual(self.tried(), [self.c[1], "checkout"])
        self.check_open("checkout")

    def test_neg_a_version_noted_as_dead_is_no_fall_back(self):
        self.starts(0, 1)
        self.land(2)
        (self.root / C.FAILED).write_bytes(self.c[1].encode() + b"\n")
        self.bad = {self.c[2]}
        self.w.spawns.clear()
        self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual(self.tried(), [self.c[2], self.c[0]])  # not c[1], the active one
        self.check_open(self.c[0])

    def test_neg_geri_that_was_refused_does_not_open_a_version_noted_as_dead(self):
        self.starts(0, 1)
        (self.root / C.FAILED).write_bytes(self.c[1].encode() + b"\n")
        self.w.spawns.clear()
        with BackTests.late(self, "damaged"):
            self.assertEqual(self.run_cmd("geri"), 8)
        self.assertEqual(self.tried(), ["checkout"])  # neither c[1], noted, nor c[0], refused

    def test_neg_a_refused_entry_is_said_once(self):
        self.starts(0)
        self.land(1)
        self.assertEqual(self.run_cmd("restart", renew=lambda _f: C.app_home.Refused("denied")), 0)
        self.assertEqual(self.opened(), self.c[1])
        self.assertEqual(self.w.lines.count("oturum açılışı kaydı yenilenemedi (denied)"), 1)


class EndedTests(RuleCase):
    """A process known as ended stays ended, also when Windows gives its number to one he may not open."""
    def reuse(self, pid):
        def spawned():
            self.w.denied.add(pid)
            self.play()
        self.w.on_spawn = spawned

    def test_neg_a_number_that_stop_freed_and_another_user_got_stops_nothing(self):
        for cmd in ("restart", "geri"):
            with self.subTest(cmd):
                self.setUp()
                self.starts(0, 1)
                self.land(2)
                self.bad = {self.c[2 if cmd == "restart" else 0]}
                self.reuse(self.pid)
                self.assertEqual(self.run_cmd(cmd), 0 if cmd == "restart" else 8, self.w.lines)
                self.check_open(self.c[1])

    def test_neg_a_number_that_was_free_at_the_first_look_and_another_user_got_stops_nothing(self):
        self.starts(0)
        self.land(1)
        self.bad = {self.c[1]}
        self.w.procs[self.pid][1] = False  # it ended by itself, its record stays
        self.reuse(self.pid)
        self.assertEqual(self.run_cmd("start"), 0, self.w.lines)
        self.check_open(self.c[0])

    def test_neg_a_stop_that_failed_ends_no_record(self):
        self.starts(0)
        self.w.stubborn.add(self.pid)
        over = []
        self.assertEqual(C.stop(self.root, self.w.deps(), self_pid=SELF, parent_pid=PARENT, over=over), 4)
        self.assertEqual(over, [])
        self.w.stubborn.clear()
        self.assertEqual(C.stop(self.root, self.w.deps(), self_pid=SELF, parent_pid=PARENT, over=over), 0)
        self.assertEqual([r.pid for r in over], [self.pid])


class CheckoutEntryTests(unittest.TestCase):
    """_renew_checkout against a registry that is played."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="E7CTL1FIX2 ", dir=os.environ["TEMP"])
        self.addCleanup(tmp.cleanup)
        long = mock.patch.object(C.autostart, "RUN_MAX", 4096)  # TEMP of a run may be long; the limit is
        long.start()                                            # tested in tests/test_face_autostart.py
        self.addCleanup(long.stop)
        self.root, self.python = Path(tmp.name).resolve() / "main", Path(tmp.name).resolve() / "py" / "python.exe"
        self.copy = self.root / C.STORE / ("a" * 40) / "app"
        for file in (self.python, self.python.with_name("pythonw.exe"), self.root / "jarvis/face/watch.py",
                     self.copy / "jarvis/face/watch.py"):
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"")
        self.assertIs(type(app_home.write(self.copy, home=self.root)), app_home.Ok)
        self.mine = C.autostart.command(self.python, root=self.root, code=self.root)
        self.dead = C.autostart.command(self.python, root=self.root, code=self.copy, check=False)
        self.assertEqual([type(self.mine), type(self.dead)], [str, str])

    def reg(self, old, **kw):
        return FakeReg({C.autostart.VALUE_NAME: old}, **kw)

    def value(self, reg):
        return reg.values[C.autostart.VALUE_NAME]

    def reason(self, reg):
        got = C._renew_checkout(self.root, reg)
        return got if got is None else got.reason

    def test_an_entry_of_a_dead_copy_names_the_checkout_again(self):
        reg = self.reg(self.dead)
        self.assertNotEqual(self.dead, self.mine)
        self.assertIsNone(self.reason(reg))
        self.assertEqual(self.value(reg), self.mine)
        reg.fail = "SetValueEx"  # already right: nothing is written
        self.assertIsNone(self.reason(reg))

    def test_neg_no_key_and_no_entry_add_nothing(self):
        for reg in (FakeReg({}), FakeReg({}, key_exists=False)):
            self.assertIsNone(self.reason(reg))
            self.assertEqual(reg.values, {})

    def test_neg_an_entry_of_someone_else_stays(self):
        other = C.autostart.command(self.python, root=self.root.with_name("other"), code=self.copy, check=False)
        for old in (other, "C:\\x.exe", 7, b"x", self.dead + ' "x"', '"a" "b" "c"'):
            with self.subTest(repr(old)[:40]):
                reg = self.reg(old)
                self.assertEqual((self.reason(reg), self.value(reg)), ("other", old))

    def test_neg_a_registry_that_fails_is_a_reason(self):
        for call in ("OpenKey", "QueryValueEx", "SetValueEx"):
            with self.subTest(call):
                reg = self.reg(self.dead, fail=call)
                self.assertEqual((self.reason(reg), self.value(reg)), ("registry_PermissionError", self.dead))

    def test_neg_an_entry_that_changed_meanwhile_is_a_reason(self):
        reg = self.reg(self.dead)
        write = reg.SetValueEx
        reg.SetValueEx = lambda key, name, zero, kind, _data: write(key, name, zero, kind, "x")
        self.assertEqual(self.reason(reg), "changed_meanwhile")

    def test_neg_a_checkout_that_cannot_be_started_is_not_written(self):
        for name, why in ((self.root / "jarvis/face/watch.py", "watch_missing"),
                          (self.python.with_name("pythonw.exe"), "pythonw_missing")):
            with self.subTest(why):
                name.unlink()
                reg = self.reg(self.dead)
                self.assertEqual((self.reason(reg), self.value(reg)), (why, self.dead))
                name.write_bytes(b"")


class LinkTests(unittest.TestCase):
    """The real script on a Desktop and a Programs folder of its own."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        for name in ("Desktop", "Programs"):
            (self.base / name).mkdir()
        self.desk, self.menu = self.base / "Desktop", self.base / "Programs" / C.MENU

    def install(self, script=None):
        def runner(text):
            for name in ("Desktop", "Programs"):
                call = f"[Environment]::GetFolderPath('{name}')"
                self.assertEqual(text.count(call), 1)
                text = text.replace(call, "'" + str(self.base / name).replace("'", "''") + "'")
            self.assertNotIn("GetFolderPath", text)
            return C.run_ps(text)
        world = World()
        code = C.main(["install-shortcuts", "--root", str(ROOT)], world.deps(shortcut_runner=runner))
        self.assertEqual(code, 0, world.lines)
        return world.lines

    def names(self, folder):
        return sorted(p.name for p in folder.iterdir())

    def test_neg_the_way_back_is_in_the_start_menu_folder_and_never_on_the_desktop(self):
        lines = self.install()
        self.assertEqual(self.names(self.desk), ["JARVIS Başlat.lnk"])
        self.assertIn("JARVIS Önceki Sürüm.lnk", self.names(self.menu))
        self.assertEqual(len([x for x in lines if x.startswith("kısayol: ")]), 4)

    def test_neg_a_start_link_he_renamed_is_kept_and_no_second_one_is_made(self):
        self.install()
        mine = self.desk / "JARVIS.lnk"
        (self.desk / "JARVIS Başlat.lnk").rename(mine)
        before = mine.read_bytes()
        lines = self.install()
        self.assertEqual((self.names(self.desk), mine.read_bytes()), (["JARVIS.lnk"], before))
        self.assertIn(f"kısayol zaten var, korundu: {mine}", lines)
        self.assertEqual(len([x for x in lines if x.startswith("kısayol: ")]), 3)

    def test_neg_a_jarvis_link_to_another_program_is_left_alone_and_named(self):
        other = self.desk / "JARVIS.lnk"
        target = self.base / "old.exe"
        target.write_bytes(b"")
        made = C.run_ps("$s=(New-Object -ComObject WScript.Shell).CreateShortcut('"
                        + str(other).replace("'", "''") + "'); $s.TargetPath='"
                        + str(target).replace("'", "''") + "'; $s.Save()")
        self.assertEqual(made[0], 0)
        before = other.read_bytes()
        lines = self.install()
        self.assertEqual(self.names(self.desk), ["JARVIS Başlat.lnk", "JARVIS.lnk"])
        self.assertEqual(other.read_bytes(), before)
        self.assertIn(f"JARVIS adlı başka kısayol, dokunulmadı: {other}", lines)
