"""E7HOME2: security and data paths of a marked copy point at the main checkout, and both stay protected.

Each module is loaded from a temp copy (``<copy>/jarvis/<name>.py``), so its code folder is that copy; the
other jarvis modules it imports are the real ones. No live data, no process, no network."""

import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import _winapi
from pathlib import Path
from unittest import mock

from jarvis import app_home, brain_out
from jarvis.memory import SQLiteMemoryStore

SOURCES = Path(app_home.__file__).parent
WD = r"C:\Users\op\trial"
#: Marker texts that must all refuse; None stands for a folder in the marker's place.
BROKEN = ("", "{", "[]", '{"schema": 1}', '{"schema": 1, "home": "main"}', '{"schema": 1, "home": 7}', None)


def ascii_upper(path):
    """path in upper case; the Turkish letters stay (Windows does not fold them, they would name another folder)."""
    return "".join(c.upper() if c.isascii() else c for c in str(path))


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="e7home2 ")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.base = Path(os.path.realpath(tmp))  # %TEMP% may be an 8.3 name; ASCII, as the service home must be
        self.main = self.folder("depot", "Main Çıkış")
        self.copy = self.folder("copies", "c1")
        self.marker = self.copy / app_home.MARKER
        self.loaded = 0

    def folder(self, *parts):
        path = self.base.joinpath(*parts)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def mark(self, home=None):
        self.write_marker(json.dumps({"schema": 1, "home": str(home or self.main)}))

    def write_marker(self, text):
        if self.marker.is_dir():
            self.marker.rmdir()
        if text is None:
            self.marker.unlink(missing_ok=True)
            self.marker.mkdir()
        else:
            self.marker.write_text(text, encoding="utf-8")

    def broken(self):
        """Every broken marker in turn, a missing home folder too."""
        gone = json.dumps({"schema": 1, "home": str(self.base / "gone")})
        for text in (*BROKEN, gone):
            with self.subTest(marker=(text or repr(text))[:80]):
                self.write_marker(text)
                yield

    def load(self, name):
        """jarvis/<name>.py as it runs from the copy."""
        (self.copy / "jarvis").mkdir(exist_ok=True)
        path = self.copy / "jarvis" / f"{name}.py"
        shutil.copyfile(SOURCES / f"{name}.py", path)
        self.loaded += 1
        alias = f"_e7home2_{name}_{self.loaded}"
        spec = importlib.util.spec_from_file_location(alias, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[alias] = module  # dataclasses look their module up
        self.addCleanup(sys.modules.pop, alias, None)
        spec.loader.exec_module(module)
        return module


class GuardTests(Case):
    """cmd_guard: the copy and the main checkout are both the JARVIS area. The tests look for the reason
    ":path", because the runner's temp folder has jarvis in its name and that word alone is an area hit."""

    def reasons(self, guard, text):
        return guard.classify(text, "powershell", WD).reasons

    def spellings(self, folder):
        path = str(folder)
        return (path, ascii_upper(path), path.replace("\\", "/"), path + "\\x\\..", str(folder.parent) + "\\.\\" + folder.name)

    def assertArea(self, guard, folder):
        for path in self.spellings(folder):
            for verb in ("Get-Content", "Set-Content", "Remove-Item"):
                with self.subTest(path=path[-40:], verb=verb):
                    verdict = guard.classify(f'{verb} "{path}\\notes.txt"', "powershell", WD)
                    self.assertIn("cmd_jarvis_area:path", verdict.reasons)
                    self.assertEqual(verdict.lane.value, "forbidden")

    def test_neg_main_checkout_stays_protected_when_running_from_a_copy(self):
        self.mark()
        self.assertArea(self.load("cmd_guard"), self.main)

    def test_neg_copy_itself_is_protected(self):
        self.mark()
        self.assertArea(self.load("cmd_guard"), self.copy)

    def test_neg_folder_above_either_checkout_is_an_area_parent(self):
        self.mark()
        guard = self.load("cmd_guard")
        for folder in (self.main.parent, self.copy.parent):
            with self.subTest(folder=folder.name):
                self.assertIn("cmd_jarvis_area:parent", self.reasons(guard, f'Remove-Item "{folder}\\*"'))
        self.assertNotIn("cmd_jarvis_area:parent",
                         self.reasons(guard, f'Remove-Item "{self.folder("other")}\\*"'))

    def test_neg_broken_marker_blocks_not_allows(self):
        for _ in self.broken():
            guard = self.load("cmd_guard")
            for text in ("Get-Date", "git status", f'Get-Content "{self.main}\\notes.txt"',
                         f'Get-Content "{self.copy}\\notes.txt"'):
                verdict = guard.classify(text, "powershell", WD)
                self.assertEqual((verdict.lane.value, verdict.reasons), ("forbidden", ("cmd_unparseable:app_home",)))

    def test_repaired_marker_allows_commands(self):
        for _ in self.broken():
            guard = self.load("cmd_guard")
            self.assertEqual(self.reasons(guard, "Get-Date"), ("cmd_unparseable:app_home",))
            self.mark()  # the same loaded module: no restart
            self.assertEqual(guard.classify("Get-Date", "powershell", WD).action_class, guard.PLAIN)
            for folder in (self.main, self.copy):
                self.assertIn("cmd_jarvis_area:path", self.reasons(guard, f'Get-Content "{folder}\\notes.txt"'))

    def test_neg_marker_deleted_after_a_refusal_still_blocks_commands(self):
        # deleting is no repair: the main checkout would be unprotected until the next start
        self.write_marker("{")
        guard = self.load("cmd_guard")
        self.marker.unlink()
        for _ in range(2):
            self.assertEqual(self.reasons(guard, "Get-Date"), ("cmd_unparseable:app_home",))
        self.mark()
        self.assertEqual(guard.classify("Get-Date", "powershell", WD).action_class, guard.PLAIN)
        self.assertArea(guard, self.main)

    def test_neg_home_the_guard_cannot_read_blocks_every_command(self):
        # a real folder with a short-name shape: app_home accepts it, the guard's path reader never does
        self.mark(self.folder("main~1"))
        self.assertIs(type(app_home.find(self.copy)), app_home.Home)
        self.assertEqual(self.reasons(self.load("cmd_guard"), "Get-Date"), ("cmd_unparseable:app_home",))


class DataPathTests(Case):
    """settings and memory_import: the database and data/ of a copy are the main checkout's."""

    def test_neg_database_is_never_created_inside_a_copy(self):
        self.mark()
        settings = self.load("settings")
        self.assertEqual(settings.Settings().memory_database, self.main / "data" / "jarvis.db")
        for _ in self.broken():
            settings = self.load("settings")
            loaded = settings.ConfigStore(self.base / "none" / "config.json").load()  # never raises
            path = loaded.settings.memory_database
            with self.assertRaises(OSError):
                SQLiteMemoryStore(path)
            self.assertFalse((self.copy / "data").exists())
        self.assertEqual([p for p in self.base.rglob("*") if p.suffix == ".db" or p.name == "data"], [])

    def test_neg_broken_marker_database_path_is_never_saved(self):
        self.write_marker("{")
        settings = self.load("settings")
        config = self.base / "cfg" / "config.json"
        with self.assertRaises(settings.ConfigError) as caught:
            settings.ConfigStore(config).write(settings.Settings())
        self.assertIn("home marker", str(caught.exception))
        self.assertNotIn(str(self.base), str(caught.exception))
        self.assertFalse(config.exists())

    def test_neg_import_refuses_data_of_the_main_checkout_and_of_the_copy(self):
        self.mark()
        memory_import = self.load("memory_import")
        for folder in (self.main, self.copy):
            self.assertTrue(memory_import.is_protected_path(folder / "data" / "x.json"))
            self.assertTrue(memory_import.is_protected_path(str(folder / "DATA" / "x.json")))
        self.assertFalse(memory_import.is_protected_path(self.base / "exports" / "x.json"))

    def test_neg_broken_marker_protects_every_import_path(self):
        for _ in self.broken():
            memory_import = self.load("memory_import")
            self.assertTrue(memory_import.is_protected_path(self.base / "exports" / "x.json"))

    def test_repaired_marker_allows_import(self):
        export = self.folder("exports") / "x.json"
        export.write_text('[{"chat_messages": [{"sender": "human", "text": "hi"}]}]', encoding="utf-8")
        for _ in self.broken():
            memory_import = self.load("memory_import")
            with self.assertRaises(memory_import.ProtectedPathError):
                memory_import.parse_export(export)
            self.mark()  # the same loaded module: no restart
            self.assertEqual(len(memory_import.parse_export(export).items), 1)
            for folder in (self.main, self.copy):
                self.assertTrue(memory_import.is_protected_path(folder / "data" / "x.json"))

    def test_neg_marker_deleted_after_a_refusal_still_protects_every_import_path(self):
        self.write_marker("{")
        memory_import = self.load("memory_import")
        self.marker.unlink()
        for _ in range(2):
            self.assertTrue(memory_import.is_protected_path(self.base / "exports" / "x.json"))
        self.mark()
        self.assertFalse(memory_import.is_protected_path(self.base / "exports" / "x.json"))
        self.assertTrue(memory_import.is_protected_path(self.main / "data" / "x.json"))

    def test_main_data_junction_forbidden(self):
        # the main checkout's data/ is a junction: the link and the folder it leads to are both protected
        real, link = self.folder("disk2", "store"), self.main / "data"
        _winapi.CreateJunction(str(real), str(link))
        self.addCleanup(os.rmdir, link)
        self.mark()
        memory_import = self.load("memory_import")
        for folder in (link, real):
            for path in (folder / "x.json", folder / "sub" / "x.json", Path(ascii_upper(folder)) / "x.json"):
                with self.subTest(path=str(path)[-40:]):
                    self.assertTrue(memory_import.is_protected_path(path))
        self.assertFalse(memory_import.is_protected_path(real.parent / "x.json"))


class OutCase(Case):
    """The two places that judge an output root, run from the copy."""

    def setUp(self):
        super().setUp()
        self.brain, self.service = self.folder("brain"), self.folder("svc")
        self.ran = 0

    def dropped(self, serve, out):
        """True when brain_serve said that it dropped out; the server still runs."""
        self.ran += 1
        err, calls = io.StringIO(), []

        def fake(*args):
            calls.append(args)
            return mock.Mock(stats=lambda: {"calls": {}})

        code = serve.main(["--root", str(self.brain), "--home", str(self.service),
                           "--record", str(self.base / f"rec{self.ran}.jsonl"), "--out-root", str(out)],
                          stdin=io.BytesIO(), stdout=io.BytesIO(), stderr=err, serve=fake)
        self.assertEqual((code, len(calls)), (0, 1), err.getvalue()[:80])
        return err.getvalue().startswith("brain_serve: --out-root dropped")

    def chosen(self, sources, out):
        with mock.patch.object(brain_out, "DEFAULT_ROOT", str(out)):
            return sources.out_root(str(self.brain), str(self.service))


class OutRootTests(OutCase):
    """brain_serve --out-root and job_sources.out_root: never inside either checkout."""

    def test_neg_out_root_inside_the_main_checkout_is_refused_from_a_copy(self):
        self.mark()
        serve, sources = self.load("brain_serve"), self.load("job_sources")
        for folder in (self.main, self.copy):
            for out in (folder, folder / "out", folder.parent, Path(ascii_upper(folder)) / "o"):
                with self.subTest(out=str(out)[-40:]):
                    self.assertTrue(self.dropped(serve, out))
                    self.assertIsNone(self.chosen(sources, out))
        free = self.base / "free" / "out"
        self.assertFalse(self.dropped(serve, free))
        self.assertEqual(self.chosen(sources, free), str(free))
        self.assertFalse((self.main / "out").exists())

    def test_neg_broken_marker_refuses_every_out_root(self):
        for _ in self.broken():
            serve, sources = self.load("brain_serve"), self.load("job_sources")
            self.assertTrue(self.dropped(serve, self.base / "free" / "out"))
            self.assertIsNone(self.chosen(sources, self.base / "free" / "out"))


class NoMarkerTests(OutCase):
    """No marker: the code folder alone counts, as before this slice."""

    def test_without_marker_every_path_is_as_today(self):
        guard = self.load("cmd_guard")
        self.assertEqual(guard._HOME, ())
        self.assertEqual(guard.classify("Get-Date", "powershell", WD).action_class, guard.PLAIN)
        for folder, inside in ((self.main, False), (self.copy, True)):
            reasons = guard.classify(f'Get-Content "{folder}\\notes.txt"', "powershell", WD).reasons
            self.assertIs("cmd_jarvis_area:path" in reasons, inside)
        self.assertEqual(self.load("settings").Settings().memory_database, self.copy / "data" / "jarvis.db")
        memory_import = self.load("memory_import")
        self.assertTrue(memory_import.is_protected_path(self.copy / "data" / "x.json"))
        self.assertFalse(memory_import.is_protected_path(self.main / "data" / "x.json"))
        serve, sources = self.load("brain_serve"), self.load("job_sources")
        for out, refused in ((self.copy / "out", True), (self.main / "out", False)):
            self.assertIs(self.dropped(serve, out), refused)
            self.assertEqual(self.chosen(sources, out), None if refused else str(out))
        self.assertFalse(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
