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
    """A stored copy of ``home`` whose manifest was written at ``made``."""
    copy = Path(home) / "build" / "app" / "store" / commit
    (copy / "app").mkdir(parents=True)
    app_home.write(copy / "app", home=home)                     # refused when home is a copy itself: then there is no mark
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
            self.assertEqual((UNDATED, OLD), shell.version_before(self.home))
        manifest.unlink()
        self.assertEqual((UNDATED, OLD), shell.version_before(self.home))

    def test_neg_a_home_that_is_no_folder_path_has_no_version(self):
        stored(self.home)
        switch(self.home)
        for home in (42, 4.2, True, b"x", os.fsencode(self.home), bytearray(b"x"), [], [str(self.home)], (), {}, object(),
                     Path, "", "\0", "x" * 40000, self.home / "none", self.home / "build" / "app" / "switch.json"):
            with self.subTest(home=repr(home)[:40]):
                self.assertIsNone(shell.version_before(home))
        self.assertEqual((NAME, OLD), shell.version_before(str(self.home)))

    def test_neg_a_copy_that_is_not_whole_is_no_version(self):
        copy = stored(self.home)
        switch(self.home)
        mark = copy / "app" / app_home.MARKER
        good = mark.read_bytes()
        other = self.home / "other"
        other.mkdir()
        for raw in (b"", b"{", b"[]", good[:-3], good.replace(b'"schema"', b'"s"'), b"\xff" * 9, b" " * 100000):
            with self.subTest(raw=raw[:20]):
                mark.write_bytes(raw)
                self.assertIsNone(shell.version_before(self.home))
        mark.unlink()
        self.assertIsNone(shell.version_before(self.home))      # no mark
        self.assertEqual("Ok", type(app_home.write(copy / "app", home=other)).__name__)
        self.assertIsNone(shell.version_before(self.home))      # a whole copy, but of another home
        mark.write_bytes(good)
        self.assertEqual((NAME, OLD), shell.version_before(self.home))
        mark.unlink()
        (copy / "app").rmdir()
        self.assertIsNone(shell.version_before(self.home))      # no code in it
        (copy / "app").write_bytes(b"")
        self.assertIsNone(shell.version_before(self.home))      # a file in its place
        (copy / "app").unlink()
        (copy / "manifest.json").unlink()
        copy.rmdir()
        copy.write_bytes(b"")
        self.assertIsNone(shell.version_before(self.home))      # a file in the place of the copy

    def test_the_name_is_date_time_and_short_commit_of_the_previous_copy(self):
        stored(self.home)
        stored(self.home, NOW, MADE + 86400)
        switch(self.home)
        self.assertEqual((NAME, OLD), shell.version_before(self.home))


class SignTests(unittest.TestCase):
    """wire_ctl with a fake window and a fake process: when the look after Evet lets the window go."""
    TEXT = f"7 {OLD}\n".encode("ascii")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        (self.root / "scripts").mkdir()
        (self.root / "scripts" / "jarvis_ctl.py").write_bytes(b"")
        stored(self.root)
        switch(self.root)
        self.sign = self.root / "build" / "app" / "geri.txt"
        self.code, self.mic, self.runs, slot = None, True, [], []
        self.props = {"ctlCommit": OLD}
        win = SimpleNamespace(ctlConfirmed=SimpleNamespace(connect=slot.append), quietMic=lambda: self.mic,
                              setProperty=self.props.__setitem__, property=self.props.get)
        starter = SimpleNamespace(run=self.run_, _start=launch._start, _exited=launch._exited, Refused=launch.Refused)
        patch = mock.patch.object(shell, "ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)
        self.look = shell.wire_ctl(SimpleNamespace(applicationPid=lambda: 7), win, starter, True)
        self.yes = slot[0]

    def run_(self, argv):
        self.runs.append(argv)
        return SimpleNamespace(poll=lambda: self.code)

    def seen(self):
        return self.props.get("quitNow"), self.props.pop("notice", "")

    def test_neg_only_the_exact_sign_closes_the_window(self):
        self.yes("geri")
        self.assertEqual((None, ""), self.seen())
        for raw in (b"", self.TEXT[:-1], self.TEXT + b"\n", self.TEXT.replace(b"7", b"8"), self.TEXT.replace(b"b", b"c"),
                    self.TEXT.upper(), self.TEXT.replace(b"\n", b"\r\n"), b" " + self.TEXT, b"x" * 100000):
            with self.subTest(raw=raw[:12]):
                self.sign.write_bytes(raw)
                self.look()
                self.assertEqual((None, ""), self.seen())
        self.sign.unlink()
        self.sign.mkdir()                                       # a folder in its place
        self.look()
        self.assertEqual((None, ""), self.seen())
        self.sign.rmdir()
        self.sign.write_bytes(self.TEXT)
        self.look()
        self.assertEqual((True, ""), self.seen())
        self.yes("geri")                                        # on its way out: nothing starts any more
        self.yes("restart")
        self.assertEqual(1, len(self.runs))

    def test_neg_the_sign_of_an_earlier_geri_closes_nothing(self):
        self.sign.write_bytes(self.TEXT)
        self.yes("geri")
        self.look()
        self.assertEqual((1, (None, "")), (len(self.runs), self.seen()))

    def test_neg_an_old_sign_that_cannot_be_removed_starts_nothing(self):
        self.sign.mkdir()
        self.yes("geri")
        self.assertEqual(([], (None, shell.CTL_FAIL)), (self.runs, self.seen()))

    def test_neg_a_geri_that_ended_closes_nothing_even_with_its_sign(self):
        for code in (*shell.CTL_LINES, 0, 11, -1073741819):
            with self.subTest(code=code):
                self.code = None
                self.yes("geri")
                self.sign.write_bytes(self.TEXT)
                self.code = code
                self.look()                                     # 1..10: ctl has said it in its own box, nothing is added
                self.assertEqual((None, "" if 1 <= code <= 10 else shell.CTL_FAIL), self.seen())
                self.look()
                self.assertEqual((None, ""), self.seen())
        self.assertEqual(13, len(self.runs))                    # each time it could be asked again

    def test_neg_a_microphone_that_does_not_stop_keeps_the_window_until_it_does(self):
        self.yes("geri")
        self.sign.write_bytes(self.TEXT)
        self.mic = False
        self.look()
        self.assertEqual((None, ""), self.seen())
        self.mic = True
        self.look()
        self.assertEqual((True, ""), self.seen())

    def test_neg_a_second_yes_while_geri_works_starts_nothing(self):
        self.yes("geri")
        for cmd in ("geri", "restart", "stop"):
            with self.subTest(cmd=cmd):
                self.yes(cmd)
                self.assertEqual((1, (None, shell.CTL_BUSY)), (len(self.runs), self.seen()))

    def test_neg_the_looks_have_an_end(self):
        self.yes("geri")                                        # the first look
        for _ in range(shell.CTL_TICKS - 2):
            self.look()
        self.yes("restart")
        self.assertEqual((None, shell.CTL_BUSY), self.seen())
        self.look()                                             # the last one
        self.sign.write_bytes(self.TEXT)
        self.look()
        self.assertEqual((None, ""), self.seen())
        self.yes("restart")
        self.assertEqual((2, (True, "")), (len(self.runs), self.seen()))

    def test_the_looks_last_longer_than_ctl_waits_for_its_turn(self):
        self.assertGreater(shell.CTL_TICKS * shell.NOTE_TICK_MS / 1000, C.COMMAND_WAIT)
        self.assertEqual(C.SIGN, self.sign.relative_to(self.root).as_posix())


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
        self.lets_go = True                                     # geri is past its refusals as soon as it runs
        self.go("reader")

    def run_(self, argv):
        proc = super().run_(argv)
        if self.lets_go and "geri" in argv:
            self.sign(argv)
        return proc

    def sign(self, argv):
        (Path(argv[argv.index("--root") + 1]) / "build" / "app" / "geri.txt").write_bytes(
            f"{APP.applicationPid()} {argv[-1]}\n".encode("ascii"))

    def wire(self, recorded=True):
        wire_ctl = shell.wire_ctl
        with mock.patch.object(shell, "wire_ctl", lambda *a: setattr(self, "look", wire_ctl(*a))):
            super().wire(recorded)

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
                "--root", str(self.root), "--from-window", str(APP.applicationPid()), "--commit", OLD]


@T.needs_widgets
class TrayBackTests(_Tray):
    __test__ = True

    def setUp(self):
        super().setUp()
        self.stow()

    def judged_by_geri(self, code=8):
        """Evet: geri gets the commit that the question named, refuses with its own box; the window adds no word."""
        self.runs.clear()
        self.win.setProperty("notice", "")
        self.lets_go, self.proc = False, SimpleNamespace(poll=lambda: None)
        self.click("ctlYes")
        self.assertEqual([self.argv()], self.runs)
        self.proc.poll = lambda: code
        self.look()
        self.assertEqual("", self.win.property("notice"))
        self.stays()
        self.lets_go, self.proc = True, SimpleNamespace(poll=lambda: None)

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
        for proc, notice in ((OSError("no"), shell.CTL_FAIL),           # never started
                             (SimpleNamespace(poll=lambda: -1073741819), shell.CTL_FAIL),  # already gone, without a word
                             (SimpleNamespace(poll=lambda: 2), "")):    # already gone, after its own message box
            with self.subTest(notice=notice):
                self.proc = proc
                self.win.setProperty("notice", "")
                self.choose()
                self.click("ctlYes")
                self.assertEqual(notice, self.win.property("notice"))
                self.stays()
        self.proc = SimpleNamespace(poll=lambda: None)                  # it can be asked again
        self.choose()
        self.click("ctlYes")
        self.quit_once()

    def test_neg_a_refused_geri_keeps_the_window_open(self):
        self.lets_go = False
        for code in shell.CTL_LINES:
            with self.subTest(code=code):
                self.proc = SimpleNamespace(poll=lambda: None)
                self.choose()
                self.click("ctlYes")
                self.look()                                     # geri still looks at what it has: nobody closes
                self.stays()
                self.proc.poll = lambda code=code: code
                self.look()
                self.stays()
                self.assertEqual("", self.win.property("notice"))   # geri has said why in its own box
        self.assertEqual([self.argv()] * 10, self.runs)         # and it could be asked again each time

    def test_neg_a_damaged_copy_before_keeps_the_entry_grey(self):
        mark = self.root / "build" / "app" / "store" / OLD / "app" / app_home.MARKER
        good, seen = mark.read_bytes(), []
        for raw in (good, b"{", good):
            mark.write_bytes(raw)
            seen.append(self.entry().isEnabled())
        mark.unlink()
        seen.append(self.entry().isEnabled())
        mark.parent.rmdir()
        entry = self.entry()
        seen.append(entry.isEnabled())
        self.assertEqual([True, False, True, False, False], seen)
        entry.trigger()
        self.assertFalse(self.popup())
        self.assertEqual([], self.runs)
        self.stays()

    def test_neg_a_second_request_does_not_change_the_open_question(self):
        stored(self.root, OLDER)
        self.choose()
        asked = self.text("ctlQuestion")
        switch(self.root, OLDER)
        self.choose()
        self.assertTrue(self.popup())
        self.assertEqual((asked, OLD), (self.text("ctlQuestion"), self.win.property("ctlCommit")))
        self.judged_by_geri()                                   # the yes is for OLD, and that one went
        self.choose()                                           # a new question names what stands there now
        self.assertIn("(ccccccc)", self.text("ctlQuestion"))
        self.click("ctlNo")
        switch(self.root)
        self.choose()                                           # also after Vazgeç
        self.assertIn("(bbbbbbb)", self.text("ctlQuestion"))
        next(a for a in self.icon.contextMenu().actions() if a.text() == tray.RESTART).trigger()
        T.shell2.frame(self, self.win)
        self.assertEqual("Yeniden başlatılsın mı?", self.text("ctlQuestion"))
        switch(self.root, OLDER)
        self.choose()                                           # the open question was another one: this is a new one
        self.assertIn("(ccccccc)", self.text("ctlQuestion"))
        self.click("ctlYes")
        self.assertEqual([OLD, OLDER], [argv[-1] for argv in self.runs])
        self.quit_once()

    def test_neg_a_question_of_kapat_in_between_is_not_the_open_question(self):
        self.choose()
        self.click("ctlNo")
        next(a for a in self.icon.contextMenu().actions() if a.text() == tray.QUIT).trigger()
        T.shell2.frame(self, self.win)
        self.assertTrue(self.popup())
        stored(self.root, OLDER)
        switch(self.root, OLDER)
        self.choose()                                           # a new question: it names what stands there now
        self.assertIn("(ccccccc)", self.text("ctlQuestion"))
        self.click("ctlYes")
        self.assertEqual([OLDER], [argv[-1] for argv in self.runs])
        self.quit_once()

    def test_neg_another_commit_with_the_same_name_is_not_the_one_handed_over(self):
        twin = OLD[:7] + "d" * 33
        stored(self.root, twin)                                 # the same minute and the same seven signs
        self.choose()
        switch(self.root, twin)
        self.assertEqual((NAME, twin), shell.version_before(self.root))
        self.judged_by_geri()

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

    def test_neg_a_version_that_went_does_not_bring_up_a_hidden_window(self):
        self.win.hide()
        entry = self.entry()
        switch(self.root, None)
        entry.trigger()
        APP.processEvents()
        self.assertEqual((False, "", []), (self.win.isVisible(), self.win.property("ctlAsk"), self.runs))

    def test_neg_another_version_at_the_yes_is_answered_by_geri_itself(self):
        stored(self.root, OLDER)
        for previous in (None, OLDER):
            with self.subTest(previous=previous):
                switch(self.root)
                self.win.setProperty("notice", "")
                self.choose()
                switch(self.root, previous)
                self.judged_by_geri()

    def test_neg_exit_one_adds_no_second_message(self):
        self.choose()
        self.judged_by_geri(1)

    def test_neg_after_vazgec_the_next_question_names_the_version_of_that_moment(self):
        """F11: geri, Vazgeç, a question from inside the window (the ring menu asks that way), then geri again."""
        stored(self.root, OLDER)
        for cmd in ("stop", "restart"):
            with self.subTest(cmd=cmd):
                switch(self.root)
                self.choose()
                self.assertIn("(bbbbbbb)", self.text("ctlQuestion"))
                self.click("ctlNo")
                self.win.setProperty("ctlAsk", cmd)
                T.shell2.frame(self, self.win)
                self.assertTrue(self.popup())
                switch(self.root, OLDER)
                self.choose()
                self.assertIn("(ccccccc)", self.text("ctlQuestion"))
                self.assertEqual(OLDER, self.win.property("ctlCommit"))
                self.click("ctlNo")

    def test_neg_a_question_of_the_window_over_the_open_one_ends_it(self):
        """The same without Vazgeç: Kapat of the window takes the place of the open geri question."""
        stored(self.root, OLDER)
        self.choose()
        self.win.setProperty("ctlAsk", "stop")
        T.shell2.frame(self, self.win)
        switch(self.root, OLDER)
        self.choose()
        self.assertIn("(ccccccc)", self.text("ctlQuestion"))
        self.click("ctlYes")
        self.assertEqual([OLDER], [argv[-1] for argv in self.runs])
        self.quit_once()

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
        self.assertEqual(("geri", self.root, APP.applicationPid(), OLD), C.parse_argv(self.runs[0][2:]))

    def test_the_menu_hands_over_the_commit_that_the_question_named(self):
        stored(self.root, OLDER)
        switch(self.root, OLDER)
        self.choose()
        self.assertIn("(ccccccc)", self.text("ctlQuestion"))
        self.click("ctlYes")
        self.assertEqual([[*self.argv()[:-1], OLDER]], self.runs)
        self.quit_once()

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

    def test_the_tick_of_main_closes_the_window_once_geri_says_so(self):
        def loop():
            self.choose()
            self.click("ctlYes")
            self.icon.on_tick()
            self.stays()
            self.sign(self.runs[0])
            self.icon.on_tick()
            self.quit_once()
            ran.append(True)
        ran, self.lets_go = [], False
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
