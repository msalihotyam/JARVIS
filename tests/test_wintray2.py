"""WINTRAY2: JARVIS as a tray app - close hides, the tray shows or quits, a second start only shows the first.

Offscreen Qt; the tray icon is built but never shown; a second shell is a hermetic subprocess on a temp root.
Any import order works: one process has one Qt application, so when another test module already made a plain
QGuiApplication here, the cases that build a QMenu (needs_widgets) each run in a python of their own.
"""
import ast
import contextlib
import gc
import getpass
import hashlib
import io
import os
import subprocess
import sys
import tempfile
import textwrap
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
from PySide6.QtGui import QIcon, QImage  # noqa: E402
from PySide6.QtNetwork import QLocalServer, QLocalSocket  # noqa: E402
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402

import jarvis.face.single_instance as single_instance  # noqa: E402
import jarvis.face.tray as tray  # noqa: E402
from jarvis import run_registry as R  # noqa: E402
from jarvis.face import shell  # noqa: E402
from tests import test_face_shell2 as shell2  # noqa: E402  module alias: its TestCase is not collected twice
from tests import test_winclose2 as W  # noqa: E402
from tests.helpers import CHECK_FLOOR_MS, wait_until  # noqa: E402
from tests.test_face_shell import _import_ok  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
FACE = Path(shell.__file__).resolve().parent
NET_BANNED = ("QTcpServer", "QTcpSocket", "QUdpSocket", "QNetworkAccessManager")
NET_EXEMPT = {"pair_form.py", "wire.py", "board_view.py"}   # CK07: their own pairing/wire words, not QtNetwork


def child(code, root, stdin=None):
    """A second python on the same temp root; it speaks only on stdout."""
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONPATH=str(REPO))
    proc = subprocess.Popen([sys.executable, "-c", textwrap.dedent(code), str(root)], cwd=str(REPO), env=env,
                            stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return proc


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


HOLDER = """
    import sys
    from pathlib import Path
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    app = QApplication([])
    from jarvis.face import shell, single_instance
    from jarvis.run_registry import random_id
    root = Path(sys.argv[1])
    pipe = random_id()
    lock = shell.instance_lock(root)
    def shown():
        print("shown", flush=True)
        QTimer.singleShot(0, app.quit)
    server = single_instance.listen(pipe, shown)
    if type(server) is not single_instance.Refused:
        shell.publish(root, pipe)
    print("ready" if lock is not None and type(server) is not single_instance.Refused else "refused", flush=True)
    QTimer.singleShot(20000, app.quit)  # bounded: never outlives the test
    app.exec()
    lock.unlock()
"""

# the first shell between its lock and its pipe: it listens only once a line comes in
LATE_HOLDER = HOLDER.replace("    server =", "    print('locked', flush=True)\n    sys.stdin.readline()\n    server =")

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


class HideTests(_Shell):
    __test__ = True

    def setUp(self):
        super().setUp()
        self.win.setProperty("stowable", True)

    def press(self, name):
        """click() without its frame wait: this click hides the window, and a hidden window renders no frame."""
        self.assertTrue(self.item(name).isVisible(), name)
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, self.at(name))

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

    def test_tray_menu_has_exactly_ac_and_kapat(self):
        texts = [a.text() for a in self.icon.contextMenu().actions()]
        self.assertEqual(["Aç", "JARVIS'i Kapat"], texts)
        self.assertFalse(any("Yeniden" in t for t in texts))
        self.assertFalse(self.icon.isVisible())
        self.assertFalse(APP.quitOnLastWindowClosed())
        self.assertTrue(self.win.property("stowable"))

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
        self.icon.contextMenu().actions()[1].trigger()
        self.assertTrue(self.win.property("quitting"))
        self.assertEqual((1, 1), (self.quits.count(), self.asked.count()))   # through the ring's quit signal

    def test_neg_a_second_kapat_asks_again(self):
        kapat = self.icon.contextMenu().actions()[1]
        kapat.trigger()
        self.assertFalse(self.win.property("quitNow"))                        # else a refused quit would be the last one
        kapat.trigger()
        self.assertEqual(2, self.asked.count())

    def test_neg_no_system_tray_never_hides_the_window(self):
        self.tray_there.return_value = False
        self.win.setProperty("stowable", False)
        APP.setQuitOnLastWindowClosed(True)
        self.stow()
        self.assertFalse(self.win.property("stowable"))                       # nothing could bring it back
        self.assertTrue(APP.quitOnLastWindowClosed())


class InstanceTests(unittest.TestCase):
    setUp, main = W.ShellTests.setUp, W.ShellTests.main

    def test_neg_second_start_creates_no_second_window(self):
        proc = child(HOLDER, self.tmp)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertEqual("ready", proc.stdout.readline().strip())
        with mock.patch.object(shell, "_REAL_APP", object):
            code, build, err = self.main([], reached=False)
        self.assertEqual((0, 0), (code, build.call_count))                    # no second window
        self.register.assert_not_called()                                     # no second shell record
        self.assertEqual("shown", proc.stdout.readline().strip())             # the first one showed itself
        self.assertEqual(0, proc.wait(timeout=30))

    def running(self, loop):
        """shell.main to its end: fake window and icon, the real lock and pipe, loop(win, icon) as the event loop."""
        win, icon, err = mock.MagicMock(), mock.Mock(), io.StringIO()
        self.addCleanup(APP.setQuitOnLastWindowClosed, APP.quitOnLastWindowClosed())
        self.addCleanup(APP.setWindowIcon, APP.windowIcon())
        APP.setQuitOnLastWindowClosed(True)                                   # Qt's default: main must turn it off
        with mock.patch.object(APP, "exec", lambda: loop(win, icon) or 0), \
                mock.patch.object(tray, "make", return_value=icon) as self.made, \
                mock.patch.object(shell, "build", return_value=(win, None)), \
                mock.patch.object(W.local_service.LocalService, "default",
                                  return_value=W.view.port.Refusal("unavailable")), \
                mock.patch.object(shell, "_REAL_APP", object), \
                contextlib.redirect_stderr(err):
            code = shell.main([])
        return code, win, icon, err.getvalue()

    def test_running_shell_keeps_a_tray_icon_and_answers_a_second_start(self):
        def loop(win, icon):
            win.show.assert_called_once_with()
            icon.show.assert_called_once_with()
            icon.hide.assert_not_called()
            win.raise_.assert_not_called()
            self.assertFalse(APP.quitOnLastWindowClosed())                    # a hidden window ends nothing
            self.assertIsNone(shell.instance_lock(self.tmp))                  # held while it runs
            proc = child(SECOND, self.tmp)
            self.addCleanup(proc.stdout.close)
            self.addCleanup(lambda: proc.poll() is None and proc.kill())
            wait_until(lambda: proc.poll() is not None, 30000)
            self.assertEqual(0, proc.returncode)                              # 9: it went past the gate
            win.raise_.assert_called_once_with()                              # asked over the pipe
            win.requestActivate.assert_called_once_with()
            ran.append(True)
        ran = []
        code, _win, icon, err = self.running(loop)
        self.assertEqual(([True], 0), (ran, code))
        self.assertNotIn("single_instance", err)
        self.assertFalse(self.made.call_args.args[1].isNull())                # the picture the real start hands over
        icon.hide.assert_called_once_with()
        again = shell.instance_lock(self.tmp)                                 # freed: the next start opens
        self.assertIsNotNone(again)
        again.unlock()

    def second_start(self, sleep, reached=False):
        """This process as the second start; sleep is its hook between two asks, so nothing waits on the clock."""
        with mock.patch.object(shell, "_REAL_APP", object), \
                mock.patch.object(shell, "time", mock.Mock(wraps=time, sleep=mock.Mock(side_effect=sleep))) as clock:
            return (*self.main([], reached=reached), clock)

    def test_neg_second_start_before_the_pipe_opens_still_shows_the_first(self):
        proc = child(LATE_HOLDER, self.tmp, stdin=subprocess.PIPE)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertEqual("locked", proc.stdout.readline().strip())            # the lock is held, no pipe yet

        def opens(_s):
            if proc.stdin.closed:
                return
            proc.stdin.close()
            self.assertEqual("ready", proc.stdout.readline().strip())
        code, build, err, clock = self.second_start(opens)
        self.assertEqual((0, 0), (code, build.call_count))
        clock.sleep.assert_called()                                           # the first ask found no pipe
        self.assertNotIn(shell.BUSY, err)
        self.register.assert_not_called()
        self.assertEqual("shown", proc.stdout.readline().strip())
        self.assertEqual(0, proc.wait(timeout=30))

    def test_neg_first_that_never_answers_is_busy_after_a_bound(self):
        held = shell.instance_lock(self.tmp)
        self.addCleanup(held.unlock)
        now = [0.0]
        ask = mock.Mock(return_value=False)
        got = shell.lock_or_show(self.tmp, ask, lambda: now[0], lambda s: now.__setitem__(0, now[0] + s))
        self.assertIsNone(got)
        self.assertGreater(ask.call_count, 1)
        self.assertTrue(shell.START_WAIT_S <= now[0] < shell.START_WAIT_S + 1, now)

    def test_neg_busy_start_ends_without_a_window(self):
        with mock.patch.object(shell, "_REAL_APP", object), \
                mock.patch.object(shell, "lock_or_show", return_value=None):
            code, build, err = self.main([], reached=False)
        self.assertEqual((3, 0, 1), (code, build.call_count, err.count(shell.BUSY)))
        self.register.assert_not_called()

    def test_first_that_ends_before_its_pipe_hands_the_window_over(self):
        held = shell.instance_lock(self.tmp)
        _code, build, err, clock = self.second_start(lambda _s: held.unlock(), reached=True)
        build.assert_called_once()                                            # this start opens the window
        clock.sleep.assert_called_once()
        self.assertNotIn(shell.BUSY, err)

    def test_neg_refused_pipe_still_opens_the_window_and_says_so(self):
        seen = []
        with mock.patch.object(single_instance, "listen", return_value=single_instance.Refused("listen")):
            code, win, icon, err = self.running(lambda _win, _icon: seen.append(shell.pipe_file(self.tmp).exists()))
        self.assertEqual((0, [False]), (code, seen))                          # no pipe: no name is published
        self.assertFalse(shell.pipe_file(self.tmp).exists())
        self.assertIn("single_instance: listen", err)
        win.show.assert_called_once_with()
        icon.show.assert_called_once_with()

    def test_neg_reply_that_beats_the_read_wait_is_not_lost(self):
        sock = mock.Mock()
        sock.waitForReadyRead.return_value = False                            # Qt: nothing new after the buffered "ok"
        sock.read.return_value.data.return_value = single_instance.OK
        with mock.patch.object(single_instance, "QLocalSocket", return_value=sock):
            self.assertTrue(single_instance.ask("pipe"))
            sock.read.return_value.data.return_value = b""
            self.assertFalse(single_instance.ask("pipe"))                     # silence is still a no

    def test_neg_pipe_that_never_ends_its_line_cannot_hold_a_start(self):
        for chunk in (b"x", b"o", b"junk"):
            with self.subTest(chunk=chunk):
                sock = mock.Mock()
                sock.waitForReadyRead.side_effect = [True] * 10               # an 11th wait is the endless read
                sock.read.return_value.data.return_value = chunk
                with mock.patch.object(single_instance, "QLocalSocket", return_value=sock):
                    self.assertFalse(single_instance.ask("pipe"))

    def test_neg_stale_single_instance_lock_does_not_block_start(self):
        proc = child(HOLDER, self.tmp)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertEqual("ready", proc.stdout.readline().strip())
        proc.kill()                                                           # dies holding both
        proc.wait(timeout=30)
        lock = shell.instance_lock(self.tmp)
        self.assertIsNotNone(lock)
        self.addCleanup(lock.unlock)
        self.assertTrue(shell.pipe_file(self.tmp).exists())                   # its name outlived it
        self.assertTrue(shell.unpublish(self.tmp))
        name = R.random_id()
        server = single_instance.listen(name, lambda: None)
        self.assertIsNot(type(server), single_instance.Refused)
        self.addCleanup(server.close)
        shell.publish(self.tmp, name)
        self.assertEqual(name, shell.published(self.tmp))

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

    def test_neg_ask_bounds_all_three_waits(self):
        for args, wait_ms in (((), 3000), ((1234,), 1234)):
            with self.subTest(args=args):
                sock = mock.Mock()
                sock.waitForReadyRead.return_value = False
                sock.read.return_value.data.return_value = b""
                with mock.patch.object(single_instance, "QLocalSocket", return_value=sock):
                    self.assertFalse(single_instance.ask("pipe", *args))
                for wait in (sock.waitForConnected, sock.waitForBytesWritten, sock.waitForReadyRead):
                    wait.assert_called_once_with(wait_ms)

    def test_neg_listen_refuses_a_pipe_it_cannot_make(self):
        refused = single_instance.listen("", lambda: None)                     # no name: the one listen fails
        self.assertIs(type(refused), single_instance.Refused)
        self.assertEqual("listen", refused.reason)

    def test_instance_lock_race_has_one_winner(self):
        first = shell.instance_lock(self.tmp)
        self.assertIsNotNone(first)
        self.assertIsNone(shell.instance_lock(self.tmp))                     # same root, same moment: one wins
        first.unlock()
        again = shell.instance_lock(self.tmp)
        self.assertIsNotNone(again)
        self.addCleanup(again.unlock)
        other = Path(tempfile.mkdtemp(dir=self.tmp))
        beside = shell.instance_lock(other)
        self.assertIsNotNone(beside)
        self.addCleanup(beside.unlock)
        name = R.random_id()
        shell.publish(self.tmp, name)
        self.assertEqual((name, None), (shell.published(self.tmp), shell.published(other)))    # a root never meets another

    def test_server_closes_before_the_lock(self):
        servers, order, names, listen = [], [], [], single_instance.listen

        def listening(pipe, on_show):
            servers.append(listen(pipe, on_show))
            names.append(pipe)
            self.assertTrue(servers[0].isListening())
            return servers[0]
        pipe_file = shell.pipe_file(self.tmp)

        class Lock(QLockFile):
            def unlock(self):
                order.append((Path(self.fileName()).name, servers[0].isListening(), pipe_file.exists()))
                super().unlock()
        with mock.patch.object(single_instance, "listen", listening), mock.patch.object(shell, "QLockFile", Lock):
            code, *_rest = self.running(lambda _win, _icon: names.append(shell.published(self.tmp)))
        self.assertEqual(0, code)
        self.assertEqual(names[0], names[1])
        self.assertEqual([("face-sample.lock", False, False), ("face-shell.lock", False, False)], order)

    def old_name(self):
        """The predictable name of WINTRAY2C: whoever knows the user and the root could take it first."""
        key = f"{getpass.getuser()}|{str(self.tmp).lower()}".encode()
        return "jarvis-face-" + hashlib.sha256(key).hexdigest()[:16]

    def squat(self, pipe):
        """Somebody else listens on pipe; returns the list that grows each time they are asked."""
        asked = []
        server = single_instance.listen(pipe, lambda: asked.append(pipe))
        self.assertIsNot(type(server), single_instance.Refused)
        self.addCleanup(server.close)
        return asked

    def leftover(self):
        """A dead shell's published name that somebody else listens on: (its file, the times they were asked)."""
        name, path = R.random_id(), shell.pipe_file(self.tmp)
        path.parent.mkdir(parents=True, exist_ok=True)
        shell.publish(self.tmp, name)
        os.utime(path, (1, 1))
        return path, self.squat(name)

    def held(self):
        """The running shell's lock, held by this process."""
        lock = shell.instance_lock(self.tmp)
        self.assertIsNotNone(lock)
        self.addCleanup(lock.unlock)
        return lock

    def busy(self):
        """One second start that waits no time: it must give BUSY and open nothing."""
        with mock.patch.object(shell, "START_WAIT_S", 0):
            code, build, err, _clock = self.second_start(lambda _s: None)
        self.assertEqual((3, 0), (code, build.call_count))
        self.assertIn(shell.BUSY, err)

    def second_child(self, code):
        """The exit code of a second start of its own, while this process keeps answering."""
        proc = child(code, self.tmp)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertTrue(wait_until(lambda: proc.poll() is not None, 60000))
        return proc.returncode

    @contextlib.contextmanager
    def stuck(self, times):
        """The first deletes of the published name fail, as under a reader's open handle; sleep is a mock."""
        real, path, left = Path.unlink, shell.pipe_file(self.tmp), [None] * times

        def unlink(this, missing_ok=False):
            if this == path and left:
                left.pop()
                raise PermissionError(13, "in use", str(this))
            real(this, missing_ok=missing_ok)
        with mock.patch.object(Path, "unlink", unlink), \
                mock.patch.object(shell, "time", mock.Mock(wraps=time, sleep=mock.Mock())) as clock:
            yield clock.sleep

    def test_neg_squatter_on_the_old_name_is_never_asked(self):
        asked = self.squat(self.old_name())
        codes = []
        code, win, _icon, _err = self.running(lambda _win, _icon: codes.append(self.second_child(SECOND)))
        self.assertEqual((0, [0]), (code, codes))
        win.raise_.assert_called_once_with()                                  # the real window came, not "ok" from a stranger
        self.assertEqual([], asked)

    def test_two_launches_publish_two_names_and_leave_no_file(self):
        seen, path = [], shell.pipe_file(self.tmp)
        for _launch in range(2):
            code, *_rest = self.running(lambda _win, _icon: seen.append(shell.published(self.tmp)))
            self.assertEqual(0, code)
            self.assertEqual([], [p.name for p in path.parent.iterdir() if p.name.startswith(path.name)])
        for name in seen:
            self.assertRegex(name, r"\A[0-9a-f]{32}\Z")
        self.assertEqual(2, len(set(seen)))

    def test_neg_no_usable_name_is_busy_and_asks_nobody(self):
        self.held()
        path, good = shell.pipe_file(self.tmp), R.random_id().encode()
        with mock.patch.object(single_instance, "ask", return_value=True) as ask:
            for left in (None, b"", good[:31], good + b"0", good + b"0" * 8, good * 2, good * 2 + b"0", good * 64,
                         b"A" * 32, good + b"\n", b" " + good[1:], b"g" * 32, b"\xff" * 32, b"\0" * 32,
                         self.old_name().encode()):
                with self.subTest(left=left):
                    if left is not None:
                        path.write_bytes(left)
                    self.busy()
            ask.assert_not_called()
            path.write_bytes(good)                                            # the same file with a good name is asked
            code, *_rest = self.second_start(lambda _s: None)
            self.assertEqual(0, code)
            ask.assert_called_once_with(good.decode())

    def test_neg_name_file_that_is_a_link_or_a_folder_is_busy(self):
        self.held()
        shell.publish(self.tmp, R.random_id())
        self.assertIsNotNone(shell.published(self.tmp))
        path, real = shell.pipe_file(self.tmp), Path.lstat

        def lstat(this):                                                      # a real link needs a right tests lack
            st = real(this)
            if this != path:
                return st
            fields = {key: getattr(st, key) for key in dir(st) if key.startswith("st_")}
            return SimpleNamespace(**fields | {"st_file_attributes": st.st_file_attributes | 0x400})
        with mock.patch.object(single_instance, "ask", return_value=True) as ask:
            with mock.patch.object(Path, "lstat", lstat):
                self.busy()
            path.unlink()
            path.mkdir()
            self.busy()
        ask.assert_not_called()

    def test_neg_dead_shells_lock_that_cannot_be_deleted_is_busy_and_asks_nobody(self):
        lock, path = self.held(), shell.pipe_file(self.tmp)
        shell.publish(self.tmp, R.random_id())                                # newer than the lock, as its shell left it
        with path.with_name("face-shell.lock").open("rb") as reader, \
                mock.patch.object(single_instance, "ask", return_value=True) as ask:
            code, *_rest = self.second_start(lambda _s: None)
            self.assertEqual((0, 1), (code, ask.call_count))                  # a live shell is asked, reader or not
            lock.unlock()
            self.assertTrue(Path(reader.name).exists())                       # the reader kept the dead shell's lock there
            self.busy()
            ask.assert_called_once()

    def test_neg_dead_shells_name_with_a_squatter_is_never_asked(self):
        path, _asked = self.leftover()
        old, names = path.read_bytes().decode("ascii"), []
        spy = mock.patch.object(single_instance, "ask", side_effect=lambda pipe, real=single_instance.ask:
                                names.append(pipe) or real(pipe))             # the squatter shares this process: it cannot say
        spy.start()
        self.addCleanup(spy.stop)
        proc = child(LATE_HOLDER, self.tmp, stdin=subprocess.PIPE)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertEqual("locked", proc.stdout.readline().strip())            # it has the lock; the old file still lies there
        self.assertTrue(path.exists())
        self.busy()

        def opens(_s):
            if not proc.stdin.closed:
                proc.stdin.close()
                self.assertEqual("ready", proc.stdout.readline().strip())
        code, build, err, _clock = self.second_start(opens)
        self.assertEqual((0, 0), (code, build.call_count))                    # the new name was read in a later round
        self.assertNotIn(shell.BUSY, err)
        self.assertEqual("shown", proc.stdout.readline().strip())
        self.assertTrue(names)
        self.assertNotIn(old, names)

    def test_leftover_goes_first_and_the_name_comes_after_the_pipe(self):
        path, _asked = self.leftover()
        seen, pipes, listen = [], [], single_instance.listen
        self.register.side_effect = lambda *_a, **_k: seen.append(path.exists()) or mock.DEFAULT

        def listening(pipe, on_show):
            seen.append(path.exists())
            server = listen(pipe, on_show)
            seen.append(path.exists())
            pipes.append(pipe)
            return server
        with mock.patch.object(single_instance, "listen", listening):
            code, *_rest = self.running(lambda _win, _icon: pipes.append(path.read_bytes().decode("ascii")))
        self.assertEqual(0, code)
        self.assertGreaterEqual(len(seen), 3)                                 # registered, before listen, after listen
        self.assertNotIn(True, seen)
        self.assertEqual(pipes[0], pipes[1])

    def test_neg_leftover_that_cannot_be_deleted_opens_the_window_without_a_name(self):
        path, asked = self.leftover()
        old, seen = path.read_bytes(), []

        def loop(_win, _icon):
            seen.extend([path.read_bytes(), shell.published(self.tmp)])
            seen.append(self.second_child(SECOND.replace("    sys.exit(shell", "    shell.START_WAIT_S = 0\n    sys.exit(shell")))
        with self.stuck(99):
            code, win, _icon, err = self.running(loop)
        self.assertEqual((0, [old, None, 3]), (code, seen))                   # nothing published, the second start is BUSY
        win.show.assert_called_once_with()
        self.assertIn("single_instance: ", err)
        self.assertEqual([], asked)

    def test_delete_that_fails_once_is_tried_again(self):
        path, _asked = self.leftover()
        old, seen = path.read_bytes().decode("ascii"), []
        with self.stuck(1) as sleep:
            code, _win, _icon, err = self.running(lambda _win, _icon: seen.append(shell.published(self.tmp)))
        self.assertEqual((0, ""), (code, err))
        sleep.assert_called_once_with(0.2)
        self.assertNotIn(seen[0], (None, old))

    def test_neg_name_that_cannot_be_published_still_opens_the_window(self):
        real, seen = Path.replace, []

        def replace(this, target):
            if this.name.endswith(".pipe.tmp"):
                raise PermissionError(13, "in use", str(this))
            return real(this, target)
        with mock.patch.object(Path, "replace", replace), self.stuck(0) as sleep:
            code, win, icon, err = self.running(lambda _win, _icon: seen.append(shell.published(self.tmp)))
        sleep.assert_called_once_with(0.2)
        self.assertEqual((0, [None]), (code, seen))
        win.show.assert_called_once_with()
        icon.show.assert_called_once_with()
        self.assertIn("single_instance: ", err)

    def test_race_first_shell_ends_while_it_is_asked(self):
        held, old, seen = self.held(), R.random_id(), []
        shell.publish(self.tmp, old)

        def ask(_name):
            shell.unpublish(self.tmp)
            held.unlock()
            return False
        with mock.patch.object(single_instance, "ask", side_effect=ask) as asked, \
                mock.patch.object(shell, "time", mock.Mock(wraps=time, sleep=mock.Mock())):
            code, win, _icon, err = self.running(lambda _win, _icon: seen.append(shell.published(self.tmp)))
        self.assertEqual(0, code)
        asked.assert_called_once_with(old)
        win.show.assert_called_once_with()                                    # this start is the shell now, no BUSY
        self.assertNotIn(shell.BUSY, err)
        self.assertNotIn(seen[0], (None, old))

    def test_race_first_shell_starts_again_between_read_and_ask(self):
        self.held()
        names = [R.random_id(), R.random_id()]
        shell.publish(self.tmp, names[0])

        def ask(name):
            shell.publish(self.tmp, names[1])
            return name == names[1]
        with mock.patch.object(single_instance, "ask", side_effect=ask) as asked:
            code, build, err, _clock = self.second_start(lambda _s: None)
        self.assertEqual((0, 0), (code, build.call_count))
        self.assertEqual([mock.call(name) for name in names], asked.mock_calls)
        self.assertNotIn(shell.BUSY, err)

    @contextlib.contextmanager
    def lock_errors(self, *errors):
        """The one-shell lock fails with these errors first, then it is real; sleep is a mock, ask never answers."""
        left = list(errors)

        class Lock(QLockFile):
            failed = None

            def tryLock(self, ms):
                self.failed = left.pop(0) if left and Path(self.fileName()).name == "face-shell.lock" else None
                return self.failed is None and super().tryLock(ms)

            def error(self):
                return super().error() if self.failed is None else self.failed
        with mock.patch.object(shell, "QLockFile", Lock), \
                mock.patch.object(shell, "published", return_value="a" * 32), \
                mock.patch.object(shell, "time", mock.Mock(wraps=time, sleep=mock.Mock())) as clock, \
                mock.patch.object(single_instance, "ask", return_value=False) as ask:
            yield clock.sleep, ask

    def plain_window(self, why):
        """main opens the window without tray, pipe or one-shell lock: X quits, and stderr says so once."""
        with mock.patch.object(single_instance, "listen") as listen:
            code, win, _icon, err = self.running(lambda _win, _icon: None)
        self.assertEqual(0, code, err)
        win.show.assert_called_once_with()
        self.assertEqual((0, 0), (self.made.call_count, listen.call_count))
        self.assertNotIn(mock.call("stowable", True), win.setProperty.call_args_list)
        self.assertTrue(APP.quitOnLastWindowClosed())
        said = [line for line in err.splitlines() if "single_instance" in line]
        self.assertEqual(1, len(said), err)
        self.assertRegex(said[0], f"^single_instance: off, .*{why}")
        self.assertNotIn(shell.BUSY, err)

    def test_neg_lock_folder_error_still_opens_the_window(self):
        (self.tmp / "talk").write_text("a file where the folder belongs", encoding="utf-8")
        with mock.patch.object(shell, "time", mock.Mock(wraps=time, sleep=mock.Mock())), \
                mock.patch.object(shell, "published", return_value="a" * 32), \
                mock.patch.object(single_instance, "ask") as ask:
            self.plain_window("talk")
        ask.assert_not_called()

    def test_neg_lock_error_is_never_read_as_another_shell(self):
        for error in (QLockFile.LockError.PermissionError, QLockFile.LockError.UnknownError):
            with self.subTest(error=error.name), self.lock_errors(error, error) as (sleep, ask):
                self.plain_window(error.name)
                sleep.assert_called_once_with(0.2)
                ask.assert_not_called()                                       # nobody holds it: nobody to ask

    def test_neg_one_passing_lock_error_keeps_the_feature(self):
        with self.lock_errors(QLockFile.LockError.PermissionError) as (sleep, ask):
            code, _win, icon, err = self.running(lambda _win, _icon: None)
            sleep.assert_called_once_with(0.2)
            ask.assert_not_called()
        self.assertEqual(0, code)
        icon.show.assert_called_once_with()
        self.assertNotIn("single_instance", err)

    def test_neg_missing_module_is_said_once_and_opens_the_window(self):
        for name in ("jarvis.face.single_instance", "jarvis.face.tray", "jarvis.run_registry"):
            # by hand: patch.dict would also throw out every module main imports meanwhile
            kept, sys.modules[name] = sys.modules[name], None
            try:
                with self.subTest(name=name):
                    self.plain_window(name)
            finally:
                sys.modules[name] = kept


class ServerTests(unittest.TestCase):
    """The pipe itself: a random name, the clients are real QLocalSockets of this process."""

    def setUp(self):
        self.pipe = R.random_id()
        self.shown = mock.Mock()

    def serve(self, deadline=600000):
        """Listening; the deadline is out of reach unless the test is about it."""
        patcher = mock.patch.object(single_instance, "DEADLINE_MS", deadline)
        patcher.start()
        self.addCleanup(patcher.stop)
        server = single_instance.listen(self.pipe, self.shown)
        self.assertIsNot(type(server), single_instance.Refused)
        self.addCleanup(server.close)
        return server

    def client(self, data=b""):
        sock = QLocalSocket()
        self.addCleanup(sock.abort)
        sock.connectToServer(self.pipe)
        self.assertTrue(sock.waitForConnected(CHECK_FLOOR_MS))
        self.send(sock, data)
        return sock

    def send(self, sock, data):
        sock.write(data)
        sock.flush()

    def until(self, condition):
        self.assertTrue(wait_until(condition, CHECK_FLOOR_MS))

    def reply(self, sock):
        """What the server said before it closed the connection."""
        self.until(lambda: sock.state() == QLocalSocket.LocalSocketState.UnconnectedState)
        return bytes(sock.readAll().data())

    def test_neg_pipe_without_user_access_option_fails(self):
        at_listen, listen = [], QLocalServer.listen

        def listening(server, pipe):
            at_listen.append(server.socketOptions())                          # later is too late: the pipe exists
            return listen(server, pipe)
        with mock.patch.object(single_instance._Server, "listen", listening):
            server = self.serve()
        only_this_user = QLocalServer.SocketOption.UserAccessOption
        self.assertEqual(([only_this_user], only_this_user), (at_listen, server.socketOptions()))

    def test_neg_fifth_connection_is_closed(self):
        server = self.serve()
        held = [self.client() for _ in range(4)]
        self.until(lambda: len(server._open) == 4)
        self.assertEqual(b"", self.reply(self.client(single_instance.SHOW)))  # the fifth, even with the right line
        self.shown.assert_not_called()
        self.assertEqual(4, len(server._open))
        self.assertEqual({QLocalSocket.LocalSocketState.ConnectedState}, {sock.state() for sock in held})
        held.pop().abort()                                                    # one goes: its place is free again
        self.until(lambda: len(server._open) == 3)
        for sock in (self.client(), *held):
            self.send(sock, single_instance.SHOW)
            self.assertEqual(single_instance.OK, self.reply(sock))
        self.assertEqual(4, self.shown.call_count)
        self.until(lambda: not server._open)

    def test_neg_silent_client_is_dropped_after_the_deadline(self):
        self.assertEqual(2000, single_instance.DEADLINE_MS)
        server = self.serve(deadline=50)
        for data in (b"", b"sh"):
            with self.subTest(data=data):
                self.assertEqual(b"", self.reply(self.client(data)))
                self.until(lambda: not server._open)
        self.shown.assert_not_called()

    def test_show_line_in_two_pieces_counts(self):
        server = self.serve()
        sock = self.client(b"sh")
        self.until(lambda: [got for _conn, got in server._open.values()] == [b"sh"])
        self.shown.assert_not_called()
        self.send(sock, b"ow\n")
        self.assertEqual(single_instance.OK, self.reply(sock))
        self.shown.assert_called_once_with()

    def test_neg_other_bytes_never_show_the_window(self):
        server = self.serve()
        for data in (b"xshow\n", b"show\nx", b"show\nshow\n", b"SHOW\n", b"\n", b"show \n", b"x" * 200):
            with self.subTest(data=data[:12]):
                self.assertEqual(b"", self.reply(self.client(data)))
        self.shown.assert_not_called()
        self.until(lambda: not server._open)

    def test_neg_client_that_leaves_at_once_costs_nothing(self):
        server = self.serve()
        with contextlib.redirect_stderr(io.StringIO()) as err:               # an error in a slot is only printed
            for data in (b"", b"sh", b"junk"):
                self.client(data).abort()
            self.assertEqual(single_instance.OK, self.reply(self.client(single_instance.SHOW)))
            self.until(lambda: not server._open)
        self.shown.assert_called_once_with()
        self.assertEqual("", err.getvalue())

    def test_neg_close_ends_the_open_connections(self):
        server = self.serve()
        socks = [self.client(), self.client(b"sh")]
        self.until(lambda: len(server._open) == 2)
        self.assertEqual([], server.findChildren(QLocalSocket))               # else a server that goes right after a close crashes
        server.close()                                                        # the window ends before the deadline
        self.assertEqual({}, server._open)
        for sock in socks:
            self.assertEqual(b"", self.reply(sock))
        self.shown.assert_not_called()

    def test_neg_a_read_is_bounded(self):
        server, conn = self.serve(), mock.Mock()
        conn.read.return_value.data.return_value = b"x" * 64
        server._open[-1] = [conn, b""]
        self.addCleanup(server._open.pop, -1, None)
        server._read(-1)
        conn.read.assert_called_once_with(64)
        conn.readAll.assert_not_called()
        conn.disconnectFromServer.assert_called_once_with()
        sock = mock.Mock()
        sock.waitForReadyRead.side_effect = [True, True]
        sock.read.return_value.data.return_value = b"o"
        with mock.patch.object(single_instance, "QLocalSocket", return_value=sock):
            self.assertFalse(single_instance.ask("pipe"))
        self.assertEqual([mock.call(64)] * 3, sock.read.call_args_list)
        sock.readAll.assert_not_called()

    def test_neg_a_client_cannot_fill_the_memory_before_a_read(self):
        server = self.serve()
        self.client()
        self.until(lambda: len(server._open) == 1)
        [(conn, _got)] = server._open.values()
        self.assertEqual(64, conn.readBufferSize())

    def test_neg_connection_that_ended_during_the_show_is_left_alone(self):
        server, conn = self.serve(), mock.Mock()
        conn.read.return_value.data.return_value = single_instance.SHOW
        server._open[-1] = [conn, b""]
        self.shown.side_effect = lambda: server._drop(-1)                     # its deadline came in a nested event loop
        with mock.patch.object(server, "killTimer"):
            server._read(-1)
        self.shown.assert_called_once_with()
        conn.write.assert_not_called()
        conn.disconnectFromServer.assert_not_called()

    def test_neg_a_closed_connection_leaves_no_timer(self):
        server, conn = self.serve(), mock.Mock()
        server._open[-1] = [conn, b""]
        with mock.patch.object(server, "killTimer") as kill:
            server._drop(-1)
        kill.assert_called_once_with(-1)
        conn.deleteLater.assert_called_once_with()
        self.assertEqual({}, server._open)

    def test_neg_stale_pipe_is_removed_before_the_second_try(self):
        calls = mock.Mock()
        calls.listen.side_effect = [False, True]
        with mock.patch.object(single_instance._Server, "listen", calls.listen), \
                mock.patch.object(single_instance._Server, "removeServer", calls.remove):
            server = single_instance.listen("p", self.shown)
        self.assertIs(type(server), single_instance.Refused)                  # never taken over, never a second try
        self.assertEqual("listen", server.reason)
        self.assertEqual([mock.call.listen("p")], calls.mock_calls)

    def test_neg_ask_without_a_pipe_or_an_ok_is_no(self):
        for connected, said in ((False, single_instance.OK), (True, b"no\n"), (True, b"xok\n")):
            with self.subTest(connected=connected, said=said):
                sock = mock.Mock()
                sock.waitForConnected.return_value = connected
                sock.read.return_value.data.return_value = said
                with mock.patch.object(single_instance, "QLocalSocket", return_value=sock):
                    self.assertFalse(single_instance.ask("pipe"))
                self.assertEqual(connected, sock.write.called)


class PublishTests(unittest.TestCase):
    """The published name on disk alone: no window, no pipe; ages are set, never waited for."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root, self.name = Path(folder.name), R.random_id()
        self.path = shell.pipe_file(self.root)
        self.lock = self.path.with_name("face-shell.lock")
        self.path.parent.mkdir(parents=True)
        self.holder = QLockFile(str(self.lock))
        self.assertTrue(self.holder.tryLock(0))
        self.addCleanup(self.holder.unlock)

    def test_publish_writes_exactly_the_name_beside_the_lock(self):
        self.path.with_name(self.path.name + ".tmp").write_bytes(b"half")     # a crash between write and rename
        shell.publish(self.root, self.name)
        self.assertEqual(self.name.encode(), self.path.read_bytes())
        self.assertEqual(["face-shell.lock", "face-shell.lock.pipe"], sorted(p.name for p in self.path.parent.iterdir()))

    def test_neg_name_older_than_the_lock_is_a_dead_shells(self):
        shell.publish(self.root, self.name)
        os.utime(self.lock, ns=(10**18, 10**18))
        for age, want in ((-10**6, None), (0, self.name), (10**6, self.name)):
            with self.subTest(age=age):
                os.utime(self.path, ns=(10**18 + age, 10**18 + age))
                self.assertEqual(want, shell.published(self.root))
        self.holder.unlock()
        self.assertIsNone(shell.published(self.root))                         # no lock: nobody runs
        self.lock.write_bytes(b"")
        os.utime(self.lock, ns=(10**18, 10**18))
        self.assertIsNone(shell.published(self.root))                         # a lock without a holder: nobody runs

    def test_publish_that_fails_once_is_tried_again(self):
        real, left = Path.replace, [PermissionError(13, "in use")]

        def replace(this, target):
            if left:
                raise left.pop()
            return real(this, target)
        with mock.patch.object(Path, "replace", replace), mock.patch.object(shell, "time") as clock:
            shell.publish(self.root, self.name)
        clock.sleep.assert_called_once_with(0.2)
        self.assertEqual(self.name, shell.published(self.root))

    def test_neg_read_is_bounded(self):
        shell.publish(self.root, self.name)
        real, reader = Path.open, mock.MagicMock()
        reader.__enter__.return_value.read.return_value = b"0" * 32
        with mock.patch.object(Path, "open", lambda this, *a, **k: reader if this == self.path else real(this, *a, **k)):
            self.assertEqual("0" * 32, shell.published(self.root))
        reader.__enter__.return_value.read.assert_called_once_with(64)

    def test_unpublish_removes_the_name_and_a_missing_one_is_fine(self):
        shell.publish(self.root, self.name)
        for _again in range(2):
            self.assertIs(True, shell.unpublish(self.root))
            self.assertFalse(self.path.exists())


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


class GuardTests(unittest.TestCase):
    def test_neg_pipe_name_needs_no_new_import(self):
        for module in ("getpass", "hashlib", "os", "secrets", "uuid"):
            self.assertFalse(_import_ok("single_instance.py", module, {module}), module)
        for module in ("os", "secrets", "uuid"):
            self.assertFalse(_import_ok("shell.py", module, {module}), module)

    def test_neg_face_refuses_qtnetwork_tcp_udp_http(self):
        for file_name in ("shell.py", "tray.py", "single_instance.py", "view.py"):
            for name in NET_BANNED:
                self.assertFalse(_import_ok(file_name, "PySide6.QtNetwork", {name}), (file_name, name))
        self.assertFalse(_import_ok("single_instance.py", "PySide6.QtNetwork",
                                    {"QLocalServer", "QLocalSocket", "QTcpServer"}))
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
        for file_name in ("shell.py", "single_instance.py", "view.py"):
            self.assertFalse(_import_ok(file_name, "PySide6.QtGui", {"QIcon"}), file_name)
        # _import_ok lets some face files import any QtGui name, so what every file really imports is pinned here
        self.assertEqual({("tray.py", "QIcon"), ("capture.py", "QGuiApplication"), ("shot_attach.py", "QImage")},
                         {(path.name, name) for path in FACE.rglob("*.py") for module, names in imports(path)
                          if module.startswith("PySide6.QtGui") or (module == "PySide6" and "QtGui" in names)
                          for name in names})
        used = {n.id for n in ast.walk(ast.parse((FACE / "tray.py").read_text(encoding="utf-8"))) if isinstance(n, ast.Name)}
        self.assertFalse(used & {"__import__", "exec", "eval", "compile"})            # an import the guard cannot see

    def test_neg_qtwidgets_only_in_tray_py(self):
        found = {}
        for path in FACE.rglob("*.py"):
            for module, names in imports(path):
                if module.startswith(("PySide6.QtWidgets", "PySide6.QtNetwork")):
                    found[(path.name, module)] = names
        self.assertEqual({("tray.py", "PySide6.QtWidgets"): {"QMenu", "QSystemTrayIcon"},
                          ("shell.py", "PySide6.QtWidgets"): {"QApplication"},
                          ("single_instance.py", "PySide6.QtNetwork"): {"QLocalServer", "QLocalSocket"}}, found)
        self.assertFalse(_import_ok("tray.py", "PySide6.QtWidgets", {"QMenu", "QSystemTrayIcon", "QWidget"}))
        self.assertFalse(_import_ok("view.py", "PySide6.QtWidgets", {"QMenu"}))
        self.assertFalse(_import_ok("tray.py", "PySide6.QtNetwork", {"QLocalSocket"}))


if __name__ == "__main__":
    unittest.main()
