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
        code = ("import ctypes; from jarvis.face import appid; assert appid.set_process_id() is None; "
                "p = ctypes.c_wchar_p(); "
                "ctypes.WinDLL('shell32').GetCurrentProcessExplicitAppUserModelID(ctypes.byref(p)); print(p.value)")
        r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "Salih.JARVIS"), r.stderr)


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
        seen = []
        jarvis_ctl.install(ROOT, mock.Mock(shortcut_runner=lambda s: seen.append(s) or (1, b"")))
        self.assertEqual(seen[0].count(f"$s.IconLocation='{ICON},0'"), len(jarvis_ctl.LINKS))

    def links_run(self, base, edit=lambda s: s):
        """The real script on two temp folders in place of the Desktop and the Start menu, then each link's place,
        id and icon read back by Windows."""
        script = jarvis_ctl.shortcut_script(str(ROOT), sys.executable, str(ICON))
        for real in ("Desktop", "Programs"):
            (Path(base) / real).mkdir(exist_ok=True)
            call = f"[Environment]::GetFolderPath('{real}')"
            self.assertEqual(script.count(call), 1)
            script = script.replace(call, "'" + str(Path(base) / real).replace("'", "''") + "'")
        script = edit(script)
        self.assertNotIn("GetFolderPath", script)
        script += ("$a=New-Object -ComObject Shell.Application\n"
                   "foreach($q in $d,$m){ $f=$a.NameSpace($q); Get-ChildItem -LiteralPath $q -Filter *.lnk | "
                   "ForEach-Object { 'ID '+(Split-Path $q -Leaf)+'/'+$_.Name+'='+"
                   "$f.ParseName($_.Name).ExtendedProperty('System.AppUserModel.ID')+'|'+"
                   "$w.CreateShortcut($_.FullName).IconLocation } }\n")
        lines = jarvis_ctl._ps_lines(jarvis_ctl.run_ps(script))
        self.assertIsNotNone(lines)
        return lines, dict(ln[3:].split("=", 1) for ln in lines if ln.startswith("ID "))

    @staticmethod
    def links(app_id):
        return {("Desktop/" if cmd == "start" else jarvis_ctl.MENU + "/") + name: f"{app_id}|{ICON},0"
                for name, cmd in jarvis_ctl.LINKS}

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
            self.links_run(base)
            old = Path(base) / "Desktop" / jarvis_ctl.LINKS[1][0]
            (Path(base) / "Programs" / jarvis_ctl.MENU / old.name).replace(old)   # as an older install left it
            lines, ids = self.links_run(base)
            self.assertEqual(sum(ln.startswith("MOVED ") for ln in lines), 1)
            self.assertNotIn("NOID", lines)
            self.assertEqual(ids, self.links(appid.APP_ID))

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_neg_failed_id_keeps_the_links(self):
        with tempfile.TemporaryDirectory() as base:
            lines, ids = self.links_run(base, lambda s: s.replace("shell32.dll", "no-such-appid1.dll"))
        self.assertEqual(lines.count("NOID"), len(jarvis_ctl.LINKS))
        self.assertEqual(sum(ln.startswith("SHORTCUT ") for ln in lines), len(jarvis_ctl.LINKS))
        self.assertEqual(ids, self.links(""))


if __name__ == "__main__":
    unittest.main()
