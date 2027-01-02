"""WINCTL1: "Yeniden Başlat" and "JARVIS'i Kapat" in the tray, asked in the window, jarvis_ctl --from-window, and
where the shortcuts live. Fakes only: no process, no Win32 handle, no real run record, no shortcut on this PC."""
from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import test_wintray2 as T  # first: it sets the Qt platform  # noqa: I001
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QWindow
from PySide6.QtTest import QSignalSpy, QTest

from jarvis.face import jobs_view, launch
from jarvis.job_registry import Job, View
from tests import test_jarvis_ctl as J
from tests.loose_wrappers import class_name

APP, shell, C, R, World, rec = T.APP, T.shell, J.C, J.R, J.World, J.rec
WIN = 500                    # the window's pid
SEEN = QWindow.Visibility
SAYS = "belirsiz shell 500: "


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


def setUpModule():
    J.setUpModule()


def tearDownModule():
    J.tearDownModule()


class FromWindowTests(unittest.TestCase):
    """jarvis_ctl stop|restart --from-window PID on a fake process table."""

    def setUp(self):
        self.rt = J.fresh()

    def ctl(self, cmd, w, pid=WIN, parent=J.PARENT, closes=True, **deps):
        """One run; closes: the window ends while ctl waits for it, as after a real Evet."""
        def wait(h, ms):
            if closes and h.pid == pid:
                w.procs[pid][1] = False
            return w.wait(h, ms)
        return C.run([cmd, "--root", str(self.rt), "--from-window", str(pid)], w.deps(**{"wait": wait, **deps}),
                     self_pid=J.SELF, parent_pid=parent)

    def both(self, **kw):
        rec(self.rt, "service_host", 101, 1001)
        rec(self.rt, "shell", WIN, 5005)
        return World({101: 1001, WIN: 5005}, **kw)

    def nothing(self, w, code, line):
        self.assertEqual((3, [line], []), (code, w.lines, w.events))           # nothing ended, nothing started
        self.assertTrue(all(h.closed for h in w.handles))

    def test_neg_from_window_wrong_creation_time_refused(self):
        w = self.both()
        w.procs[WIN][0] = 5006                                                 # the pid was given to another process
        self.nothing(w, self.ctl("stop", w), SAYS + "başka süreç")
        self.assertEqual([], w.waits)                                          # it is not even waited for

    def test_neg_from_window_unreadable_creation_time_refused(self):
        for told in (None, True, "5005"):
            with self.subTest(told=told):
                w = self.both()
                self.nothing(w, self.ctl("stop", w, process_times=lambda _h, told=told: told), SAYS + "zaman okunamadı")
                self.assertEqual([], w.waits)

    def test_neg_from_window_timeout_ends_nothing(self):
        for cmd in ("stop", "restart"):
            with self.subTest(cmd=cmd):
                w = self.both()
                self.nothing(w, self.ctl(cmd, w, closes=False), SAYS + "pencere kapanmadı")
                self.assertEqual([20000], w.waits)                             # once, at most 20 s

    def test_neg_from_window_odd_wait_ends_nothing(self):
        for told in (None, False, 0x80, 0xFFFFFFFF):
            with self.subTest(told=told):
                w = self.both()
                self.nothing(w, self.ctl("stop", w, wait=lambda _h, _ms, told=told: told), SAYS + f"bekleme {told}")

    def test_neg_from_window_that_cannot_be_opened_ends_nothing(self):
        w = self.both(denied={WIN})
        self.nothing(w, self.ctl("stop", w), SAYS + "açılamadı 5")
        w = self.both()
        self.nothing(w, self.ctl("stop", w, open_process=mock.Mock(side_effect=OSError)), SAYS + "açılamadı")

    def test_neg_unrecorded_process_is_no_target(self):
        rec(self.rt, "service_host", 101, 1001)
        rec(self.rt, "watch", 102, 2002)
        w = World({101: 1001, 102: 2002, WIN: 5005})
        self.nothing(w, self.ctl("stop", w), SAYS + "kayıt yok")
        self.assertEqual([], w.opened)                                         # not looked up by anything else
        self.nothing(w := World({101: 1001, 102: 2002}), self.ctl("stop", w, pid=102), "belirsiz shell 102: kayıt yok")

    def test_neg_invalid_record_ends_nothing(self):
        w = self.both()
        J.put(self.rt, "watch.json", J.body(self.rt, "launch", 102, 2002))
        self.nothing(w, self.ctl("stop", w), "kayıt geçersiz: watch.json: kind/stem")
        self.assertEqual([], w.opened)

    def test_neg_from_window_arguments(self):
        head = ["stop", "--root", str(self.rt)]
        for argv in (head + ["--from-window"], head + ["--from-window", "0"], head + ["--from-window", "-5"],
                     head + ["--from-window", "05"], head + ["--from-window", " 5"], head + ["--from-window", "5\n"],
                     head + ["--from-window", "٥"], head + ["--from-window", ""], head + ["--from-window", "4294967296"],
                     head + ["--from-windows", "500"], head + ["--from-window", "500", "x"],
                     ["start"] + head[1:] + ["--from-window", "500"], ["status"] + head[1:] + ["--from-window", "500"]):
            with self.subTest(argv=argv[3:], cmd=argv[0]):
                w = self.both()
                self.assertEqual(2, C.run(argv, w.deps(), self_pid=J.SELF, parent_pid=J.PARENT))
                self.assertEqual(([], []), (w.opened, w.events))
        self.assertEqual(("stop", 0xFFFFFFFF), C.parse_argv(head + ["--from-window", "4294967295"])[::2])

    def test_neg_ctl_still_never_ends_parent(self):
        for pid in (J.SELF, J.PARENT):
            with self.subTest(pid=pid):
                self.rt = J.fresh()
                w = self.both()
                rec(self.rt, "launch", pid, 7007)
                w.procs[pid] = [7007, True]
                self.assertEqual(4, self.ctl("stop", w))
                self.assertEqual([101], w.terminated())
                self.assertTrue(w.procs[pid][1])

    def test_neg_only_the_window_that_was_waited_for_is_skipped(self):
        w = self.both()                                                        # a new window took the pid and the record

        def wait(h, ms):
            if h.pid == WIN and not w.waits:
                w.procs[WIN] = [6006, True]
                rec(self.rt, "shell", WIN, 6006)
                w.waits.append(ms)
                return C.WAIT_OBJECT_0
            return w.wait(h, ms)
        self.assertEqual(4, self.ctl("stop", w, parent=WIN, wait=wait))        # our parent's pid: never ended, and said
        self.assertEqual([101], w.terminated())
        self.assertNotIn("kapandı shell 500", w.lines)

    def test_close_ends_service_and_window(self):
        w = self.both()
        self.assertEqual(0, self.ctl("stop", w, parent=WIN))                   # the window is ctl's own parent
        self.assertEqual([("terminate", 101)], w.events)
        self.assertEqual([], [p for p, (_t, alive) in w.procs.items() if alive])
        self.assertEqual((WIN, C.ALIVE_ACCESS), w.opened[0][::-1])             # first, and with no right to end it
        self.assertEqual(["durduruldu service_host 101", "kapandı shell 500"], sorted(w.lines))
        self.assertTrue(all(h.closed for h in w.handles))

    def test_window_that_closed_before_ctl_looked(self):
        w = self.both()
        w.procs[WIN][1] = False
        self.assertEqual(0, self.ctl("stop", w, parent=WIN))
        self.assertEqual([101], w.terminated())

    def test_restart_starts_once(self):
        w = self.both()

        def up():
            if 201 not in w.procs:
                w.procs[201] = [2001, True]
                rec(self.rt, "service_host", 201, 2001)
        w.on_sleep = up
        self.assertEqual(0, self.ctl("restart", w, parent=WIN))
        self.assertEqual([("terminate", 101), ("spawn",)], w.events)           # stopped first, then one start
        self.assertEqual([], w.errors)


class Desk:
    """The few PowerShell lines of shortcut_script on an in-memory disk; any other line is an error."""
    ENV = {"$d": "D:", "$p": "P:"}

    def __init__(self, files=(), programs="P:"):
        self.files, self.env = dict(files), {"$p": programs}

    def put(self, script):
        out, v, link = [], {}, None
        steps = script.split("\n")
        tail = next(i for i, s in enumerate(steps) if s.startswith("Get-ChildItem ") and "-cne $g }" in s)
        for s in steps[:tail]:
            if s.startswith(("$ErrorAction", "[Console]", "$w=New-Object", "if(-not (Test-Path -LiteralPath $m)){[void](New-Item",
                             "try { Add-Type -TypeDefinition '",
                             # E7CTL1: the look for a start link under another name (this desk has none: $g stays empty)
                             "$own=@('", "$e=(New-Object -ComObject Shell.Application).NameSpace($d)", "$x={param($v) ",
                             "$y={param($v) ", "$r=(& $x '", "$a=(& $x '", "Get-ChildItem -LiteralPath $d -Filter *.lnk | ")):
                continue
            if s == ("[void][Reflection.Assembly]::Load('Microsoft.VisualBasic, Version=10.0.0.0, Culture=neutral, "
                     "PublicKeyToken=b03f5f7f11d50a3a')"):
                v["MoveFile"] = True
            elif m := re.fullmatch(r"(\$[dp])=\[Environment\]::GetFolderPath\('(?:Desktop|Programs)'\)", s):
                v[m[1]] = self.env.get(m[1], self.ENV[m[1]])
            elif m := re.fullmatch(r"if\(-not (\$[dp])\)\{throw '[^']+'\}", s):
                if not v[m[1]]:
                    return 1, b""
            elif m := re.fullmatch(r"\$m=Join-Path \$p '([^']+)'", s):
                v["$m"] = v["$p"] + "\\" + m[1]
            elif m := re.fullmatch(r"\$o=Join-Path \$d '([^']+)'; \$n=Join-Path \$m '([^']+)'; \$i=2", s):
                v["$o"], v["$n"] = v["$d"] + "\\" + m[1], v["$m"] + "\\" + m[2]
            elif s.startswith("if(Test-Path -LiteralPath $o){"):
                loop = r"while(Test-Path -LiteralPath $n){$n=Join-Path $m ('%s ('+$i+').lnk'); $i++}; "
                stem = re.search(r"Join-Path \$m \('(.+?) \('", s)
                move = "Move-Item -LiteralPath $o -Destination $n; 'MOVED '+$n}"
                looped = stem is not None and s == "if(Test-Path -LiteralPath $o){" + loop % stem[1] + move
                if not looped and s != "if(Test-Path -LiteralPath $o){" + move:
                    raise AssertionError(s[:80])
                if v["$o"] in self.files:
                    i = 2
                    while looped and v["$n"] in self.files:
                        v["$n"], i = f"{v['$m']}\\{stem[1]} ({i}).lnk", i + 1
                    if v["$n"] in self.files:
                        return 1, b""                                          # Move-Item never overwrites
                    self.files[v["$n"]] = self.files.pop(v["$o"])
                    out.append("MOVED " + v["$n"])
            elif m := re.fullmatch(r"\$f=Join-Path (\$[dm]) '([^']+)'; \$t=Join-Path (\$[dm]) \('j-'\+\[guid\]::NewGuid\(\)"
                                   r"\.ToString\('N'\)\.Substring\(0,8\)\+'\.lnk'\); \$k=\$null", s):
                v["$f"], v["$t"] = v[m[1]] + "\\" + m[2], v[m[3]] + "\\j-0.lnk"
            elif s == ("$c={ if(Test-Path -LiteralPath $f){$q=[IO.File]::OpenRead($f); $z=$q.Length; $q.Close(); "
                       "if($z -gt 1048576){throw 'link size'}; $k=[IO.File]::GetAttributes($f); Copy-Item -LiteralPath $f -Destination $t} }"):
                v["$c"] = True
            elif s in ("if($g -and -not (Test-Path -LiteralPath (Join-Path $d $own[0]))){'KEPT '+$g}else{$g=$null", "}"):
                continue
            elif v.get("$c") and s == "try { . $c":                            # its block is defined before
                if v["$f"] in self.files:
                    self.files[v["$t"]] = self.files[v["$f"]]
            elif s == "$s=$w.CreateShortcut($t)":
                link = [v["$t"]]
            elif s.startswith(("$s.TargetPath=", "$s.Arguments=", "$s.WorkingDirectory=", "$s.IconLocation=")):
                link.append(s)
            elif s == "$s.Save()":
                self.files[link[0]] = tuple(link[1:])
            elif s == "try { [JarvisLinkId]::Set($t, 'Salih.JARVIS') } catch { 'NOID' }":
                self.files[v["$t"]]                                            # only a saved link gets the id
            elif v.get("MoveFile") and s == (                                  # its assembly is loaded before
                    "for($i=1;;$i++){try{[Microsoft.VisualBasic.FileIO.FileSystem]::MoveFile($t,$f,$true); break}"
                    "catch{if($i -ge 10){throw}; Start-Sleep -Milliseconds 100}}; 'SHORTCUT '+$f"):
                self.files[v["$f"]] = self.files.pop(v["$t"])
                out.append("SHORTCUT " + v["$f"])
            elif s == "} finally { if($null -ne $k){[IO.File]::SetAttributes($f,$k)}":
                continue                                                       # this desk has no attributes
            elif s == "if(Test-Path -LiteralPath $t){Remove-Item -LiteralPath $t -Force} }":
                self.files.pop(v["$t"], None)
            else:
                raise AssertionError(s[:80])
        return 0, "".join(x + "\r\n" for x in out).encode("utf-8")


class ShortcutTests(unittest.TestCase):
    MENU = "P:\\JARVIS (acil)\\"

    def install(self, desk):
        w = World()
        root = J.fresh() if not hasattr(self, "root") else self.root
        self.root = root
        return C.run(["install-shortcuts", "--root", str(root)], w.deps(shortcut_runner=desk.put),
                     self_pid=J.SELF, parent_pid=J.PARENT), w.lines

    def test_neg_other_desktop_links_untouched(self):
        other = {"D:\\Kapat.lnk": "a", "D:\\JARVIS Kapat (2).lnk": "b", "D:\\JARVIS Kapat.lnk.bak": "c",
                 "D:\\Eski JARVIS Yeniden Başlat.lnk": "d", "D:\\JARVIS.url": "e"}
        desk = Desk(other)
        self.assertEqual(0, self.install(desk)[0])
        self.assertEqual(other, {k: v for k, v in desk.files.items() if k in other})
        self.assertEqual({"D:\\JARVIS Başlat.lnk"}, {k for k in desk.files if k.startswith("D:")} - set(other))

    def test_neg_no_start_menu_moves_nothing(self):
        old = {"D:\\JARVIS Kapat.lnk": "mine"}
        desk = Desk(old, programs="")
        self.assertEqual(6, self.install(desk)[0])
        self.assertEqual(old, desk.files)

    def test_neg_link_already_in_the_menu_is_kept_beside_the_moved_one(self):
        desk = Desk({"D:\\JARVIS Kapat.lnk": "from the desktop", self.MENU + "JARVIS Kapat (2).lnk": "older"})
        self.assertEqual(0, self.install(desk)[0])
        desk.files["D:\\JARVIS Kapat.lnk"] = "again"
        self.assertEqual(0, self.install(desk)[0])
        self.assertEqual("older", desk.files[self.MENU + "JARVIS Kapat (2).lnk"])
        self.assertEqual("again", desk.files[self.MENU + "JARVIS Kapat (3).lnk"])

    def test_shortcuts_moved_not_deleted(self):
        desk = Desk({"D:\\JARVIS Kapat.lnk": "k", "D:\\JARVIS Yeniden Başlat.lnk": "y", "D:\\JARVIS Başlat.lnk": "b"})
        code, lines = self.install(desk)
        self.assertEqual(0, code)
        self.assertEqual({"D:\\JARVIS Başlat.lnk", self.MENU + "JARVIS Kapat.lnk", self.MENU + "JARVIS Yeniden Başlat.lnk",
                          self.MENU + "JARVIS Önceki Sürüm.lnk"}, set(desk.files))
        self.assertEqual(["taşındı: " + self.MENU + n for n in ("JARVIS Kapat.lnk", "JARVIS Yeniden Başlat.lnk")], lines[:2])
        for name, cmd in (("JARVIS Kapat.lnk", " stop --root "), ("JARVIS Yeniden Başlat.lnk", " restart --root "),
                          ("JARVIS Önceki Sürüm.lnk", " geri --root ")):
            self.assertIn(cmd, desk.files[self.MENU + name][1])

    def test_install_twice_same_result(self):
        desk = Desk({"D:\\JARVIS Kapat.lnk": "k", "D:\\x.lnk": "x"})
        self.assertEqual(0, self.install(desk)[0])
        once = dict(desk.files)
        code, lines = self.install(desk)
        self.assertEqual((0, once), (code, desk.files))
        self.assertFalse([x for x in lines if x.startswith("taşındı")])


class _Window(T._Shell):
    """The real window with a fake process start."""
    __test__ = False

    def setUp(self):
        super().setUp()
        self.win.setProperty("stowable", True)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "scripts").mkdir()
        self.script = self.root / "scripts" / "jarvis_ctl.py"
        self.script.write_bytes(b"")
        there = mock.patch.object(shell, "ROOT", self.root)
        there.start()
        self.addCleanup(there.stop)
        self.proc = SimpleNamespace(poll=lambda: None)
        self.runs = []

    def run_(self, argv):
        self.runs.append(argv)
        if isinstance(self.proc, Exception):
            raise self.proc
        return self.proc

    def wire(self, recorded=True):
        starter = SimpleNamespace(run=self.run_, _start=launch._start, _exited=launch._exited, Refused=launch.Refused)
        shell.wire_ctl(APP, self.win, starter, recorded)
        self.said = QSignalSpy(self.win.ctlConfirmed)

    def ask(self, cmd):
        """The tray's step (shell.stow); the header has no button for it (WINCTL3)."""
        self.win.setProperty("ctlAsk", cmd)
        T.shell2.frame(self, self.win)

    def popup(self):
        return self.item("ctlPopup").property("opened")

    def text(self, name):
        return self.item(name).property("text")

    def stays(self):
        self.assertTrue(self.win.isVisible())
        self.assertFalse(self.win.property("quitting"))
        self.assertEqual((0, 0), (self.quits.count(), self.asked.count()))

    def quit_once(self):
        self.assertTrue(self.win.property("quitting"))
        self.assertEqual((1, 1), (self.quits.count(), self.asked.count()))


class AskTests(_Window):
    __test__ = True

    def setUp(self):
        super().setUp()
        self.wire()
        self.go("reader")

    def test_neg_no_confirm_no_close(self):
        for cmd, question in (("stop", "JARVIS kapansın mı? Servis ve pencere birlikte kapanır."),
                              ("restart", "Yeniden başlatılsın mı?")):
            with self.subTest(cmd=cmd):
                self.ask(cmd)
                self.assertTrue(self.popup())
                self.assertEqual(question, self.text("ctlQuestion"))
                self.assertEqual(("Evet", "Vazgeç"), (self.text("ctlYes"), self.text("ctlNo")))
                self.assertTrue(self.item("ctlNo").property("activeFocus"))    # a stray Enter keeps JARVIS running
                self.click("ctlNo")
                self.assertFalse(self.popup())
        self.assertEqual(([], 0), (self.runs, self.said.count()))
        self.stays()

    def test_neg_esc_and_focus_loss_cancel(self):
        self.ask("stop")
        QTest.keyClick(self.win, Qt.Key.Key_Escape)
        self.assertFalse(self.popup())
        self.ask("restart")
        self.assertTrue(self.popup())
        other = QWindow()
        self.addCleanup(other.destroy)
        other.show()
        other.requestActivate()
        T.wait_until(lambda: not self.win.isActive(), T.CHECK_FLOOR_MS)
        self.assertFalse(self.win.isActive())
        self.assertFalse(self.popup())
        self.assertEqual(([], 0), (self.runs, self.said.count()))
        self.stays()

    def test_neg_click_outside_cancels(self):
        self.ask("stop")
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPointF(6, self.win.height() - 6).toPoint())
        self.assertFalse(self.popup())
        self.assertEqual([], self.runs)
        self.stays()

    def test_neg_ctl_start_failure_keeps_window(self):
        for proc in (OSError("no"), SimpleNamespace(poll=lambda: 2)):          # never started; started and already gone
            with self.subTest(proc=type(proc).__name__):
                self.proc = proc
                self.win.setProperty("notice", "")
                self.ask("stop")
                self.click("ctlYes")
                self.assertEqual(shell.CTL_FAIL, self.win.property("notice"))
                self.stays()
        self.proc = SimpleNamespace(poll=lambda: None)                         # it can be asked again
        self.ask("stop")
        self.click("ctlYes")
        self.quit_once()

    def test_neg_missing_script_keeps_window(self):
        self.script.unlink()
        self.ask("stop")
        self.click("ctlYes")
        self.assertEqual((shell.CTL_FAIL, []), (self.win.property("notice"), self.runs))
        self.stays()

    def test_neg_second_yes_starts_nothing_more(self):
        self.win.ctlConfirmed.emit("restart")
        self.win.ctlConfirmed.emit("restart")
        self.assertEqual(1, len(self.runs))

    def test_yes_starts_ctl_hidden_and_quits(self):
        self.ask("stop")
        self.click("ctlYes")
        self.quit_once()
        [argv] = self.runs
        python = Path(sys.executable).with_name("pythonw.exe")
        self.assertEqual([str(python if python.is_file() else sys.executable), str(self.script), "stop", "--root",
                          str(self.root), "--from-window", str(APP.applicationPid())], argv)
        (self.root / "jarvis" / "face").mkdir(parents=True)
        (self.root / "jarvis" / "face" / "launch.py").write_bytes(b"")
        self.assertEqual(("stop", self.root.resolve(), APP.applicationPid()), C.parse_argv(argv[2:]))   # ctl takes it

    def test_python_without_pythonw_is_used_itself(self):
        with mock.patch.object(shell.sys, "executable", str(self.root / "python.exe")):
            self.win.ctlConfirmed.emit("restart")
        self.assertEqual([str(self.root / "python.exe"), str(self.script), "restart"], self.runs[0][:3])

    def busy(self, ring="idle", speaking=False, jobs=None):
        self.face._ring, self.face._speaking, self.face._jobs = ring, speaking, {} if jobs is None else jobs
        for changed in (self.face.ringChanged, self.face.speakingChanged, self.face.jobsChanged):
            changed.emit()
        return self.win.property("ctlBusy")

    def test_question_names_running_job(self):
        def job(n, title):
            return Job(id=f"j{n}", kind="work", title=title, state="running", stoppable=True, parent=None, started=n, ended=None)
        view = View(running=(job(1, "Rapor yaz"), job(2, "b")), done=(), scheduled=(), scheduled_hidden=False)
        made = jobs_view.build(view)
        self.assertEqual(2, len(made["running"]), made)
        self.ask("stop")
        self.assertEqual("Süren: yanıt · Rapor yaz · 1 iş daha", self.busy("thinking", jobs=made))
        self.assertTrue(self.item("ctlBusy").isVisible())
        self.assertEqual("Süren: yanıt · Rapor yaz · 1 iş daha", self.text("ctlBusy"))
        self.assertEqual("Süren: yanıt", self.busy("understanding"))
        self.assertEqual("Süren: yanıt", self.busy(speaking=True))
        self.assertEqual("", self.busy())
        self.assertFalse(self.item("ctlBusy").isVisible())

    def test_neg_odd_job_data_is_still_named_plainly(self):
        self.assertEqual("Süren: bir iş", self.busy(jobs={"running": [{"title": "  "}]}))
        self.assertEqual("Süren: bir iş", self.busy(jobs={"running": [{"title": 7}]}))
        self.assertEqual("Süren: bir iş", self.busy(jobs={"running": [None]}))
        self.assertEqual("Süren: " + "x" * 60, self.busy(jobs={"running": [{"title": "x" * 61}]}))
        for running in (None, 5, []):
            self.assertEqual("", self.busy(jobs={"running": running}))
        self.assertEqual("Süren: yanıt", self.busy(ring="thinking"))           # no job data still names the answer

    def test_header_keeps_ring_full_and_close(self):
        for state in ("reader", "full"):
            with self.subTest(state=state):
                self.go(state)
                items = [self.item(n) for n in ("fullButton", "shrinkButton", "closeButton")]
                left = [i.mapToScene(QPointF(0, 0)).x() for i in items]
                right = [x + i.width() for x, i in zip(left, items, strict=True)]
                self.assertTrue(all(i.isVisible() for i in items))
                self.assertTrue(all(a <= b for a, b in zip(right, left[1:], strict=False)), (left, right))
                self.assertGreaterEqual(left[0], 0)
                self.assertLessEqual(right[-1], self.win.width())
                self.assertEqual([("restore" if state == "full" else "full", "Pencereye dön" if state == "full" else "Tam ekran"),
                                  ("ring", "Halkaya küçült"), ("close", "Pencereyi gizle")],
                                 [(i.property("icon"), i.property("label")) for i in items])
        self.click("fullButton")
        self.assertEqual("reader", self.win.property("shellState"))
        self.click("shrinkButton")
        self.assertEqual("ring", self.win.property("shellState"))
        self.go("reader")
        self.press("closeButton")
        self.hidden_without_quit()

    def test_neg_header_has_no_restart_or_quit_button(self):
        self.assertTrue(self.win.property("ctlReady"))                         # wired: WINCTL1 showed them here
        for state in ("reader", "full"):
            with self.subTest(state=state):
                self.go(state)
                items = list(walk(self.item("header")))
                self.assertEqual(["fullButton", "shrinkButton", "closeButton"],
                                 [i.objectName() for i in items if class_name(i).startswith("IconButton")])
                self.assertFalse({i.property("label") for i in items} & {"Yeniden Başlat", "JARVIS'i Kapat"})
        source = (T.shell2.QML / "Header.qml").read_text(encoding="utf-8")
        for gone in ("restartButton", "quitButton", "ctlReady", "ctlAsked", '"restart"', '"power"'):
            self.assertNotIn(gone, source)


class UnrecordedTests(_Window):
    __test__ = True

    def test_neg_no_buttons_before_the_window_can_close_the_service(self):
        self.go("reader")
        self.assertFalse(self.win.property("ctlReady"))
        names = {i.objectName() for i in walk(self.item("header"))}
        self.assertIn("closeButton", names)
        self.assertFalse(names & {"restartButton", "quitButton"})

    def test_neg_window_without_a_record_of_its_own_stays(self):
        self.wire(recorded=False)
        self.win.ctlConfirmed.emit("stop")
        self.assertEqual((shell.CTL_FAIL, []), (self.win.property("notice"), self.runs))
        self.stays()


@T.needs_widgets
class TrayTests(_Window):
    __test__ = True

    def setUp(self):
        super().setUp()
        there = mock.patch.object(T.QSystemTrayIcon, "isSystemTrayAvailable", return_value=True)
        there.start()
        self.addCleanup(there.stop)
        self.addCleanup(APP.setWindowIcon, APP.windowIcon())
        icon = shell.stow(APP, self.win, T.tray)[1]
        self.addCleanup(icon.deleteLater)
        self.menu = [a for a in icon.contextMenu().actions() if not a.isSeparator()]

    def test_tray_menu_order(self):
        self.assertEqual(["Aç", "Ayarlar", "Yeniden Başlat", "JARVIS'i Kapat"], [a.text() for a in self.menu])

    def test_tray_restart_and_quit_still_ask_first(self):
        self.wire()
        asked, popup = [], self.item("ctlPopup")
        popup.cmdChanged.connect(lambda: asked.append(popup.property("cmd")))
        for state in ("ring", "reader"):
            for action, question in ((self.menu[2], "Yeniden"), (self.menu[3], "JARVIS kapansın")):
                with self.subTest(state=state, question=question):
                    self.go(state)
                    self.win.hide()
                    action.trigger()
                    self.assertTrue(self.win.isVisible())
                    self.assertNotEqual("ring", self.win.property("shellState"))
                    self.assertTrue(self.popup())
                    self.assertTrue(self.text("ctlQuestion").startswith(question))
                    popup.close()
                    self.hidden_without_quit()                                 # WINCTL3: as it was before the question
                    self.win.show()
        self.assertEqual(["restart", "stop"] * 2, asked)                       # one question per click, never an empty one
        self.assertEqual([], self.runs)
        self.stays()

    def seen(self):
        for _again in range(5):
            APP.processEvents()
        return self.win.visibility()

    def test_cancel_restores_the_hidden_window(self):
        self.wire()
        for state in ("reader", "full", "ring"):
            for way in ("ctlNo", "esc"):
                for action in self.menu[2:]:
                    with self.subTest(state=state, way=way, action=action.text()):
                        self.win.show()
                        self.go(state)
                        self.win.hide()
                        action.trigger()
                        T.shell2.frame(self, self.win)
                        self.assertTrue(self.popup())
                        if way == "esc":
                            QTest.keyClick(self.win, Qt.Key.Key_Escape)
                        else:
                            self.press("ctlNo")
                        self.assertEqual(SEEN.Hidden, self.seen())
                        self.hidden_without_quit()
                        self.assertEqual((False, state), (self.popup(), self.win.property("shellState")))
        self.assertEqual(([], 0), (self.runs, self.said.count()))

    def test_cancel_restores_the_minimized_window(self):
        self.wire()
        self.go("reader")
        self.win.showMinimized()
        self.assertEqual(SEEN.Minimized, self.seen())
        self.menu[3].trigger()
        self.assertEqual((SEEN.Windowed, True), (self.seen(), self.popup()))
        self.press("ctlNo")
        self.assertEqual(SEEN.Minimized, self.seen())
        self.assertEqual([], self.runs)

    def test_neg_cancel_keeps_a_window_that_was_on_screen(self):
        self.wire()
        for state in ("reader", "full", "ring"):
            with self.subTest(state=state):
                self.go(state)
                self.win.hide()
                self.menu[0].trigger()                                         # "Aç" first, the question later
                self.assertEqual(SEEN.Windowed, self.seen())
                self.menu[2].trigger()
                self.assertTrue(self.popup())
                self.press("ctlNo")
                self.assertEqual((SEEN.Windowed, state), (self.seen(), self.win.property("shellState")))
                self.stays()

    def test_neg_window_put_away_during_the_question_does_not_come_back(self):
        self.wire()
        for away, seen in ((self.win.showMinimized, SEEN.Minimized), (self.win.hide, SEEN.Hidden)):
            with self.subTest(seen=seen):
                self.win.showNormal()
                self.go("reader")
                self.menu[3].trigger()
                self.assertTrue(self.popup())
                away()
                self.item("ctlPopup").close()
                self.assertEqual((seen, False), (self.seen(), self.popup()))

    def test_second_question_keeps_what_the_first_one_found(self):
        self.wire()
        self.go("ring")
        self.win.hide()
        self.menu[2].trigger()
        self.seen()
        self.win.setProperty("ctlAsk", "stop")                                 # still open: no focus loss came between
        self.assertTrue(self.text("ctlQuestion").startswith("JARVIS kapansın"))
        self.press("ctlNo")
        self.assertEqual((SEEN.Hidden, "ring"), (self.seen(), self.win.property("shellState")))

    def test_second_question_during_the_animation_stays_visible(self):
        self.wire()
        self.go("ring")
        self.win.hide()
        self.win.setProperty("reducedMotion", False)
        self.menu[2].trigger()                                                 # the ring opens, animated
        self.item("ctlPopup").close()                                          # Vazgeç at once: the ring, hidden again
        self.assertEqual((False, "ring", SEEN.Hidden), (self.win.property("animating"),
                                                        self.win.property("shellState"), self.win.visibility()))
        self.menu[3].trigger()                                                 # no event ran; the panel is at rest for it
        self.assertEqual((False, "reader", SEEN.Windowed), (self.win.property("animating"),
                                                            self.win.property("shellState"), self.win.visibility()))
        still = lambda: not self.win.property("animating")  # noqa: E731
        self.assertTrue(T.wait_until(still, T.CHECK_FLOOR_MS))
        self.assertTrue(T.wait_until(self.popup, T.CHECK_FLOOR_MS))            # MOTIONFW2: opened is said after the enter
        self.assertEqual((SEEN.Windowed, "reader", True), (self.seen(), self.win.property("shellState"), self.popup()))
        self.assertGreater(self.win.width(), self.item("ctlPopup").property("width"))
        self.press("ctlNo")
        self.assertTrue(T.wait_until(still, T.CHECK_FLOOR_MS))
        self.assertEqual((SEEN.Hidden, "ring"), (self.seen(), self.win.property("shellState")))   # as the first one found it
        self.assertEqual([], self.runs)

    def test_cancel_hides_again_after_two_changes_in_the_turn_of_the_show(self):
        self.wire()
        self.go("reader")
        self.win.hide()
        self.seen()
        self.win.show()
        self.win.showMaximized()                                               # a second change, before any event
        self.win.setProperty("ctlAsk", "stop")
        self.assertEqual((SEEN.Windowed, True), (self.seen(), self.popup()))   # the maximise is undone, the question stays
        self.item("ctlPopup").close()
        self.assertEqual(SEEN.Hidden, self.seen())

    def test_neg_yes_that_fails_leaves_the_window_for_its_notice(self):
        self.wire()
        self.proc = OSError("no")
        self.go("ring")
        self.win.hide()
        self.menu[3].trigger()
        T.shell2.frame(self, self.win)
        self.click("ctlYes")
        self.assertEqual((SEEN.Windowed, "reader"), (self.seen(), self.win.property("shellState")))
        self.assertEqual(shell.CTL_FAIL, self.win.property("notice"))
        self.stays()

    def test_neg_tray_where_the_service_is_elsewhere(self):
        self.menu[2].trigger()
        self.assertEqual((shell.CTL_ELSEWHERE, False), (self.win.property("notice"), self.popup()))
        self.stays()
        self.menu[3].trigger()                                                 # as before WINCTL1: this window only
        self.quit_once()
        self.assertEqual([], self.runs)


class AskRecordingTests(T._Recording):
    __test__ = True

    def test_neg_cancel_never_hides_a_recording(self):
        self.win.setProperty("stowable", True)
        for state in ("reader", "ring"):
            with self.subTest(state=state):
                self.win.show()
                self.go(state)
                self.win.hide()
                self.win.show()                                                # the tray's step, in one go
                self.win.setProperty("ctlAsk", "stop")
                self.settle()
                self.assertTrue(self.item("ctlPopup").property("opened"))
                self.record()                                                  # the dictation key, while the question is open
                seen = self.shown_as()
                self.item("ctlPopup").close()
                self.stays()
                self.assertEqual(("listening", state, []), (self.state(), self.win.property("shellState"), seen))
                self.face.talkCancel()
                self.settle()


class WiredTests(unittest.TestCase):
    """shell.main: which window can restart and close the service."""
    setUp, main, running = T.W.ShellTests.setUp, T.W.ShellTests.main, T.InstanceTests.running

    def wired(self, mode, address=""):
        choice = SimpleNamespace(mode=mode, address=address, service=SimpleNamespace(reason="unpaired"))
        with mock.patch.object(shell, "wire_ctl") as wire, mock.patch.object(shell.connect, "choose", return_value=choice):
            code, win, _icon, _err = self.running(lambda _w, _i: 0)
        self.assertEqual(0, code)
        self.assertTrue(all(c.args[1] is win for c in wire.call_args_list))
        return [c.args[3] for c in wire.call_args_list]

    def test_predator_window_gets_them(self):
        for mode, address in (("local", ""), ("service_off", ""), ("remote", "127.0.0.1")):
            with self.subTest(mode=mode):
                self.assertEqual([True], self.wired(mode, address))

    def test_neg_nitro_window_gets_none(self):
        for mode, address in (("remote", "192.168.1.5"), ("remote", "127.0.0.2"), ("remote", ""), ("unpaired", "")):
            with self.subTest(mode=mode, address=address):
                self.assertEqual([], self.wired(mode, address))

    def test_neg_refused_record_is_passed_on(self):
        self.register.return_value = R.Refused("io", "shell.json")
        self.assertEqual([False], self.wired("local"))


if __name__ == "__main__":
    unittest.main()
