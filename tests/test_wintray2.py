"""WINTRAY2: JARVIS as a tray app - close hides, the tray shows or quits, a second start only shows the first.

Offscreen Qt; the tray icon is built but never shown; a second shell is a hermetic subprocess on a temp root.
Any import order works: one process has one Qt application, so when another test module already made a plain
QGuiApplication here, the cases that build a QMenu (needs_widgets) each run in a python of their own.
"""
import ast
import contextlib
import gc
import io
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"          # never a real window, whatever the caller has set
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtWidgets import QApplication, QSystemTrayIcon  # noqa: E402

APP = QApplication.instance() or QApplication([])

from PySide6.QtCore import SIGNAL, QLockFile, Qt  # noqa: E402
from PySide6.QtGui import QIcon, QImage, QWindow  # noqa: E402
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402

import jarvis.face.tray as tray  # noqa: E402
from jarvis.face import hotkey, port, shell  # noqa: E402
from tests import test_face_dicthide as dicthide  # noqa: E402  module alias, as below
from tests import test_face_shell2 as shell2  # noqa: E402  module alias: its TestCase is not collected twice
from tests import test_winclose2 as W  # noqa: E402
from tests.helpers import CHECK_FLOOR_MS, wait_until  # noqa: E402
from tests.test_face_shell import _import_ok  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
FACE = Path(shell.__file__).resolve().parent
NET_BANNED = ("QTcpServer", "QTcpSocket", "QUdpSocket", "QNetworkAccessManager")
NET_EXEMPT = {"pair_form.py", "wire.py", "board_view.py"}   # CK07: their own pairing/wire words, not QtNetwork


def child(code, root):
    """A second python on the same temp root; it speaks only on stdout."""
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONPATH=str(REPO))
    return subprocess.Popen([sys.executable, "-c", textwrap.dedent(code), str(root)], cwd=str(REPO), env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)


def alone(*args):
    """A python of its own from the repo root, run to its end: (exit code, stderr)."""
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONPATH=str(REPO))
    proc = subprocess.run([sys.executable, *args], cwd=str(REPO), env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                          timeout=300)
    return proc.returncode, proc.stderr


def own_id(case):
    """case.id() as an import of this module has it, also when the file itself is run (__main__)."""
    return case.id().replace("__main__.", "tests.test_wintray2.", 1)


def needs_widgets(cls):
    """cls itself on a QApplication; else the same test ids, each run in a python where this module comes first."""
    if isinstance(APP, QApplication):
        return cls

    def run_alone(self):
        code, err = alone("-m", "unittest", own_id(self))
        self.assertEqual(0, code, err)
        self.assertRegex(err, r"(?m)^Ran 1 test in .*\n\nOK$")                 # a skip would say "OK (skipped=1)"
    names = unittest.defaultTestLoader.getTestCaseNames(cls)
    return type(cls.__name__, (unittest.TestCase,), {"__module__": cls.__module__, "__doc__": cls.__doc__,
                                                     **{name: run_alone for name in names}})


def line(proc, seconds=60):
    """The child's next line; a child that stays silent is ended, so the read ends too."""
    watch = threading.Timer(seconds, proc.kill)
    watch.start()
    try:
        return proc.stdout.readline().strip()
    finally:
        watch.cancel()


def tell(proc):
    """One line to the child, its answer back."""
    proc.stdin.write("\n")
    proc.stdin.flush()
    return line(proc)


NOTE = "face-shell.show"

# a first shell without a window: it holds the lock and looks for a note when told; the parent ends it
HOLDER = """
    import sys
    from pathlib import Path
    from jarvis.face import shell
    root = Path(sys.argv[1])
    lock = shell.instance_lock(root)
    print("refused" if lock is None else "ready", flush=True)
    for _line in sys.stdin:
        print("shown" if shell.take_note(root) else "nothing", flush=True)
"""

# one of two starts that try the lock at the same moment; it keeps what it got until the parent ends it
RACER = """
    import sys
    import time
    from pathlib import Path
    from jarvis.face import shell
    print("here", flush=True)
    sys.stdin.readline()
    for _try in range(50):
        try:
            lock = shell.instance_lock(Path(sys.argv[1]))
            break
        except OSError:  # Windows: the other one takes it right now
            time.sleep(0.1)
    print("none" if lock is None else "lock", flush=True)
    sys.stdin.readline()
"""

SECOND = """
    import sys
    from pathlib import Path
    from jarvis.face import shell
    shell.ROOT = Path(sys.argv[1])
    shell.connect.keystore.default = lambda: sys.exit(9)  # past the gate: never the real keystore, never a window
    sys.exit(shell.main([]))
"""

# every case of this module but the one that starts it, with a plain QGuiApplication made first
AFTER_GUI = """
    import sys
    import unittest
    from PySide6.QtGui import QGuiApplication
    app = QGuiApplication([])
    import tests.test_wintray2 as module
    def flat(suite):
        for item in suite:
            yield from flat(item) if isinstance(item, unittest.TestSuite) else (item,)
    cases = [c for c in flat(unittest.defaultTestLoader.loadTestsFromModule(module)) if not c.id().endswith(sys.argv[1])]
    result = unittest.TextTestRunner().run(unittest.TestSuite(cases))
    assert type(QGuiApplication.instance()) is QGuiApplication
    print(f"cases {result.testsRun} skipped {len(result.skipped)}", file=sys.stderr)
    sys.exit(not result.wasSuccessful())
"""


class _Shell(unittest.TestCase):
    """The shell2 harness, borrowed (not inherited: its tests are not collected twice)."""
    _message, _close, tearDown = shell2.ShellTests._message, shell2.ShellTests._close, shell2.ShellTests.tearDown
    item, go, at, click = shell2.ShellTests.item, shell2.ShellTests.go, shell2.ShellTests.at, shell2.ShellTests.click
    __test__ = False

    def setUp(self):
        shell2.ShellTests.setUp(self)
        self.addCleanup(APP.setQuitOnLastWindowClosed, APP.quitOnLastWindowClosed())
        APP.setQuitOnLastWindowClosed(False)
        self.quits = QSignalSpy(self.engine, SIGNAL("quit()"))
        self.asked = QSignalSpy(self.item("ringView"), SIGNAL("quitAsked()"))

    def hidden_without_quit(self):
        wait_until(lambda: not self.win.isVisible(), CHECK_FLOOR_MS)
        self.assertFalse(self.win.isVisible())
        self.assertFalse(self.win.property("quitting"))
        self.assertEqual((0, 0), (self.quits.count(), self.asked.count()))

    def press(self, name):
        """click() without its frame wait: this click hides the window, and a hidden window renders no frame."""
        self.assertTrue(self.item(name).isVisible(), name)
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, self.at(name))


class HideTests(_Shell):
    __test__ = True

    def setUp(self):
        super().setUp()
        self.win.setProperty("stowable", True)

    def test_neg_close_button_hides_never_quits(self):
        for state in ("reader", "full"):
            with self.subTest(state=state):
                self.win.show()
                self.go(state)
                self.press("closeButton")
                self.hidden_without_quit()
                self.assertEqual(state, self.win.property("shellState"))   # kept for the next show

    def test_neg_window_close_event_hides_never_quits(self):
        for state in ("ring", "reader", "full"):
            with self.subTest(state=state):
                self.win.show()
                self.go(state)
                self.win.close()                                          # Alt+F4 / the title bar close
                self.hidden_without_quit()


@needs_widgets
class TrayTests(_Shell):
    __test__ = True

    def setUp(self):
        super().setUp()
        self.addCleanup(APP.setWindowIcon, APP.windowIcon())
        APP.setWindowIcon(QIcon())                                      # a real run: nothing else sets a picture
        self.assertTrue(self.win.icon().isNull())
        there = mock.patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True)   # offscreen has no tray
        self.tray_there = there.start()
        self.addCleanup(there.stop)
        self.show, self.icon, self.err = self.stow()

    def stow(self):
        """shell.stow with its stderr; the icon is built, never shown."""
        with contextlib.redirect_stderr(io.StringIO()) as err:
            show, icon = shell.stow(APP, self.win, tray)
        self.addCleanup(icon.deleteLater)
        return show, icon, err.getvalue()

    def assert_visible(self, icon):
        self.assertFalse(icon.isNull())
        image = icon.pixmap(16, 16).toImage()
        self.assertTrue(any(image.pixelColor(x, y).alpha() for x in range(image.width()) for y in range(image.height())))

    def test_neg_tray_icon_never_null(self):
        self.assert_visible(self.icon.icon())

    def test_neg_missing_icon_file_still_visible(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        data = shell.ICON.read_bytes()
        cases = {"missing": None, "empty": b"", "garbage": b"\0" * 200, "header": data[:150]}
        for name, body in cases.items():
            if body is not None:
                (Path(folder.name) / f"{name}.ico").write_bytes(body)
        clear = QImage(32, 32, QImage.Format.Format_ARGB32)
        clear.fill(0)
        self.assertTrue(clear.save(str(Path(folder.name) / "transparent.ico"), "ICO"))
        for path in (*(Path(folder.name) / f"{name}.ico" for name in (*cases, "transparent")), Path(folder.name)):
            with self.subTest(path=path.name), mock.patch.object(shell, "ICON", path):
                APP.setWindowIcon(QIcon())
                self.win.setIcon(QIcon())
                _show, icon, err = self.stow()
                for shown in (icon.icon(), APP.windowIcon(), self.win.icon()):
                    self.assert_visible(shown)
                self.assertEqual([f"tray: {path.name} missing or unreadable, standard icon used"], err.splitlines())

    def test_window_and_app_icon_set(self):
        self.assertEqual(FACE.parent / "ui" / "qml" / "assets" / "app.ico", shell.ICON)
        own = QIcon(str(shell.ICON)).availableSizes()
        self.assertGreater(len(own), 1)
        self.assertEqual(own, self.icon.icon().availableSizes())
        self.assertEqual(own, APP.windowIcon().availableSizes())
        APP.setWindowIcon(QIcon())                                      # an unset window icon would borrow the app's
        self.assertEqual(own, self.win.icon().availableSizes())
        self.assertEqual("", self.err)

    def test_tray_menu_has_exactly_ac_restart_and_kapat(self):
        texts = [a.text() for a in self.icon.contextMenu().actions()]
        self.assertEqual(["Aç", "Ayarlar", "Yeniden Başlat", "JARVIS'i Kapat"], texts)  # SETTINGS1: exactly these, this order
        self.assertEqual(1, sum("Yeniden" in t for t in texts))
        self.assertFalse(self.icon.isVisible())
        self.assertFalse(APP.quitOnLastWindowClosed())
        self.assertTrue(self.win.property("stowable"))

    def test_neg_no_settings_item_without_a_settings_page(self):    # SETTINGS1
        icon = tray.make(APP, QIcon(), lambda: None, lambda: None, lambda: None)
        self.addCleanup(icon.deleteLater)
        self.assertEqual(["Aç", "Yeniden Başlat", "JARVIS'i Kapat"], [a.text() for a in icon.contextMenu().actions()])

    def test_tray_menu_outlives_its_maker(self):
        gc.collect()                                                    # setContextMenu does not own the menu
        self.assertIsNotNone(self.icon.contextMenu())

    def test_tray_click_shows_and_raises_window(self):
        for state in ("ring", "reader", "full"):
            with self.subTest(state=state):
                self.win.show()
                self.go(state)
                self.win.close()
                self.hidden_without_quit()
                self.icon.activated.emit(QSystemTrayIcon.ActivationReason.Context)   # right click: the menu, not the window
                self.assertFalse(self.win.isVisible())
                self.icon.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
                wait_until(lambda: self.win.isVisible(), CHECK_FLOOR_MS)
                self.assertTrue(self.win.isVisible())
                self.assertEqual(state, self.win.property("shellState"))              # the last mode comes back
                self.win.close()
                self.hidden_without_quit()
                self.icon.contextMenu().actions()[0].trigger()                        # Aç does the same
                wait_until(lambda: self.win.isVisible(), CHECK_FLOOR_MS)
                self.assertTrue(self.win.isVisible())
                self.assertEqual(state, self.win.property("shellState"))

    def test_tray_kapat_runs_the_winclose2_quit_path(self):
        self.icon.contextMenu().actions()[3].trigger()
        self.assertTrue(self.win.property("quitting"))
        self.assertEqual((1, 1), (self.quits.count(), self.asked.count()))   # through the ring's quit signal

    def test_neg_a_second_kapat_asks_again(self):
        kapat = self.icon.contextMenu().actions()[3]
        kapat.trigger()
        self.assertFalse(self.win.property("quitNow"))                        # else a refused quit would be the last one
        kapat.trigger()
        self.assertEqual(2, self.asked.count())

    def test_neg_no_system_tray_close_quits_never_hides(self):
        self.tray_there.return_value = False
        self.win.setProperty("stowable", False)
        APP.setQuitOnLastWindowClosed(True)
        self.stow()
        self.assertFalse(self.win.property("stowable"))                       # nothing could bring it back
        self.assertTrue(APP.quitOnLastWindowClosed())
        self.win.show()
        self.go("reader")
        self.press("closeButton")
        self.assertTrue(self.win.property("quitting"))
        self.assertEqual((1, 1), (self.quits.count(), self.asked.count()))

    def test_timer_of_the_icon_takes_a_note_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            note, shown = shell.note_file(tmp), []
            note.parent.mkdir(parents=True)
            self.icon.on_tick = lambda: shell.take_note(tmp) and shown.append(note.exists())
            timer = self.icon.startTimer(1)
            self.assertTrue(shell.leave_note(tmp))
            wait_until(lambda: shown, CHECK_FLOOR_MS)
            self.icon.killTimer(timer)
        self.assertEqual([False], shown)                                      # gone before the window shows


class InstanceTests(unittest.TestCase):
    setUp, main = W.ShellTests.setUp, W.ShellTests.main

    def start(self, code):
        """A child on this root; the test ends it, whatever it does."""
        proc = child(code, self.tmp)

        def end():
            proc.kill()
            with proc:                                                        # closes its pipes and waits
                pass
        self.addCleanup(end)
        return proc

    def holder(self):
        proc = self.start(HOLDER)
        self.assertEqual("ready", line(proc))
        return proc

    def left(self):
        """What lies there of a note: the note and its temporary file."""
        return sorted(p.name for p in shell.note_file(self.tmp).parent.glob(NOTE + "*") if p.suffix != ".lock")

    def leave(self):
        shell.note_file(self.tmp).parent.mkdir(parents=True, exist_ok=True)
        self.assertTrue(shell.leave_note(self.tmp))

    def held(self):
        """The running shell's lock, held by this process."""
        lock = shell.instance_lock(self.tmp)
        self.assertIsNotNone(lock)
        self.addCleanup(lock.unlock)
        return lock

    def wait_alone(self, sleep=lambda: None):
        """lock_or_show on a clock that only its own sleep moves: (its answer, the seconds it waited)."""
        now = [0.0]

        def slept(s):
            now[0] += s
            sleep()
        return shell.lock_or_show(self.tmp, lambda: now[0], slept), now[0]

    def second_start(self, sleep, reached=False):
        """This process as the second start; sleep is its hook between two looks, so nothing waits on the clock."""
        with mock.patch.object(shell, "_REAL_APP", object), \
                mock.patch.object(shell, "time", mock.Mock(wraps=time, sleep=mock.Mock(side_effect=sleep))) as clock:
            return (*self.main([], reached=reached), clock)

    def busy(self):
        """One second start that has no time: BUSY before any wait, and nothing opens."""
        with mock.patch.object(shell, "START_WAIT_S", 0):
            code, build, err, clock = self.second_start(lambda _s: None)
        self.assertEqual((3, 0), (code, build.call_count))
        self.assertIn(shell.BUSY, err)
        clock.sleep.assert_not_called()

    def unlink_that(self, *errors):
        """Path.unlink on the note raises these first, then it is real."""
        left, real = list(errors), Path.unlink

        def unlink(path, missing_ok=False):
            if path.name == NOTE and left:
                raise left.pop(0)
            real(path, missing_ok=missing_ok)
        return mock.patch.object(Path, "unlink", unlink)

    def running(self, loop, built=lambda: None):
        """shell.main to its end: fake window and icon, the real lock and note, loop(win, icon) as the event loop."""
        win, icon, err = mock.MagicMock(), mock.Mock(), io.StringIO()
        win.property.return_value = False
        self.addCleanup(APP.setQuitOnLastWindowClosed, APP.quitOnLastWindowClosed())
        self.addCleanup(APP.setWindowIcon, APP.windowIcon())
        APP.setQuitOnLastWindowClosed(True)                                   # Qt's default: main must turn it off
        with mock.patch.object(APP, "exec", lambda: loop(win, icon) or 0), \
                mock.patch.object(tray, "make", return_value=icon) as self.made, \
                mock.patch.object(shell, "build", side_effect=lambda *_a, **_k: (built(), (win, None))[1]), \
                mock.patch.object(W.local_service.LocalService, "default",
                                  return_value=W.view.port.Refusal("unavailable")), \
                mock.patch.object(shell, "_REAL_APP", object), \
                contextlib.redirect_stderr(err):
            code = shell.main([])
        return code, win, icon, err.getvalue()

    def answer(self, icon, *procs):
        """Tick the running shell until these starts have ended."""
        wait_until(lambda: icon.on_tick() or all(p.poll() is not None for p in procs), 60000)

    def test_neg_second_start_creates_no_second_window(self):
        proc, said = self.holder(), []
        code, build, err, _clock = self.second_start(lambda _s: said.append(tell(proc)))
        self.assertEqual((0, 0, ["shown"]), (code, build.call_count, said))   # no second window; the first showed itself
        self.register.assert_not_called()                                     # no second shell record
        self.assertNotIn(shell.BUSY, err)
        self.assertEqual(("nothing", []), (tell(proc), self.left()))

    def test_running_shell_keeps_a_tray_icon_and_answers_a_second_start(self):
        def loop(win, icon):
            win.show.assert_called_once_with()
            icon.show.assert_called_once_with()
            icon.hide.assert_not_called()
            win.raise_.assert_not_called()
            icon.startTimer.assert_called_once_with(shell.NOTE_TICK_MS)
            self.assertFalse(APP.quitOnLastWindowClosed())                    # a hidden window ends nothing
            self.assertIsNone(shell.instance_lock(self.tmp))                  # held while it runs
            proc = self.start(SECOND)
            self.answer(icon, proc)
            self.assertEqual(0, proc.returncode)                              # 9: it went past the gate
            win.raise_.assert_called_once_with()
            win.requestActivate.assert_called_once_with()
            ran.append(True)
        ran = []
        code, _win, icon, err = self.running(loop)
        self.assertEqual(([True], 0), (ran, code))
        self.assertNotIn("single_instance", err)
        self.assertFalse(self.made.call_args.args[1].isNull())                # the picture the real start hands over
        icon.killTimer.assert_called_once_with(icon.startTimer.return_value)
        icon.hide.assert_called_once_with()
        again = shell.instance_lock(self.tmp)                                 # freed: the next start opens
        self.assertIsNotNone(again)
        again.unlock()

    def test_race_two_second_starts_at_once_both_end_0(self):
        def loop(win, icon):
            two = [self.start(SECOND), self.start(SECOND)]
            self.answer(icon, *two)
            ran.append(([p.returncode for p in two], win.raise_.call_count in (1, 2), self.left()))
            self.assertFalse(shell.note_file(self.tmp).with_name(NOTE + ".lock").exists())
        ran = []
        self.assertEqual(0, self.running(loop)[0])
        self.assertEqual([([0, 0], True, [])], ran)

    def test_neg_start_during_the_build_is_answered_after_it(self):
        def loop(win, icon):
            win.raise_.assert_not_called()
            self.assertEqual([NOTE], self.left())
            icon.on_tick()
            icon.on_tick()
            win.raise_.assert_called_once_with()
            self.assertEqual([], self.left())
        self.assertEqual(0, self.running(loop, built=self.leave)[0])

    def test_neg_first_that_never_answers_is_busy_after_a_bound(self):
        self.held()
        got, waited = self.wait_alone()
        self.assertIsNone(got)
        self.assertTrue(shell.START_WAIT_S <= waited < shell.START_WAIT_S + 1, waited)
        self.assertEqual([], self.left())
        self.busy()

    def test_neg_busy_start_ends_without_a_window(self):
        with mock.patch.object(shell, "_REAL_APP", object), \
                mock.patch.object(shell, "lock_or_show", return_value=None):
            code, build, err = self.main([], reached=False)
        self.assertEqual((3, 0, 1), (code, build.call_count, err.count(shell.BUSY)))
        self.register.assert_not_called()

    def test_first_that_ends_while_a_start_waits_hands_the_window_over(self):
        held = self.held()
        code, build, err, clock = self.second_start(lambda _s: held.unlock(), reached=True)
        self.assertEqual((None, 1, 1), (code, build.call_count, clock.sleep.call_count))
        self.assertNotIn(shell.BUSY, err)
        self.assertEqual([], self.left())

    def test_neg_first_that_took_the_note_and_ended_is_no_answer(self):
        held = self.held()

        def ends(_s):
            self.assertTrue(shell.take_note(self.tmp))
            held.unlock()
        code, build, err, clock = self.second_start(ends, reached=True)
        self.assertEqual((None, 1, 1), (code, build.call_count, clock.sleep.call_count))
        self.assertNotIn(shell.BUSY, err)
        self.assertEqual([], self.left())

    def test_race_a_start_that_gives_up_leaves_the_others_note(self):
        self.held()
        said = []

        def other():
            if not said:
                said.append(self.wait_alone()[0])
                self.assertEqual([NOTE], self.left())
        self.assertEqual((None, [None]), (self.wait_alone(other)[0], said))
        self.assertEqual([], self.left())

    def test_neg_new_shell_keeps_the_note_of_a_start_that_still_waits(self):
        self.leave()
        turn = QLockFile(f"{shell.note_file(self.tmp)}.lock")
        self.assertTrue(turn.tryLock(0))
        self.addCleanup(turn.unlock)
        for note in ([NOTE], []):
            lock, waited = self.wait_alone()
            self.assertEqual((QLockFile, 0.0, note), (type(lock), waited, self.left()))
            lock.unlock()
            turn.unlock()

    def test_neg_a_crashed_starts_empty_turn_file_holds_nobody_up(self):
        held, turn = self.held(), shell.note_file(self.tmp).with_name(NOTE + ".lock")
        turn.touch()
        self.assertEqual((True, 0.2), self.wait_alone(lambda: self.assertTrue(shell.take_note(self.tmp))))
        held.unlock()
        turn.touch()
        self.leave()                                                          # that crash left its note as well
        lock, waited = self.wait_alone()
        lock.unlock()
        self.assertEqual((0, [], False), (waited, self.left(), turn.exists()))

    def test_note_taken_at_the_very_withdrawal_counts_as_shown(self):
        self.held()
        for error, want in ((FileNotFoundError(), True), (PermissionError(), None)):
            with self.subTest(error=type(error).__name__), self.unlink_that(error):
                self.assertIs(want, self.wait_alone()[0])
                self.assertEqual([], self.left())

    def test_neg_what_is_no_plain_small_note_shows_nothing(self):
        note, real = shell.note_file(self.tmp), Path.lstat

        def link(path):
            st = real(path)
            if path != note:
                return st
            return SimpleNamespace(st_mode=st.st_mode, st_size=st.st_size,
                                   st_file_attributes=getattr(st, "st_file_attributes", 0) | 0x400)

        def loop(win, icon):
            note.mkdir()
            icon.on_tick()
            self.assertTrue(note.is_dir())
            note.rmdir()
            if os.name == "nt":
                there = Path(self.tmp) / "there"
                there.mkdir()
                subprocess.run(["cmd", "/c", "mklink", "/J", str(note), str(there)], check=True, capture_output=True)
                icon.on_tick()
                self.assertTrue(note.is_junction())
                note.rmdir()
            note.write_bytes(b"x" * (shell.NOTE_MAX + 1))
            icon.on_tick()
            self.assertEqual(shell.NOTE_MAX + 1, note.stat().st_size)
            note.write_bytes(b"x" * shell.NOTE_MAX)
            with mock.patch.object(Path, "lstat", link):
                icon.on_tick()
            self.assertTrue(note.exists())
            win.raise_.assert_not_called()
            icon.on_tick()                                                    # the same file, no link: a note
            win.raise_.assert_called_once_with()
            self.assertEqual([], self.left())
        self.assertEqual(0, self.running(loop)[0])

    def test_neg_note_that_cannot_be_deleted_yet_shows_nothing_yet(self):
        def loop(win, icon):
            self.leave()
            with self.unlink_that(PermissionError(), PermissionError()):
                for _tick in range(4):
                    icon.on_tick()
                    shown.append(win.raise_.call_count)
        shown = []
        self.assertEqual(0, self.running(loop)[0])
        self.assertEqual(([0, 0, 1, 1], []), (shown, self.left()))

    def test_leftover_note_goes_before_the_window_loads(self):
        def loop(win, icon):
            icon.on_tick()
            win.raise_.assert_not_called()
        seen = []
        self.leave()
        self.assertEqual(0, self.running(loop, built=lambda: seen.append(self.left()))[0])
        self.assertEqual([[]], seen)

    def test_neg_closing_window_answers_nobody(self):
        def loop(win, icon):
            win.property.side_effect = lambda name: name == "quitting"
            self.leave()
            icon.on_tick()
            win.raise_.assert_not_called()
            self.assertEqual([NOTE], self.left())
        self.assertEqual(0, self.running(loop)[0])

    def test_neg_stale_single_instance_lock_does_not_block_start(self):
        proc = self.holder()
        proc.kill()
        proc.wait(timeout=60)
        lock, waited = self.wait_alone()
        self.assertEqual((QLockFile, 0.0), (type(lock), waited))
        lock.unlock()

    def test_neg_lock_file_nobody_holds_never_blocks_a_start(self):
        path = self.tmp / "talk" / "state" / "face-shell.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        for left in (b"", b"12", b"\0" * 40):                                 # a crash or power cut in the first write
            with self.subTest(left=left):
                path.write_bytes(left)
                lock = shell.instance_lock(self.tmp)
                self.assertIsNotNone(lock)
                self.assertIsNone(shell.instance_lock(self.tmp))              # and it is a real lock
                lock.unlock()

    def test_neg_lock_file_between_create_and_write_is_held(self):
        path = self.tmp / "talk" / "state" / "face-shell.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb"):                                                 # another start is about to write it
            self.assertIsNone(shell.instance_lock(self.tmp))
            self.assertTrue(path.exists())

    def test_instance_lock_race_has_one_winner(self):
        two = [self.start(RACER), self.start(RACER)]
        self.assertEqual(["here", "here"], [line(p) for p in two])
        for proc in two:
            proc.stdin.write("\n")
            proc.stdin.flush()
        self.assertEqual(["lock", "none"], sorted(line(p) for p in two))
        beside = shell.instance_lock(Path(tempfile.mkdtemp(dir=self.tmp)))    # a root never meets another
        self.assertIsNotNone(beside)
        beside.unlock()

    def test_timer_and_icon_stop_before_the_locks(self):
        order = []

        class Lock(QLockFile):
            def unlock(self):
                if self.isLocked():
                    order.append(Path(self.fileName()).name)
                super().unlock()

        def loop(_win, icon):
            order.clear()
            icon.killTimer.side_effect = lambda _timer: order.append("killTimer")
            icon.hide.side_effect = lambda: order.append("hide")
        with mock.patch.object(shell, "QLockFile", Lock):
            self.assertEqual(0, self.running(loop)[0])
        self.assertEqual(["killTimer", "hide", "face-sample.lock", "face-shell.lock"], order)

    def test_neg_dead_shells_lock_a_reader_keeps_open_is_busy_never_shown(self):
        proc, path = self.holder(), self.tmp / "talk" / "state" / "face-shell.lock"
        with path.open("rb"):
            proc.kill()
            proc.wait(timeout=60)
            self.assertTrue(path.exists())
            self.busy()
            self.assertIsNone(self.wait_alone()[0])
            self.assertEqual([], self.left())
        lock = self.wait_alone()[0]
        self.assertIs(QLockFile, type(lock))
        lock.unlock()

    @contextlib.contextmanager
    def lock_errors(self, *errors):
        """The one-shell lock fails with these errors first, then it is real; yields the sleep mock."""
        left = list(errors)

        class Lock(QLockFile):
            failed = None

            def tryLock(self, ms):
                self.failed = left.pop(0) if left and Path(self.fileName()).name == "face-shell.lock" else None
                return self.failed is None and super().tryLock(ms)

            def error(self):
                return super().error() if self.failed is None else self.failed
        with mock.patch.object(shell, "QLockFile", Lock), \
                mock.patch.object(shell, "time", mock.Mock(wraps=time, sleep=mock.Mock())) as clock:
            yield clock.sleep

    def plain_window(self, why):
        """main opens the window without tray, note or one-shell lock: X quits, and stderr says so once."""
        code, win, _icon, err = self.running(lambda _win, _icon: None)
        self.assertEqual(0, code, err)
        win.show.assert_called_once_with()
        self.assertEqual((0, []), (self.made.call_count, self.left()))
        self.assertNotIn(mock.call("stowable", True), win.setProperty.call_args_list)
        self.assertTrue(APP.quitOnLastWindowClosed())
        said = [row for row in err.splitlines() if "single_instance" in row]
        self.assertEqual(1, len(said), err)
        self.assertRegex(said[0], f"^single_instance: off, .*{why}")
        self.assertNotIn(shell.BUSY, err)

    def test_neg_one_shell_lock_folder_error_still_opens_the_window(self):
        """Only the one-shell lock's folder: the window lock (SAMPLE_LOCK) lies elsewhere in this test."""
        (self.tmp / "talk").write_text("a file where the folder belongs", encoding="utf-8")
        with mock.patch.object(shell, "time", mock.Mock(wraps=time, sleep=mock.Mock())):
            self.plain_window("talk")

    def test_neg_lock_error_is_never_read_as_another_shell(self):
        path = shell.note_file(self.tmp).with_name("face-shell.lock")
        path.parent.mkdir(parents=True)
        for error in (QLockFile.LockError.PermissionError, QLockFile.LockError.UnknownError):
            with self.subTest(error=error.name), self.lock_errors(error, error) as sleep:
                seen = []
                sleep.side_effect = lambda _s, seen=seen: seen.append((self.left(), path.exists()))
                path.touch()
                self.plain_window(error.name)
                sleep.assert_called_once_with(0.2)
                self.assertEqual([([], True)], seen)                          # nobody holds it: a note for nobody

    def test_neg_one_passing_lock_error_keeps_the_feature(self):
        with self.lock_errors(QLockFile.LockError.PermissionError) as sleep:
            code, _win, icon, err = self.running(lambda _win, _icon: None)
            sleep.assert_called_once_with(0.2)
        self.assertEqual(0, code)
        icon.show.assert_called_once_with()
        self.assertNotIn("single_instance", err)

    def test_neg_lock_errors_count_only_in_a_row(self):
        shell.note_file(self.tmp).parent.mkdir(parents=True, exist_ok=True)
        lock, error = QLockFile(str(self.tmp / "any.lock")), OSError("lock")
        with mock.patch.object(shell, "instance_lock", side_effect=[error, None, error, None, lock]):
            self.assertIs(lock, self.wait_alone()[0])
        with mock.patch.object(shell, "instance_lock", side_effect=[None, error, error]), self.assertRaises(OSError):
            self.wait_alone()
        self.assertEqual([], self.left())

    def test_neg_missing_module_is_said_once_and_opens_the_window(self):
        name = "jarvis.face.tray"
        # by hand: patch.dict would also throw out every module main imports meanwhile
        kept, sys.modules[name] = sys.modules[name], None
        try:
            self.plain_window(name)
        finally:
            sys.modules[name] = kept


class _Recording(_Shell):
    """The stowable window with a fake microphone behind the real dictation chain; no device, no upload."""

    def record(self, answer=dicthide.BLOB, result=dicthide.WAV):
        self.now = 0.0
        self.face._clock = lambda: self.now
        self.service, self.mic, self.uploads = self.face._service, dicthide.FakeMic(result), []
        self.service.upload = lambda *data: (self.uploads.append(data), answer)[1]
        self.send = self.service.send = mock.Mock()
        self.submit = self.service.submit = mock.Mock()
        self.face.setDictation(lambda: self.mic, True)
        self.win.setProperty("stowable", True)
        self.start()

    def start(self):
        self.now += 5
        self.face.talkToggle("button")
        self.assertEqual("listening", self.state())
        self.now += 5

    def state(self):
        return self.face.composer["state"]

    def settle(self):
        for _again in range(5):
            APP.processEvents()

    def stays(self):
        self.settle()
        self.assertTrue(self.win.isVisible())
        self.assertNotIn(self.win.visibility(), (QWindow.Visibility.Hidden, QWindow.Visibility.Minimized))
        self.assertEqual((0, 0), (self.quits.count(), self.asked.count()))

    def shown_as(self):
        """Every visibility the window passes through from here on, also one that is put back at once."""
        seen = []
        self.win.visibilityChanged.connect(seen.append)
        self.addCleanup(self.win.visibilityChanged.disconnect, seen.append)
        return seen

    def text_arrives(self):
        self.face._vm = port.ViewModel((), "idle", "", "yazili", "reader", link="ok",
                                       transcripts=(port.Transcript(dicthide.BLOB, "done", "merhaba dünya"),))
        self.face._dict_tick()

    def failing_stop(self):
        def stop():
            self.mic.calls.append("stop")
            raise OSError("device")
        self.mic.stop = stop


class RecordingTests(_Recording):
    __test__ = True

    def test_closing_during_a_recording_stops_the_microphone_once_and_hides_the_window(self):
        self.record()
        self.go("reader")
        self.press("closeButton")
        self.hidden_without_quit()
        self.assertEqual((1, 1, "transcribing"), (self.mic.calls.count("stop"), len(self.uploads), self.state()))
        self.settle()
        self.assertEqual(1, self.mic.calls.count("stop"))

    def test_every_other_way_to_hide_stops_the_microphone_once(self):
        for name in ("close", "hide", "showMinimized"):                       # Alt+F4, any hide, the taskbar
            with self.subTest(name=name):
                self.win.showNormal()
                self.record()
                getattr(self.win, name)()
                self.settle()
                self.assertEqual((1, "transcribing"), (self.mic.calls.count("stop"), self.state()))
                self.assertIn(self.win.visibility(), (QWindow.Visibility.Hidden, QWindow.Visibility.Minimized))

    def test_the_text_lands_in_the_composer_as_a_draft_and_is_not_sent(self):
        self.record()
        self.win.close()
        self.hidden_without_quit()
        self.text_arrives()                                                   # the window is still hidden
        self.win.show()
        self.settle()
        self.assertIn("merhaba dünya", self.face._c.text)
        self.send.assert_not_called()
        self.assertEqual({"transcript_clear"}, {c.args[0]["name"] for c in self.submit.call_args_list})

    def test_closing_without_a_recording_behaves_as_today(self):
        self.record()
        self.face.talkToggle("button")
        with mock.patch.object(self.face._dict, "toggle") as toggle:
            self.win.close()
            self.hidden_without_quit()
        toggle.assert_not_called()

    def test_a_stop_that_raises_keeps_the_window_visible(self):
        for name in ("close", "hide", "showMinimized"):
            with self.subTest(name=name):
                self.record()
                self.failing_stop()
                getattr(self.win, name)()
                self.stays()
                self.assertEqual((1, "cancel:dict"),
                                 (self.mic.calls.count("stop"), self.face.notices["dict"]["actionId"]))
                self.win.close()                                              # said once: the next X hides
                self.hidden_without_quit()
                self.win.show()

    def test_neg_a_failed_stop_on_close_never_passes_through_hidden(self):
        """The window is not even hidden for a moment: stays() alone cannot see a hide that is put back."""
        def raises():
            self.failing_stop()
            return contextlib.nullcontext()
        ways = {"the stop raises": raises,
                "the toggle does nothing": lambda: mock.patch.object(self.face._dict, "toggle"),
                "the toggle raises": lambda: mock.patch.object(self.face._dict, "toggle", side_effect=OSError("x"))}
        for name, way in ways.items():
            with self.subTest(name=name):
                self.record()
                seen = self.shown_as()
                with way(), contextlib.redirect_stderr(io.StringIO()):
                    self.win.close()
                    self.stays()
                self.assertEqual([], seen)
                self.face.talkCancel()
                self.win.close()                                              # the record does see a real hide
                self.hidden_without_quit()
                self.assertEqual([QWindow.Visibility.Hidden], seen)
                self.win.show()

    def test_a_stop_that_does_nothing_keeps_the_window_visible_and_recording(self):
        self.record()
        with mock.patch.object(self.face._dict, "toggle"):
            self.win.close()
            self.stays()
            self.assertEqual("listening", self.state())

    def test_a_toggle_that_raises_keeps_the_window_visible_and_recording(self):
        self.record()
        for name in ("close", "hide", "showMinimized"):
            with self.subTest(name=name), mock.patch.object(self.face._dict, "toggle", side_effect=OSError("x")), \
                    contextlib.redirect_stderr(io.StringIO()):
                getattr(self.win, name)()
                self.stays()
                self.assertEqual("listening", self.state())

    def test_neg_a_failed_stop_while_quitting_does_not_bring_the_window_back(self):
        self.record()
        self.failing_stop()
        self.assertTrue(self.win.setProperty("quitting", True))
        self.win.hide()
        self.settle()
        self.assertFalse(self.win.isVisible())

    def test_a_refused_upload_keeps_the_audio_and_hides(self):
        self.record(answer=port.Refusal("busy"))
        self.win.close()
        self.hidden_without_quit()
        self.assertEqual("retry:dict", self.face.notices["dict"]["actionId"])

    def test_showing_the_window_again_does_not_start_a_recording(self):
        self.record()
        self.win.close()
        self.hidden_without_quit()
        self.win.show()
        self.settle()
        self.assertEqual((1, "transcribing"), (self.mic.calls.count("start"), self.state()))
        self.win.close()
        self.hidden_without_quit()
        self.text_arrives()
        for text, idle in ((self.face._c.text, "typing"), ("", "empty")):     # no dictation runs: a toggle would record
            self.face.textEdited(text)
            for hide in ("close", "hide", "showMinimized"):
                with self.subTest(idle=idle, hide=hide):
                    getattr(self.win, hide)()
                    self.settle()
                    self.now += 5
                    self.assertEqual(idle, self.state())
                    self.win.showNormal()
                    self.stays()
                    self.assertEqual((1, idle), (self.mic.calls.count("start"), self.state()))

    def test_a_recording_that_starts_while_hidden_brings_the_window_up(self):
        for name in ("hide", "showMinimized"):
            with self.subTest(name=name):
                self.record()
                self.face.talkCancel()
                getattr(self.win, name)()
                self.settle()
                self.start()                                                  # the dictation key, from another program
                self.stays()
                self.assertEqual("listening", self.state())
                self.face.talkCancel()


@needs_widgets
class TrayRecordingTests(_Recording):
    __test__ = True

    def quit_entry(self):
        with mock.patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            _show, icon = shell.stow(APP, self.win, tray)
        self.addCleanup(icon.deleteLater)
        return next(a for a in icon.contextMenu().actions() if a.text() == "JARVIS'i Kapat")

    def test_the_path_through_the_tray_menu_does_the_same(self):
        self.record()
        self.quit_entry().trigger()
        self.assertEqual((1, 1, 1), (self.mic.calls.count("stop"), len(self.uploads), self.asked.count()))
        self.send.assert_not_called()

    def test_neg_tray_menu_does_not_quit_when_the_stop_fails(self):
        self.record()
        self.failing_stop()
        entry = self.quit_entry()
        entry.trigger()
        self.stays()
        entry.trigger()                                                       # said once: the next one quits
        self.assertEqual((1, 1), (self.mic.calls.count("stop"), self.asked.count()))


class CtlRecordingTests(_Recording):
    """WINCTL1's Evet while a recording runs: the microphone stops before jarvis_ctl starts."""
    __test__ = True

    def ready(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        script = Path(root.name) / "scripts" / "jarvis_ctl.py"
        script.parent.mkdir()
        script.write_text("", encoding="utf-8")
        patched = mock.patch.object(shell, "ROOT", Path(root.name))
        patched.start()
        self.addCleanup(patched.stop)
        self.stops = []                                                       # stops already made at each start

        def start(_run, _args):
            self.stops.append(self.mic.calls.count("stop"))
            return object()
        launch = SimpleNamespace(run=None, _start=start, _exited=lambda _proc: False, Refused=port.Refusal)
        shell.wire_ctl(APP, self.win, launch, True)

    def test_a_yes_during_a_recording_stops_the_microphone_once_before_ctl_starts(self):
        self.record()
        self.ready()
        self.win.ctlConfirmed.emit("restart")
        self.assertEqual(([1], 1, 1, 1), (self.stops, self.mic.calls.count("stop"), len(self.uploads), self.asked.count()))
        self.send.assert_not_called()

    def test_neg_a_yes_starts_no_ctl_when_the_stop_fails_and_can_be_asked_again(self):
        self.record()
        self.failing_stop()
        self.ready()
        self.win.ctlConfirmed.emit("stop")
        self.stays()
        self.assertEqual([], self.stops)
        self.win.ctlConfirmed.emit("stop")
        self.assertEqual(([1], 1), (self.stops, self.asked.count()))


class RingMenuTests(_Recording):
    """RINGCLOSE1: the ring menu's Kapat is the tray's Kapat: it asks when ctl is ready, else it quits the window."""
    __test__ = True
    ready = CtlRecordingTests.ready

    def setUp(self):
        super().setUp()
        self.confirmed = QSignalSpy(self.win.ctlConfirmed)
        self.opened = QSignalSpy(self.item("ctlPopup"), SIGNAL("opened()"))
        self.addCleanup(lambda: self.item("ringMenu").setProperty("visible", False))

    def choose(self, clicks=1):
        """A real right click on the ring, then real clicks on the menu's row."""
        self.go("ring")
        menu, row = self.item("ringMenu"), self.item("quitItem")
        QTest.mouseClick(self.win, Qt.MouseButton.RightButton, Qt.KeyboardModifier.NoModifier, self.at("ringArea"))
        wait_until(lambda: menu.property("opened"), CHECK_FLOOR_MS)
        self.assertTrue(menu.property("opened"))
        target, spot = row.window(), self.at("quitItem")
        for _click in range(clicks):
            QTest.mouseClick(target, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, spot)
        wait_until(lambda: not menu.property("opened"), CHECK_FLOOR_MS)
        self.settle()

    def asks(self):
        wait_until(lambda: self.item("ctlPopup").property("opened"), CHECK_FLOOR_MS)
        self.assertTrue(self.item("ctlPopup").property("opened"))
        self.assertEqual("stop", self.item("ctlPopup").property("cmd"))
        self.stays()                                                          # nothing ends before Evet

    def test_ring_menu_stops_jarvis_when_ctl_is_ready(self):
        self.record()
        self.ready()
        self.choose()
        self.asks()
        self.assertEqual(([], "listening"), (self.stops, self.state()))
        self.click("ctlYes")
        self.assertEqual([["stop"]], [self.confirmed.at(i) for i in range(self.confirmed.count())])
        self.assertEqual(([1], 1, 1), (self.stops, self.mic.calls.count("stop"), self.asked.count()))
        self.assertTrue(self.win.property("quitting"))

    def test_the_question_comes_on_a_shown_and_active_window(self):
        """As in the tray: a window without the focus would close the question at once (focus loss is Vazgeç)."""
        self.ready()
        self.go("ring")
        other = QWindow()
        self.addCleanup(other.deleteLater)
        self.addCleanup(other.close)
        for way in ("hidden", "behind another window"):
            with self.subTest(way=way):
                self.win.setVisible(way != "hidden")                          # first: Vazgeç hid it again, a show takes the focus
                other.show()
                other.requestActivate()
                wait_until(lambda: not self.win.isActive(), CHECK_FLOOR_MS)
                self.assertFalse(self.win.isActive())
                self.item("ringView").closeAsked.emit()
                wait_until(self.win.isActive, CHECK_FLOOR_MS)
                self.assertTrue(self.win.isActive())
                self.asks()
                self.item("ctlPopup").setProperty("visible", False)

    def test_neg_a_ctl_that_does_not_start_says_so_and_keeps_the_window(self):
        launch = SimpleNamespace(run=None, _start=lambda _run, _args: None, _exited=None, Refused=port.Refusal)
        shell.wire_ctl(APP, self.win, launch, True)
        self.choose()
        self.asks()
        self.click("ctlYes")
        self.stays()
        self.assertEqual(shell.CTL_FAIL, self.win.property("notice"))

    def test_neg_ring_menu_without_ctl_quits_only_the_window(self):
        self.choose()
        self.assertEqual((1, 1), (self.quits.count(), self.asked.count()))
        self.assertTrue(self.win.property("quitting"))
        self.assertEqual((0, 0), (self.opened.count(), self.confirmed.count()))   # no question, no ctl

    def test_ring_menu_without_ctl_stops_a_recording_once_before_the_quit(self):
        self.record()
        stops = []
        note = lambda: stops.append(self.mic.calls.count("stop"))  # noqa: E731
        self.item("ringView").quitAsked.connect(note)
        self.choose()
        self.assertEqual(([1], 1, 1), (stops, self.mic.calls.count("stop"), len(self.uploads)))
        self.assertEqual((1, 1), (self.quits.count(), self.asked.count()))
        self.send.assert_not_called()

    def test_neg_ring_menu_does_not_quit_when_the_stop_fails(self):
        self.record()
        self.failing_stop()
        self.choose()
        self.stays()
        self.choose()                                                         # said once: the next one quits
        self.assertEqual((1, 1), (self.mic.calls.count("stop"), self.asked.count()))

    def test_ring_menu_and_tray_use_the_same_words(self):
        self.assertEqual("JARVIS'i Kapat", tray.QUIT)
        self.assertEqual(tray.QUIT, self.item("quitItem").property("text"))
        self.assertEqual(tray.QUIT, self.item("quitItem").property("accessibleName"))

    def test_neg_header_has_no_quit_and_no_restart(self):
        self.ready()                                                          # wired: the header showed them only then
        self.go("reader")
        items = [self.item("header")]
        for item in items:                                                    # grows: the whole tree
            items.extend(item.childItems())
        self.assertIn("closeButton", {i.objectName() for i in items})
        self.assertFalse({i.objectName() for i in items} & {"quitButton", "restartButton"})
        self.assertFalse({i.property("label") for i in items} & {tray.QUIT, tray.RESTART})

    def test_neg_two_fast_clicks_ask_once(self):
        self.record()
        self.ready()
        self.choose(clicks=2)
        self.item("ringView").closeAsked.emit()                               # a late second one, the question is open
        self.settle()
        self.asks()
        self.assertEqual((1, 0), (self.opened.count(), self.confirmed.count()))
        self.click("ctlYes")
        self.win.ctlConfirmed.emit("stop")                                    # a second Evet
        self.assertEqual(([1], 1), (self.stops, self.asked.count()))          # one process, one quit


class EndedTests(unittest.TestCase):
    """The second start when the running shell ends, and what it says without stderr."""
    setUp, main = W.ShellTests.setUp, W.ShellTests.main
    left, held = InstanceTests.left, InstanceTests.held
    wait_alone, second_start = InstanceTests.wait_alone, InstanceTests.second_start

    def dies_after_the_lock_was_tried(self, held):
        """instance_lock whose holder takes the note and ends right after the waiting start found the lock held."""
        real = shell.instance_lock

        def lock(root):
            got = real(root)
            if got is None and NOTE in self.left():
                self.assertTrue(shell.take_note(self.tmp))
                held.unlock()
            return got
        return mock.patch.object(shell, "instance_lock", lock)

    def test_race_running_shell_that_took_the_note_and_died_is_said(self):
        with self.dies_after_the_lock_was_tried(self.held()):
            code, build, err, _clock = self.second_start(lambda _s: None)
        self.assertEqual((4, 0), (code, build.call_count))
        self.assertIn(shell.ENDED, err)
        shell.instance_lock(self.tmp).unlock()                                # the look at the lock left it free

    def test_race_running_shell_that_died_at_the_withdrawal_is_no_answer(self):
        held, real = self.held(), Path.unlink

        def unlink(path, missing_ok=False):
            real(path, missing_ok=missing_ok)
            if path.name == NOTE:
                held.unlock()
                raise FileNotFoundError
        with mock.patch.object(Path, "unlink", unlink):
            self.assertIs(False, self.wait_alone()[0])

    def test_neg_a_lock_that_cannot_be_read_is_not_free(self):
        shell.note_file(self.tmp).parent.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(shell, "instance_lock", side_effect=[None, None, OSError("lock")]):
            self.assertIs(True, self.wait_alone(lambda: self.assertTrue(shell.take_note(self.tmp)))[0])

    def test_busy_without_stderr_is_one_message_box(self):
        self.held()
        with mock.patch.object(shell, "START_WAIT_S", 0), mock.patch.object(shell, "_REAL_APP", object), \
                mock.patch.object(shell, "build") as build, mock.patch.object(hotkey, "message_box") as box, \
                contextlib.redirect_stderr(None):
            code = shell.main([])
        self.assertEqual((3, 0), (code, build.call_count))
        box.assert_called_once_with(shell.BUSY)

    def test_neg_with_stderr_there_is_no_message_box(self):
        with mock.patch.object(hotkey, "message_box") as box, contextlib.redirect_stderr(io.StringIO()) as err:
            shell.say(shell.BUSY)
        box.assert_not_called()
        self.assertEqual(shell.BUSY + "\n", err.getvalue())

    def test_message_box_is_a_plain_windows_one_or_a_refusal(self):
        with mock.patch("ctypes.WinDLL", create=True) as dll, mock.patch.object(sys, "platform", "win32"):
            box = dll.return_value.MessageBoxW
            box.return_value = 1
            self.assertIsNone(hotkey.message_box("metin"))
            box.assert_called_once_with(None, "metin", "JARVIS", 0x10040)
            box.return_value = 0
            self.assertIsInstance(hotkey.message_box("metin"), hotkey.Refusal)
            dll.side_effect = OSError("user32")
            self.assertIsInstance(hotkey.message_box("metin"), hotkey.Refusal)
            dll.reset_mock()
            with mock.patch.object(sys, "platform", "linux"):
                self.assertIsInstance(hotkey.message_box("metin"), hotkey.Refusal)
            dll.assert_not_called()


class NoteTests(unittest.TestCase):
    """The note's two ends, on a root of their own."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.note = shell.note_file(self.root)
        self.note.parent.mkdir(parents=True)

    def lies(self):
        return sorted(p.name for p in self.note.parent.iterdir())

    def test_note_is_one_small_file_that_is_taken_once(self):
        for _again in range(2):                                               # also over an older one
            self.assertIs(True, shell.leave_note(self.root))
        self.assertEqual(([NOTE], b"show"), (self.lies(), self.note.read_bytes()))
        self.assertEqual([True, False], [shell.take_note(self.root) for _again in range(2)])
        self.assertEqual([], self.lies())

    def test_neg_note_older_than_the_wait_or_from_the_future_is_deleted_and_shows_nothing(self):
        wait = shell.START_WAIT_S
        for age, want in ((0, True), (wait, True), (wait + 1, False), (-wait - 1, False)):
            with self.subTest(age=age):
                self.assertTrue(shell.leave_note(self.root))
                os.utime(self.note, (1000, 1000))
                self.assertIs(want, shell.take_note(self.root, lambda: 1000 + age))
                self.assertEqual([], self.lies())
        self.assertTrue(shell.leave_note(self.root))
        os.utime(self.note, (1000, 1000))
        self.assertIs(False, shell.take_note(self.root))                      # the running shell's own call
        self.assertEqual([], self.lies())

    def test_neg_note_that_cannot_be_placed_leaves_no_file(self):
        with mock.patch.object(Path, "replace", side_effect=PermissionError):
            self.assertIs(False, shell.leave_note(self.root))
        self.assertEqual([], self.lies())

    def test_neg_folder_in_the_way_is_no_note(self):
        for name in (NOTE, NOTE + ".tmp"):
            with self.subTest(name=name):
                folder = self.note.with_name(name)
                folder.mkdir()
                self.assertEqual((False, False), (shell.leave_note(self.root), shell.take_note(self.root)))
                self.assertEqual([name], self.lies())
                folder.rmdir()


class OrderTests(unittest.TestCase):
    def test_module_runs_after_a_qguiapplication(self):
        code, err = alone("-c", textwrap.dedent(AFTER_GUI), own_id(self))
        self.assertEqual(0, code, err)
        here = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[type(self).__module__]).countTestCases()
        self.assertEqual(f"cases {here - 1} skipped 0", err.splitlines()[-1])

    def test_module_is_offscreen_whatever_the_caller_set(self):
        code, err = alone("-c", "import os, sys; os.environ['QT_QPA_PLATFORM'] = 'minimal'; "
                                "import tests.test_wintray2 as module; sys.exit(module.APP.platformName() != 'offscreen')")
        self.assertEqual(0, code, err)

    def test_ids_are_the_same_when_the_file_itself_is_run(self):
        ran = mock.Mock()
        for told in ("__main__.OrderTests.test_x", "tests.test_wintray2.OrderTests.test_x"):
            ran.id.return_value = told
            self.assertEqual("tests.test_wintray2.OrderTests.test_x", own_id(ran))


def imports(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module:
            yield node.module, {a.name for a in node.names}
        elif isinstance(node, ast.Import):
            for a in node.names:
                yield a.name, {a.name}


TG_RENDER_QTGUI = {"QColor", "QFont", "QFontDatabase", "QGuiApplication", "QImage", "QImageWriter", "QPainter", "QPen"}
QTGUI_ROWS = {("tray.py", "QIcon"), ("capture.py", "QGuiApplication"), ("shot_attach.py", "QImage"),
              ("svg_paint.py", "QImage"),
              ("shell.py", "QDesktopServices"),    # CHATFILEWIRE1: "Aç" opens the checked file here; this file, this name
              *(("tg_render.py", name) for name in TG_RENDER_QTGUI)}    # TGRENDER1RLFIX: this file, these 8 names


def qtgui_rows(face):
    """(file below face, name) for every QtGui import."""
    return {(path.relative_to(face).as_posix(), name) for path in face.rglob("*.py") for module, names in imports(path)
            if module.startswith("PySide6.QtGui") or (module == "PySide6" and "QtGui" in names)
            for name in names}


class GuardTests(unittest.TestCase):
    def test_neg_note_needs_no_new_import(self):
        for module in ("os", "secrets", "uuid", "tempfile", "PySide6.QtNetwork", "jarvis.face.single_instance"):
            for file_name in ("shell.py", "tray.py"):
                self.assertFalse(_import_ok(file_name, module, {module}), (file_name, module))

    def test_neg_no_socket_pipe_or_qtnetwork_name_in_face(self):
        named = {p.name for p in FACE.rglob("*.py")
                 if re.search(r"(?i)socket|\bpipe|QtNetwork|QLocal", p.read_text(encoding="utf-8"))}
        self.assertEqual({"launch.py", "net_server.py", "wire.py"}, named)    # their loopback and tailnet words

    def test_neg_face_refuses_qtnetwork_tcp_udp_http(self):
        for file_name in ("shell.py", "tray.py", "single_instance.py", "view.py"):
            for name in (*NET_BANNED, "QLocalServer", "QLocalSocket"):
                self.assertFalse(_import_ok(file_name, "PySide6.QtNetwork", {name}), (file_name, name))
        for path in FACE.rglob("*.py"):
            if path.name in NET_EXEMPT:
                continue
            text = path.read_text(encoding="utf-8")
            for name in NET_BANNED:
                self.assertNotIn(name, text, path.name)

    def test_neg_other_qtgui_name_refused(self):
        self.assertEqual([{"QIcon"}], [names for module, names in imports(FACE / "tray.py") if module == "PySide6.QtGui"])
        self.assertTrue(_import_ok("tray.py", "PySide6.QtGui", {"QIcon"}))
        for names in ({"QPixmap"}, {"QImage"}, {"QPainter"}, {"QDesktopServices"}, {"QIcon", "QPixmap"}, {"*"}, set()):
            self.assertFalse(_import_ok("tray.py", "PySide6.QtGui", names), names)
        self.assertFalse(_import_ok("tray.py", "PySide6.QtGui", {"PySide6.QtGui"}))    # the whole module
        for file_name in ("shell.py", "view.py"):
            self.assertFalse(_import_ok(file_name, "PySide6.QtGui", {"QIcon"}), file_name)
        # _import_ok lets some face files import any QtGui name, so what every file really imports is pinned here
        self.assertEqual(QTGUI_ROWS, qtgui_rows(FACE))
        used = {n.id for n in ast.walk(ast.parse((FACE / "tray.py").read_text(encoding="utf-8"))) if isinstance(n, ast.Name)}
        self.assertFalse(used & {"__import__", "exec", "eval", "compile"})            # an import the guard cannot see

    def test_neg_tg_render_qtgui_row_is_one_file_and_eight_names(self):    # TGRENDER1RLFIX
        self.assertEqual(8, len(TG_RENDER_QTGUI))
        self.assertTrue(_import_ok("tg_render.py", "PySide6.QtGui", set(TG_RENDER_QTGUI)))
        for names in (TG_RENDER_QTGUI | {"QPixmap"}, {"QDesktopServices"}, {"QClipboard"}, {"*"}, {"PySide6.QtGui"}):
            self.assertFalse(_import_ok("tg_render.py", "PySide6.QtGui", names), names)
        source = (FACE / "tg_render.py").read_text(encoding="utf-8")
        # each extra import, put into a scratch folder, is one row the exact set does not have
        for file_name, line, extra in (("tg_render.py", "from PySide6.QtGui import QPixmap", "QPixmap"),
                                       ("tg_render.py", "from PySide6.QtGui import *", "*"),
                                       ("tg_render.py", "import PySide6.QtGui", "PySide6.QtGui"),
                                       ("tg_render.py", "from PySide6 import QtGui", "QtGui"),
                                       ("tg_render2.py", "from PySide6.QtGui import QImage", "QImage"),
                                       ("sub/tg_render.py", "from PySide6.QtGui import QImage", "QImage")):
            with self.subTest(file=file_name, line=line), tempfile.TemporaryDirectory() as tmp:
                face = Path(tmp)
                (face / "tg_render.py").write_text(source, encoding="utf-8")
                self.assertEqual(set(), qtgui_rows(face) - QTGUI_ROWS)
                target = face / file_name
                target.parent.mkdir(exist_ok=True)
                with target.open("a", encoding="utf-8") as out:
                    out.write("\n" + line + "\n")
                self.assertEqual({(file_name, extra)}, qtgui_rows(face) - QTGUI_ROWS)

    def test_neg_shell_qtgui_row_is_one_file_and_one_name(self):    # CHATFILEWIRE1FIX
        self.assertTrue(_import_ok("shell.py", "PySide6.QtGui", {"QDesktopServices"}))
        for names in ({"QDesktopServices", "QPixmap"}, {"QClipboard"}, {"*"}, {"PySide6.QtGui"}):
            self.assertFalse(_import_ok("shell.py", "PySide6.QtGui", names), names)
        source = (FACE / "shell.py").read_text(encoding="utf-8")
        opener = "from PySide6.QtGui import QDesktopServices"
        # each extra import, put into a scratch folder, is one row the exact set does not have
        for file_name, line, extra in (("shell.py", "from PySide6.QtGui import QPixmap", "QPixmap"),
                                       ("shell.py", "from PySide6.QtGui import QDesktopServices, QClipboard", "QClipboard"),
                                       ("shell.py", "from PySide6.QtGui import *", "*"),
                                       ("shell.py", "import PySide6.QtGui", "PySide6.QtGui"),
                                       ("shell.py", "from PySide6 import QtGui", "QtGui"),
                                       *((name, opener, "QDesktopServices") for name in (
                                           "view.py", "tray.py", "capture.py", "tg_render.py", "shell2.py", "sub/shell.py"))):
            with self.subTest(file=file_name, line=line), tempfile.TemporaryDirectory() as tmp:
                face = Path(tmp)
                (face / "shell.py").write_text(source, encoding="utf-8")
                self.assertEqual({("shell.py", "QDesktopServices")}, qtgui_rows(face))
                self.assertEqual(set(), qtgui_rows(face) - QTGUI_ROWS)
                target = face / file_name
                target.parent.mkdir(exist_ok=True)
                with target.open("a", encoding="utf-8") as out:
                    out.write("\n" + line + "\n")
                self.assertEqual({(file_name, extra)}, qtgui_rows(face) - QTGUI_ROWS)

    def test_neg_tg_render_has_no_network_or_widget_class(self):    # TGRENDER1RLFIX
        for name in (*NET_BANNED, "QLocalServer", "QLocalSocket"):
            self.assertFalse(_import_ok("tg_render.py", "PySide6.QtNetwork", {name}), name)
        for name in ("QApplication", "QWidget", "QMenu", "QSystemTrayIcon"):
            self.assertFalse(_import_ok("tg_render.py", "PySide6.QtWidgets", {name}), name)
        self.assertEqual({"PySide6.QtCore", "PySide6.QtGui", "PySide6.QtSvg"},    # QtSvg: CHATPIC1R, one exact row
                         {module for module, _names in imports(FACE / "tg_render.py") if module.startswith("PySide6")})

    def test_neg_qtwidgets_only_in_tray_py(self):
        found = {}
        for path in FACE.rglob("*.py"):
            for module, names in imports(path):
                if module.startswith(("PySide6.QtWidgets", "PySide6.QtNetwork")):
                    found[(path.name, module)] = names
        self.assertEqual({("tray.py", "PySide6.QtWidgets"): {"QMenu", "QSystemTrayIcon"},
                          ("shell.py", "PySide6.QtWidgets"): {"QApplication"}}, found)
        self.assertFalse(_import_ok("tray.py", "PySide6.QtWidgets", {"QMenu", "QSystemTrayIcon", "QWidget"}))
        self.assertFalse(_import_ok("view.py", "PySide6.QtWidgets", {"QMenu"}))
        self.assertFalse(_import_ok("tray.py", "PySide6.QtNetwork", {"QLocalSocket"}))


if __name__ == "__main__":
    unittest.main()
