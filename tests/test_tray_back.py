"""VXBACK1: the tray entry "Önceki Sürüme Dön": one question, then jarvis_ctl geri; grey without a version before."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import test_wintray2 as T  # first: it sets the Qt platform  # noqa: I001
from PySide6.QtWidgets import QSystemTrayIcon

from jarvis import app_home
from jarvis.face import launch
from jarvis.run_registry import Ok
from scripts import jarvis_ctl as C
from tests import test_winctl1 as W1

APP, shell, tray = T.APP, T.shell, T.tray
NOW, OLD, OLDER = "a" * 40, "b" * 40, "c" * 40
MADE = time.mktime((2026, 12, 23, 12, 40, 0, 0, 0, -1))         # a fixed local time, no clock is read
NAME = "23.12.2026 12:40 (bbbbbbb)"
UNDATED = "tarihi okunamadı (bbbbbbb)"
ENTRY = "Önceki Sürüme Dön"


def switch(home, previous=OLD, **more):
    """The switch file of this home."""
    app = Path(home) / "build" / "app"
    app.mkdir(parents=True, exist_ok=True)
    (app / "switch.json").write_text(json.dumps({"schema": 1, "active": NOW, "previous": previous, "held": None, **more}),
                                     encoding="utf-8")


def stored(home, commit=OLD, made=MADE):
    """A stored copy whose manifest was written at ``made``."""
    copy = Path(home) / "build" / "app" / "store" / commit
    copy.mkdir(parents=True)
    (copy / "manifest.json").write_bytes(b"{}")
    os.utime(copy / "manifest.json", (made, made))
    return copy


class NameTests(unittest.TestCase):
    """shell.version_before over real files in a temp home."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(os.path.realpath(tmp.name))

    def test_neg_no_switch_file_no_version(self):
        self.assertIsNone(shell.version_before(self.home))

    def test_neg_no_previous_no_version(self):
        stored(self.home)
        switch(self.home, None)
        self.assertIsNone(shell.version_before(self.home))

    def test_neg_a_switch_file_that_cannot_be_read_names_nothing(self):
        stored(self.home)
        file = self.home / "build" / "app" / "switch.json"
        good = json.dumps({"schema": 1, "active": NOW, "previous": OLD, "held": None})
        for raw in ("", "{", "[]", "null", good.replace(OLD, "B" * 40), good.replace(OLD, "../" + "b" * 37),
                    good.replace(OLD, "b" * 39), good.replace(OLD, NOW), good.replace("1", "2"), good[:-1] + ', "x": 1}'):
            with self.subTest(raw=raw):
                file.write_text(raw, encoding="utf-8")
                self.assertIsNone(shell.version_before(self.home))
        file.unlink()
        file.mkdir()                                            # a folder in its place
        self.assertIsNone(shell.version_before(self.home))

    def test_neg_a_copy_whose_folder_is_gone_is_no_version(self):
        switch(self.home)
        self.assertIsNone(shell.version_before(self.home))

    def test_neg_no_home_no_version(self):
        self.assertIsNone(shell.version_before(None))

    def test_neg_a_pack_without_app_switch_has_no_version(self):
        stored(self.home)
        switch(self.home)
        with mock.patch.dict(sys.modules, {"jarvis.app_switch": None}):
            self.assertIsNone(shell.version_before(self.home))

    def test_neg_an_unreadable_date_is_said_never_guessed(self):
        manifest = stored(self.home) / "manifest.json"
        switch(self.home)
        with mock.patch.object(shell.time, "localtime", side_effect=OverflowError("far")):
            self.assertEqual(UNDATED, shell.version_before(self.home))
        manifest.unlink()
        self.assertEqual(UNDATED, shell.version_before(self.home))

    def test_the_name_is_date_time_and_short_commit_of_the_previous_copy(self):
        stored(self.home)
        stored(self.home, NOW, MADE + 86400)
        switch(self.home)
        self.assertEqual(NAME, shell.version_before(self.home))


class _Tray(W1._Window):
    """The real window, the real menu and the real files; only the process start is a fake."""
    __test__ = False

    def setUp(self):
        super().setUp()
        self.root = Path(os.path.realpath(self.root))
        self.script = self.root / "scripts" / "jarvis_ctl.py"
        for patch in (mock.patch.object(shell, "ROOT", self.root),
                      mock.patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True)):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(APP.setWindowIcon, APP.windowIcon())
        stored(self.root)
        switch(self.root)
        self.go("reader")

    def stow(self, wired=True):
        if wired:
            self.wire()
        self.icon = shell.stow(APP, self.win, tray, lambda: shell.version_before(shell.data_root()))[1]
        self.addCleanup(self.icon.deleteLater)

    def entry(self):
        """Open the menu; its way back."""
        menu = self.icon.contextMenu()
        menu.aboutToShow.emit()
        return next(a for a in menu.actions() if a.text() == ENTRY)

    def choose(self):
        self.entry().trigger()
        T.shell2.frame(self, self.win)

    def argv(self):
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        return [str(pythonw if pythonw.is_file() else sys.executable), str(self.script), "geri",
                "--root", str(self.root), "--from-window", str(APP.applicationPid())]


@T.needs_widgets
class TrayBackTests(_Tray):
    __test__ = True

    def setUp(self):
        super().setUp()
        self.stow()

    def test_neg_no_older_copy_is_grey(self):
        switch(self.root, None)
        entry = self.entry()
        self.assertFalse(entry.isEnabled())
        entry.trigger()                                         # a grey entry does nothing
        self.assertFalse(self.popup())
        self.assertEqual([], self.runs)
        self.stays()

    def test_neg_no_at_the_question_changes_nothing(self):
        file = self.root / "build" / "app" / "switch.json"
        before = file.read_bytes()
        self.choose()
        self.assertTrue(self.popup())
        self.assertTrue(self.item("ctlNo").property("activeFocus"))     # a stray Enter changes nothing
        self.click("ctlNo")
        self.assertFalse(self.popup())
        self.assertEqual(([], 0, before), (self.runs, self.said.count(), file.read_bytes()))
        self.stays()

    def test_neg_a_failed_switch_keeps_the_running_app(self):
        for proc in (OSError("no"), SimpleNamespace(poll=lambda: 2)):   # never started; started and already gone
            with self.subTest(proc=type(proc).__name__):
                self.proc = proc
                self.win.setProperty("notice", "")
                self.choose()
                self.click("ctlYes")
                self.assertEqual(shell.CTL_FAIL, self.win.property("notice"))
                self.stays()
        self.proc = SimpleNamespace(poll=lambda: None)                  # it can be asked again
        self.choose()
        self.click("ctlYes")
        self.quit_once()

    def test_neg_a_menu_never_opened_has_it_grey(self):
        self.assertFalse(next(a for a in self.icon.contextMenu().actions() if a.text() == ENTRY).isEnabled())

    def test_neg_the_menu_looks_each_time_it_opens(self):
        seen = []
        for previous in (OLD, None, OLD):
            switch(self.root, previous)
            seen.append(self.entry().isEnabled())
        (self.root / "build" / "app" / "switch.json").write_bytes(b"{")
        seen.append(self.entry().isEnabled())
        self.assertEqual([True, False, True, False], seen)

    def test_neg_a_version_that_went_while_the_menu_stood_open_asks_nothing(self):
        entry = self.entry()
        switch(self.root, None)
        entry.trigger()
        T.shell2.frame(self, self.win)
        self.assertFalse(self.popup())
        self.assertEqual("", self.win.property("ctlAsk"))
        self.stays()

    def test_neg_a_version_that_went_or_changed_after_the_question_starts_nothing(self):
        stored(self.root, OLDER)
        for previous in (None, OLDER):
            with self.subTest(previous=previous):
                switch(self.root)
                self.win.setProperty("notice", "")
                self.choose()
                switch(self.root, previous)
                self.click("ctlYes")
                self.assertEqual(([], shell.CTL_FAIL), (self.runs, self.win.property("notice")))
                self.stays()

    def test_the_question_names_the_version_and_that_the_talk_stays(self):
        self.choose()
        self.assertEqual(f"Önceki sürüme dönülsün mü? Gelecek sürüm: {NAME}. Konuşma olduğu gibi kalır.",
                         self.text("ctlQuestion"))
        self.assertEqual(("Evet", "Vazgeç"), (self.text("ctlYes"), self.text("ctlNo")))

    def test_the_question_says_when_the_date_cannot_be_read(self):
        (self.root / "build" / "app" / "store" / OLD / "manifest.json").unlink()
        self.choose()
        self.assertIn(f"Gelecek sürüm: {UNDATED}.", self.text("ctlQuestion"))

    def test_the_question_comes_from_a_hidden_window_too(self):
        self.win.hide()
        self.choose()
        self.assertTrue(self.win.isVisible())
        self.assertTrue(self.popup())

    def test_yes_calls_the_way_back_once(self):
        self.choose()
        self.click("ctlYes")
        self.assertEqual([self.argv()], self.runs)
        self.win.ctlConfirmed.emit("geri")                      # a second yes
        self.assertEqual(1, len(self.runs))
        self.quit_once()

    def test_the_command_line_is_one_that_ctl_takes(self):
        (self.root / "jarvis" / "face").mkdir(parents=True)
        (self.root / "jarvis" / "face" / "launch.py").write_bytes(b"")
        self.choose()
        self.click("ctlYes")
        self.assertNotIsInstance(C.parse_argv(self.runs[0][2:]), (str, type(None)))

    def test_it_stands_between_restart_and_kapat(self):
        said = [a.text() for a in self.icon.contextMenu().actions() if not a.isSeparator()]
        at = said.index(ENTRY)
        self.assertEqual([tray.RESTART, ENTRY, tray.QUIT], said[at - 1:at + 2])
        self.assertEqual(1, said.count(ENTRY))


@T.needs_widgets
class SetupTests(_Tray):
    __test__ = True

    def test_neg_service_elsewhere_is_grey(self):
        self.stow(wired=False)                                  # main wires ctl only for this machine's service
        self.assertFalse(self.entry().isEnabled())

    def test_neg_the_entry_is_grey_in_a_pack_without_app_switch(self):
        self.stow()                                             # wired: only the missing module can make it grey
        self.assertTrue(self.entry().isEnabled())
        with mock.patch.dict(sys.modules, {"jarvis.app_switch": None}):
            entry = self.entry()
            self.assertFalse(entry.isEnabled())
            entry.trigger()
        self.assertFalse(self.popup())
        self.assertEqual([], self.runs)

    def test_neg_a_caller_that_names_no_version_gets_no_entry(self):
        none = lambda *_a: None  # noqa: E731
        for more in ((), (none, none), (none, none, None), (none, None, none)):
            with self.subTest(given=len(more)):
                icon = tray.make(APP, APP.windowIcon(), none, none, none, *more)
                self.addCleanup(icon.deleteLater)
                self.assertNotIn(ENTRY, [a.text() for a in icon.contextMenu().actions()])

    def test_a_marked_copy_reads_the_switch_file_of_its_home(self):
        home = self.root / "home"
        code = home / "build" / "app" / "store" / NOW / "app"
        code.mkdir(parents=True)
        (home / "scripts").mkdir()
        (home / "scripts" / "jarvis_ctl.py").write_bytes(b"")
        self.assertEqual("Ok", type(app_home.write(code, home=home)).__name__)
        stored(code, OLDER)
        switch(code, OLDER)                                     # the copy's own file is nobody's
        with mock.patch.object(shell, "ROOT", code):
            self.stow()
            self.assertFalse(self.entry().isEnabled())
            stored(home)
            switch(home)
            self.choose()
            self.assertIn(NAME, self.text("ctlQuestion"))
            self.click("ctlYes")
        self.assertEqual(1, len(self.runs))
        self.assertEqual(["geri", "--root", str(home)], self.runs[0][2:5])


@T.needs_widgets
class MainTests(_Tray):
    """H149: shell.main itself wires the real window and the real menu; only the process start is a fake."""
    __test__ = True

    def main(self, loop, address=""):
        key = mock.Mock()                                       # QQuickStyle below: the window is loaded already
        mode = "remote" if address else "local"
        choice = SimpleNamespace(mode=mode, address=address, service=SimpleNamespace(reason="unpaired"))
        made, real = [], tray.make

        def make(*args):
            made.append(real(*args))
            return made[-1]

        def run():
            self.icon = made[0]
            loop()
            return 0
        import jarvis.run_registry as R
        self.addCleanup(APP.setQuitOnLastWindowClosed, APP.quitOnLastWindowClosed())
        with mock.patch.object(shell.connect.keystore, "default", return_value=key), \
                mock.patch.object(shell.connect, "choose", return_value=choice), \
                mock.patch.object(shell, "SAMPLE_LOCK", self.root / "face-sample.lock"), \
                mock.patch.object(R, "register", return_value=Ok("")), \
                mock.patch.object(shell, "build", return_value=(self.win, None)), \
                mock.patch.object(launch, "run", self.run_), \
                mock.patch.object(tray, "make", make), \
                mock.patch.object(shell, "QQuickStyle"), \
                mock.patch.object(APP, "exec", run):
            self.assertEqual(0, shell.main([]))
        self.addCleanup(self.icon.deleteLater)
        self.assertEqual(1, len(made))

    def test_main_path_menu_question_yes_one_geri(self):
        def loop():
            self.assertTrue(self.entry().isEnabled())
            self.choose()
            self.assertIn(NAME, self.text("ctlQuestion"))
            self.assertEqual([], self.runs)                     # nothing starts before the yes
            self.click("ctlYes")
            self.assertEqual([self.argv()], self.runs)
            self.quit_once()
            ran.append(True)
        ran = []
        self.main(loop)
        self.assertEqual([True], ran)

    def test_neg_main_without_a_version_before_is_grey(self):
        switch(self.root, None)
        seen = []
        self.main(lambda: seen.append(self.entry().isEnabled()))
        self.assertEqual([False], seen)

    def test_neg_main_with_the_service_elsewhere_is_grey(self):
        seen = []
        self.main(lambda: seen.append(self.entry().isEnabled()), "http://192.0.2.7:1")
        self.assertEqual([False], seen)


if __name__ == "__main__":
    unittest.main()
