"""E7CTL1: Başlat opens the newest main commit out of a stored copy, geri opens the one before it, and the old
copies go only after the new one answers. Real git, app_release, app_home and run records on temp folders; the
processes, the port, the clock and the logon entry are played by World of tests.test_jarvis_ctl."""
import json
import os
import shutil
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
from tests.test_app_store import commit, git, new_repo  # noqa: E402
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

    def run_cmd(self, *cmd, **kw):
        self.w.lines.clear()
        self.w.alerts.clear()
        kw = {"port_up": lambda _port: self.up and self.service(), "renew": self.renew} | kw
        with mock.patch.object(C.os, "getpid", return_value=SELF), \
                mock.patch.object(C.os, "getppid", return_value=PARENT):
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
                self.w.on_spawn = lambda: (self.w.procs.update({5001: [50010, True]}),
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
        self.land(3)
        self.up = False  # the process is there, its port is silent
        self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual(self.opened(), self.c[3])
        self.assertEqual(self.copies(), set(self.c[:4]))
        seen = []
        tidy = app_release.tidy
        self.up = True
        with mock.patch.object(app_release, "tidy", side_effect=lambda *a, **k: (
                seen.append(self.service()), tidy(*a, **k))[1]):
            self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual((seen, self.copies()), ([True], set(self.c[1:4])))

    def test_neg_no_cleanup_when_another_version_answers_or_none_opens(self):
        self.starts(0, 1, 2)
        with mock.patch.object(app_release, "tidy") as tidy:
            self.land(3)
            serve = self.serve

            def older():  # the service that came up runs another commit
                serve()
                app_version.record(self.root, app_version.Commit(self.c[0]), self.pid, self.pid * 10)
            self.w.on_spawn = older
            self.assertEqual(self.run_cmd("restart"), 0)
            self.w.on_spawn = None  # no service at all
            self.assertEqual(self.run_cmd("restart"), 5)
            with mock.patch.object(C, "_answers", return_value=True):  # too late: "servis açılmadı" was said
                self.assertEqual(self.run_cmd("restart"), 5)
        tidy.assert_not_called()

    def test_neg_marker_that_cannot_be_written_leaves_the_logon_entry_alone(self):
        self.starts(0)
        before = list(self.logon)
        self.land(1)
        with mock.patch.object(app_home, "write", return_value=app_home.Refused("locked")):
            self.assertEqual(self.run_cmd("restart"), 0)
        self.assertEqual((self.logon, self.opened()), (before, "checkout"))
        self.assertIn("yeni sürüm hazırlanamadı (locked); ana klasördeki kod açılıyor", self.w.lines)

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

    def test_neg_back_that_fails_after_the_stop_opens_the_version_he_had(self):
        self.starts(0, 1)
        for got in (app_release.Refused("busy"), app_release.Refused("disk")):
            with self.subTest(got), mock.patch.object(app_release, "back", return_value=got):
                self.assertEqual(self.run_cmd("geri"), 8)
                line = f"önceki sürüme dönülemedi ({got.reason}); eldeki sürüm açık"
                self.assertEqual((self.w.lines[-1], self.w.alerts), (line, [line]))
                self.assertEqual((self.opened(), self.service()), (self.c[1], True))
                self.assertEqual(self.state(), (self.c[1], self.c[0], None))

    def test_neg_back_that_fails_and_opens_nothing_never_says_a_version_is_open(self):
        self.starts(0, 1)
        self.w.on_spawn = None
        with mock.patch.object(app_release, "back", return_value=app_release.Refused("busy")):
            self.assertEqual(self.run_cmd("geri"), 5)
        self.assertNotIn("eldeki sürüm açık", " ".join(self.w.lines))

    def test_neg_a_damaged_switch_file_has_no_previous_version(self):
        self.starts(0, 1)
        self.switch.write_bytes(b"{")
        spawns = len(self.w.spawns)
        self.assertEqual(self.run_cmd("geri"), 8)
        self.assertEqual((self.w.lines, len(self.w.spawns), self.service()),
                         (["önceki sürüm yok, bir şey değişmedi"], spawns, True))

    def test_neg_back_to_a_copy_whose_marker_names_another_home_opens_the_checkout(self):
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
        self.assertEqual(self.w.lines[-1], "önceki sürüme dönülemedi (marker); eldeki sürüm açık")
        self.assertEqual(self.opened(), "checkout")

    def test_neg_a_stop_that_fails_keeps_the_version(self):
        self.starts(0, 1)
        spawns = len(self.w.spawns)
        with mock.patch.object(C, "stop", return_value=4), mock.patch.object(app_release, "back") as back:
            self.assertEqual(self.run_cmd("geri"), 4)
        back.assert_not_called()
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


@unittest.skipUnless(sys.platform == "win32", "Windows only")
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
