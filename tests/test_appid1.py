"""APPID1: JARVIS has its own taskbar identity - the window process and every shortcut carry one id."""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import jarvis_ctl  # noqa: E402
from jarvis.face import appid  # noqa: E402

ICON = ROOT / "jarvis" / "ui" / "qml" / "assets" / "app.ico"


class ProcessIdTests(unittest.TestCase):
    def test_neg_off_windows_no_call(self):
        for platform in ("linux", "darwin", "cygwin", "", "Win32"):
            with self.subTest(platform=platform):
                call = mock.Mock(return_value=0)
                self.assertEqual(appid.set_process_id(call, platform), appid.Refused("not windows"))
                call.assert_not_called()

    def test_neg_call_that_raises_is_refused(self):
        for exc in (OSError("x"), AttributeError("no such export"), ValueError("x")):
            with self.subTest(exc=exc):
                got = appid.set_process_id(mock.Mock(side_effect=exc), "win32")
                self.assertEqual(got, appid.Refused(type(exc).__name__))

    def test_neg_result_other_than_ok_is_refused(self):
        for result in (-2147024809, 1, None):
            with self.subTest(result=result):
                got = appid.set_process_id(mock.Mock(return_value=result), "win32")
                self.assertEqual(got, appid.Refused(f"result {result}"))

    def test_the_call_gets_the_fixed_id_once(self):
        call = mock.Mock(return_value=0)
        self.assertIsNone(appid.set_process_id(call, "win32"))
        call.assert_called_once_with("Salih.JARVIS")

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_windows_reports_the_id_back(self):
        code = ("import ctypes; from jarvis.face import appid; print(appid.set_process_id()); "
                "p = ctypes.c_wchar_p(); "
                "ctypes.WinDLL('shell32').GetCurrentProcessExplicitAppUserModelID(ctypes.byref(p)); print(p.value)")
        for flags in ([], ["-O"]):   # optimized Python drops asserts: the call must not live in one
            with self.subTest(flags=flags):
                r = subprocess.run([sys.executable, *flags, "-c", code], cwd=ROOT, capture_output=True, text=True,
                                   timeout=120)
                self.assertEqual((r.returncode, r.stdout.split()), (0, ["None", "Salih.JARVIS"]), r.stderr)


class ShellStartTests(unittest.TestCase):
    def start(self, set_id, modules=None):
        """shell.main([]) with a fake Qt app and window; the order of the id call, the app and the show."""
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import jarvis.face.hotkey_bind as hotkey_bind
        from jarvis.face import shell, view
        import jarvis.run_registry as run_registry
        order = []
        service = view.port.FakeService([])
        face = view.FaceView(service, lambda: 0.0)
        win, app, err = mock.MagicMock(), mock.Mock(), io.StringIO()
        win.show.side_effect = lambda: order.append("show")
        app.exec.return_value = 0
        choice = mock.Mock(mode="local", address="", service=service)

        def named():
            order.append("id")
            return set_id

        def instance():
            order.append("app")
            return app
        with mock.patch.dict(sys.modules, {"PySide6.QtMultimedia": None, **(modules or {})}), \
                mock.patch.object(appid, "set_process_id", side_effect=named), \
                mock.patch.object(shell, "QApplication") as qt_app, \
                mock.patch.object(shell, "QQmlApplicationEngine"), \
                mock.patch.object(shell.connect, "choose", return_value=choice), \
                mock.patch.object(shell.connect.keystore, "default", return_value=None), \
                mock.patch.object(shell, "build", return_value=(win, face)), \
                mock.patch.object(hotkey_bind, "attach", return_value=None), \
                mock.patch.object(run_registry, "register", return_value=run_registry.Ok("")), \
                contextlib.redirect_stderr(err):   # never the real build/run/shell.json
            qt_app.instance.side_effect = instance
            code = shell.main([])
        return code, order, [ln for ln in err.getvalue().splitlines() if "appid" in ln]

    def test_neg_failure_starts_as_today(self):
        for reason in ("not windows", "OSError", "result -2147024809"):
            with self.subTest(reason=reason):
                code, order, said = self.start(appid.Refused(reason))
                self.assertEqual((code, order.count("show")), (0, 1))
                self.assertEqual(said, [f"appid: {reason}"])

    def test_neg_without_the_module_starts_as_today(self):
        code, order, said = self.start(None, {"jarvis.face.appid": None})   # the client-only face pack
        self.assertEqual((code, order.count("show"), order.count("id"), said), (0, 1, 0, []))

    def test_id_set_before_first_window(self):
        code, order, said = self.start(None)
        self.assertEqual((code, said), (0, []))
        self.assertEqual(order[:2], ["id", "app"])
        self.assertEqual((order.count("id"), order.count("show")), (1, 1))


class ShortcutTests(unittest.TestCase):
    def test_icon_file_exists_in_repo(self):
        from jarvis.face import shell
        self.assertEqual(Path(shell.ICON).resolve(), ICON.resolve())
        self.assertEqual(ICON.read_bytes()[:4], b"\x00\x00\x01\x00")
        with tempfile.TemporaryDirectory() as base:
            quoted = Path(base) / "it's here" / "jarvis" / "ui" / "qml" / "assets" / "app.ico"
            quoted.parent.mkdir(parents=True)
            quoted.write_bytes(b"")
            for root, icon in ((ROOT, ICON), (Path(base) / "it's here", quoted)):
                with self.subTest(root=root):
                    seen = []
                    jarvis_ctl.install(root, mock.Mock(shortcut_runner=lambda s: seen.append(s) or (1, b"")))
                    want = "$s.IconLocation=" + jarvis_ctl._psq(f"{icon},0")
                    self.assertEqual(seen[0].count(want), len(jarvis_ctl.LINKS))

    MOVE = "[Microsoft.VisualBasic.FileIO.FileSystem]::MoveFile($t,$f,$true)"

    def script(self, base, edit=lambda s: s):
        """The real script on two temp folders in place of the Desktop and the Start menu."""
        script = jarvis_ctl.shortcut_script(str(ROOT), sys.executable, str(ICON))
        for real in ("Desktop", "Programs"):
            (Path(base) / real).mkdir(exist_ok=True)
            call = f"[Environment]::GetFolderPath('{real}')"
            self.assertEqual(script.count(call), 1)
            script = script.replace(call, "'" + str(Path(base) / real).replace("'", "''") + "'")
        self.assertNotIn("GetFolderPath", script)
        edited = edit(script)
        self.assertNotIn("GetFolderPath", edited)
        return edited

    def links_run(self, base, edit=lambda s: s):
        """The script's lines, then each link's place, id and icon read back by Windows. Only Shell.Application reads
        them: it takes any name, WScript.Shell only one the ANSI code page has."""
        script = self.script(base, edit)
        script += ("$a=New-Object -ComObject Shell.Application\n"
                   "foreach($q in $d,$m){ $f=$a.NameSpace($q); Get-ChildItem -LiteralPath $q -Filter *.lnk | "
                   "ForEach-Object { $e=$f.ParseName($_.Name); $x=''; $k=$e.GetLink.GetIconLocation([ref]$x); "
                   "'ID '+(Split-Path $q -Leaf)+'/'+$_.Name+'='+"
                   "$e.ExtendedProperty('System.AppUserModel.ID')+'|'+$x+','+$k } }\n")
        lines = jarvis_ctl._ps_lines(jarvis_ctl.run_ps(script))
        self.assertIsNotNone(lines)
        return lines, dict(ln[3:].split("=", 1) for ln in lines if ln.startswith("ID "))

    @staticmethod
    def no_id(script):
        return script.replace("shell32.dll", "no-such-appid1.dll")

    @staticmethod
    def links(app_id):
        return {("Desktop/" if cmd == "start" else jarvis_ctl.MENU + "/") + name: f"{app_id}|{ICON},0"
                for name, cmd in jarvis_ctl.LINKS}

    @staticmethod
    def files(base):
        return {p.relative_to(base).as_posix(): p.read_bytes() for p in Path(base).rglob("*") if p.is_file()}

    def assert_moved_link_gains_the_id(self, base):
        """An older install left its link on the Desktop, without an id: the next one moves it and gives it the id."""
        _, ids = self.links_run(base, self.no_id)
        self.assertEqual(ids, self.links(""))
        old = Path(base) / "Desktop" / jarvis_ctl.LINKS[1][0]
        (Path(base) / "Programs" / jarvis_ctl.MENU / old.name).replace(old)
        lines, ids = self.links_run(base)
        self.assertEqual(sum(ln.startswith("MOVED ") for ln in lines), 1)
        self.assertNotIn("NOID", lines)
        self.assertEqual(ids, self.links(appid.APP_ID))

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_shortcut_carries_same_id(self):
        with tempfile.TemporaryDirectory() as base:
            for _ in range(2):   # a second install over the same links
                lines, ids = self.links_run(base)
                self.assertNotIn("NOID", lines)
                self.assertEqual(ids, self.links(appid.APP_ID))

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_a_moved_desktop_link_carries_the_id_in_the_start_menu(self):
        with tempfile.TemporaryDirectory() as base:
            self.assert_moved_link_gains_the_id(base)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_neg_failed_id_keeps_the_links(self):
        with tempfile.TemporaryDirectory() as base:
            lines, ids = self.links_run(base, self.no_id)
        self.assertEqual(lines.count("NOID"), len(jarvis_ctl.LINKS))
        self.assertEqual(sum(ln.startswith("SHORTCUT ") for ln in lines), len(jarvis_ctl.LINKS))
        self.assertEqual(ids, self.links(""))

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_a_name_outside_the_ansi_code_page_is_written_moved_and_listed(self):
        # no Turkish or Western code page has U+0416, as GitHub's 1252 has no s with a cedilla
        names = tuple((name.replace("JARVIS", "JARVIS \u0416"), cmd) for name, cmd in jarvis_ctl.LINKS)
        with mock.patch.object(jarvis_ctl, "LINKS", names), tempfile.TemporaryDirectory() as base:
            self.assert_moved_link_gains_the_id(base)
            lines, ids = self.links_run(base)
            self.assertEqual(ids, self.links(appid.APP_ID))
            desk, menu = Path(base) / "Desktop", Path(base) / "Programs" / jarvis_ctl.MENU
            self.assertEqual([ln[9:] for ln in lines if ln.startswith("SHORTCUT ")],
                             [str((desk if cmd == "start" else menu) / name) for name, cmd in names])
            other = desk / "eski \u0416.lnk"
            other.write_bytes((desk / names[0][0]).read_bytes())
            lines, _ = self.links_run(base)
            self.assertEqual([ln for ln in lines if ln.startswith("OTHER ")], [f"OTHER {other}"])

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_neg_a_failure_on_the_way_keeps_the_old_links_and_no_temporary_file(self):
        with tempfile.TemporaryDirectory() as base:
            self.links_run(base, self.no_id)
            before = self.files(base)
            self.assertEqual(len(before), len(jarvis_ctl.LINKS))
            for step in ("$s.TargetPath=", "$s.Save()", self.MOVE):
                with self.subTest(step=step):
                    self.assertIn(step, self.script(base))
                    failing = self.script(base, lambda s, at=step: s.replace(at, "throw 'x'; " + at))
                    self.assertNotEqual(jarvis_ctl.run_ps(failing)[0], 0)
                    self.assertEqual(self.files(base), before)
            with self.subTest(step="another program holds the old link"), \
                    open(Path(base) / "Desktop" / jarvis_ctl.LINKS[0][0], "rb"):
                self.assertNotEqual(jarvis_ctl.run_ps(self.script(base))[0], 0)
                self.assertEqual(self.files(base), before)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_link_replaced_in_one_step(self):
        """The new file is held, so the first try to replace the link fails, and there the install is stopped for good:
        no finally, no second try. A replacement that first deletes the old link has lost it by then."""
        with tempfile.TemporaryDirectory() as base:
            self.links_run(base, self.no_id)
            before = self.files(base)
            wait = "Start-Sleep -Milliseconds 100"
            kill = "[Console]::Out.Flush(); (Get-Process -Id $PID).Kill(); " + wait
            rc, out = jarvis_ctl.run_ps(self.script(base, lambda s: self.held(s).replace(wait, "'TRY'; " + kill)))
            self.assertNotEqual(rc, 0)
            self.assertNotIn(b"SHORTCUT ", out)
            after = self.files(base)
            self.assertEqual({k: v for k, v in after.items() if k in before}, before)
            self.assertEqual(len(after), len(before) + 1, "stopped with the new file still there")

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_a_replaced_link_stays_hidden(self):
        with tempfile.TemporaryDirectory() as base:
            self.links_run(base, self.no_id)
            first = Path(base) / "Desktop" / jarvis_ctl.LINKS[0][0]
            old = first.read_bytes()
            subprocess.run(["attrib", "+h", "-a", str(first)], check=True, timeout=60)   # saving sets "a" again
            kept = first.stat().st_file_attributes
            self.assertEqual(jarvis_ctl.run_ps(self.script(base))[0], 0)
            self.assertNotEqual(first.read_bytes(), old)
            self.assertTrue(first.stat().st_file_attributes & 2, "still hidden")
            self.assertEqual(first.stat().st_file_attributes, kept, "every attribute is put back")

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_oversized_old_link_refused(self):
        with tempfile.TemporaryDirectory() as base:
            self.links_run(base, self.no_id)
            first = Path(base) / "Desktop" / jarvis_ctl.LINKS[0][0]
            small, names = first.read_bytes(), set(self.files(base))
            os.truncate(first, jarvis_ctl.LINK_CAP + 1)
            self.assertNotEqual(jarvis_ctl.run_ps(self.script(base))[0], 0)
            self.assertEqual(first.stat().st_size, jarvis_ctl.LINK_CAP + 1)
            self.assertTrue(first.read_bytes().startswith(small))
            self.assertEqual(set(self.files(base)), names, "no copy is left")
            os.truncate(first, jarvis_ctl.LINK_CAP)   # at the cap it is still read and replaced
            lines, ids = self.links_run(base)
            self.assertEqual(ids, self.links(appid.APP_ID))

    HOLD = "$h=[IO.File]::Open($t,'Open','Read','ReadWrite'); "   # as a scanner does: no delete, no rename

    def held(self, script):
        self.assertEqual(script.count("for($i=1;;"), len(jarvis_ctl.LINKS))
        return script.replace("for($i=1;;", self.HOLD + "for($i=1;;")

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_neg_a_new_file_held_by_another_program_never_costs_the_old_link(self):
        with tempfile.TemporaryDirectory() as base:
            self.links_run(base, self.no_id)
            before = self.files(base)
            first = Path(base) / "Desktop" / jarvis_ctl.LINKS[0][0]
            subprocess.run(["attrib", "+h", str(first)], check=True, timeout=60)
            self.assertNotEqual(jarvis_ctl.run_ps(self.script(base, self.held))[0], 0)
            after = self.files(base)
            self.assertEqual({k: v for k, v in after.items() if k in before}, before)
            self.assertLessEqual(len(after), len(before) + 1)   # a held file cannot be removed
            self.assertTrue(first.stat().st_file_attributes & 2, "still hidden")

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_a_new_file_held_for_a_moment_is_moved_at_the_next_try(self):
        with tempfile.TemporaryDirectory() as base:
            self.links_run(base, self.no_id)
            # the holder lets go in place of the first wait: no clock in this test
            wait = "Start-Sleep -Milliseconds 100"
            lines, ids = self.links_run(base, lambda s: self.held(s).replace(wait, "$h.Close()"))
            self.assertEqual(sum(ln.startswith("SHORTCUT ") for ln in lines), len(jarvis_ctl.LINKS))
            self.assertEqual(ids, self.links(appid.APP_ID))

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_a_second_install_keeps_what_the_user_set_on_a_link(self):
        name = jarvis_ctl._psq(jarvis_ctl.LINKS[0][0])
        link = f"$l=(New-Object -ComObject Shell.Application).NameSpace($d).ParseName({name}).GetLink; "
        with tempfile.TemporaryDirectory() as base:
            self.links_run(base, lambda s: s + link + "$l.Description='my note'; $l.Save()\n")
            lines, ids = self.links_run(base, lambda s: s + link + "'NOTE '+$l.Description\n")
            self.assertIn("NOTE my note", lines)
            self.assertEqual(ids, self.links(appid.APP_ID))

    def test_a_name_with_a_unicode_line_break_stays_one_line(self):
        text = "SHORTCUT a\r\nOTHER b\u2028NOID\u2028c\x85SHORTCUT d.lnk\r\n"
        self.assertEqual(jarvis_ctl._ps_lines((0, text.encode("utf-8"))),
                         ["SHORTCUT a", "OTHER b\u2028NOID\u2028c\x85SHORTCUT d.lnk"])
        self.assertEqual(jarvis_ctl._ps_lines((0, b"")), [""])


if __name__ == "__main__":
    unittest.main()
