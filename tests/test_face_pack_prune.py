"""E7PACK1: cleanup of old face_pack zips (dev/face_pack/prune.py). FACEPACK3: the window started from a package.

Every test works in its own TemporaryDirectory and sets file times itself.
"""

import _winapi
import contextlib
import dataclasses
import io
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from dev.face_pack import build as fp
from dev.face_pack import prune as pr

OUT = "build/face_pack"


def zip_name(number):
    return f"face_pack_{number:012x}.zip"


class PruneCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "repo"
        self.folder = self.root / "build" / "face_pack"
        self.folder.mkdir(parents=True)

    def put(self, name, age, folder=None):
        """A file that is ``age`` seconds older than a fixed moment."""
        path = (folder or self.folder) / name
        path.write_bytes(b"x")
        os.utime(path, (1_700_000_000 - age,) * 2)
        return path

    def junction(self, link, target):
        _winapi.CreateJunction(str(target), str(link))
        self.addCleanup(lambda: os.path.isjunction(link) and os.rmdir(link))

    def names(self, folder=None):
        return sorted(os.listdir(folder or self.folder))


class PruneTests(PruneCase):
    def test_neg_other_names_and_links_are_never_deleted(self):
        good = zip_name(9)
        others = [good + ".bak", "x" + good, "." + good + ".part", good.replace(".zip", "xzip"), "notes.txt",
                  "face_pack_00000000000.zip", "face_pack_0000000000000.zip", "face_pack_00000000000g.zip",
                  "face_pack_ABCDEF000000.zip", "FACE_PACK_00000000000a.zip", "face_pack_00000000000b.ZIP",
                  "face_pack_٠٠٠٠٠٠٠٠٠٠٠٠.zip"]
        for name in others:
            self.put(name, 900)
        (self.folder / zip_name(100)).mkdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        self.put(zip_name(1), 900, outside)
        self.junction(self.folder / zip_name(101), outside)
        self.put(zip_name(102), 900)  # reported as a symlink below: creating one needs a right
        sub = self.folder / "sub"
        sub.mkdir()
        self.put(zip_name(103), 900, sub)
        for number in range(5):
            self.put(zip_name(number), number)
        real_lstat = os.lstat

        def lstat(path, **kwargs):
            info = real_lstat(path, **kwargs)
            return os.stat_result((0o120777, *info[1:])) if Path(path).name == zip_name(102) else info

        with mock.patch.object(pr.os, "lstat", lstat):
            result = pr.prune(self.root, OUT)
        self.assertEqual(result, pr.Pruned(tuple(map(zip_name, (0, 1, 2))), (zip_name(3), zip_name(4)), ()))
        stay = [*others, *map(zip_name, (0, 1, 2, 100, 101, 102)), "sub"]
        self.assertEqual(self.names(), sorted(stay))
        self.assertEqual(self.names(outside), [zip_name(1)])
        self.assertEqual(self.names(sub), [zip_name(103)])

    def test_neg_links_do_not_count_as_one_of_the_three(self):
        for number in range(3):
            (self.folder / zip_name(100 + number)).mkdir()
            self.put(zip_name(number), 900 + number)
        self.assertEqual(pr.prune(self.root, OUT), pr.Pruned(tuple(map(zip_name, range(3))), (), ()))

    def test_neg_out_of_base_folder_is_refused(self):
        outside = self.root / "talk"
        beside = self.root / "build" / "face_pack2"
        for folder in (outside, beside, self.root / "build"):
            folder.mkdir(exist_ok=True)
            for number in range(5):
                self.put(zip_name(number), number, folder)
        self.junction(self.folder / "link", outside)
        for out in ("talk", outside, beside, "build", ".", "", f"{OUT}/../../talk", f"{OUT}/link", f"{OUT}:x",
                    r"\\server\share", r"\\?\C:\x", None, 5, b"build/face_pack", "a\0b"):
            with self.subTest(out=out):
                self.assertIsInstance(pr.prune(self.root, out), fp.Refusal)
        for folder in (outside, beside):
            self.assertEqual(len(self.names(folder)), 5)

    def test_neg_base_folder_that_is_a_link_is_refused(self):
        """The builder accepts a link that stays in the repo; the cleanup must not."""
        talk = self.root / "talk"
        talk.mkdir()
        for number in range(5):
            self.put(zip_name(number), number, talk)
        self.folder.rmdir()
        self.junction(self.folder, talk)
        self.assertEqual(pr.prune(self.root, OUT), fp.Refusal("build/face_pack is a link"))
        self.assertEqual(len(self.names(talk)), 5)

    def test_neg_bad_root_is_refused(self):
        wrong = fp.Refusal("the repo root must be an absolute local path")
        for root in ("", ".", "repo", r"C:repo", r"\repo", r"\\server\share\repo", r"\\?\C:\repo"):
            with self.subTest(root=root):
                self.assertEqual(pr.prune(root, OUT), wrong)
        for root in (None, 5, b"C:\\repo", "C:\\a\0b", self.tmp / "missing"):
            with self.subTest(root=root):
                self.assertIsInstance(pr.prune(root, OUT), fp.Refusal)

    def test_neg_missing_folder_is_refused_without_its_path(self):
        self.assertEqual(pr.prune(self.root, f"{OUT}/secret"), fp.Refusal("prune failed: FileNotFoundError"))

    def test_neg_a_zip_that_cannot_be_deleted_is_reported_and_the_rest_goes(self):
        for number in range(6):
            self.put(zip_name(number), number)
        with open(self.folder / zip_name(4), "rb"):  # Windows refuses to delete an open file
            result = pr.prune(self.root, OUT)
        self.assertEqual((result.removed, result.stuck), ((zip_name(3), zip_name(5)), (zip_name(4),)))
        self.assertEqual(self.names(), sorted(map(zip_name, (0, 1, 2, 4))))

    def test_three_newest_stay(self):
        """Zips of the real builder; age decides, not the name."""
        order = (3, 0, 4, 1, 2)  # newest first
        for age, number in enumerate(order):
            built = fp.build(fp.Plan(self.root, f"{number:012x}" + "0" * 28, (("a.py", b"x"),), (), ()), OUT)
            self.assertEqual(built, self.folder / zip_name(number))
            os.utime(built, (1_700_000_000 - age,) * 2)
        names = tuple(map(zip_name, order))
        self.assertEqual(pr.prune(self.root, self.folder), pr.Pruned(names[:3], names[3:], ()))
        self.assertEqual(self.names(), sorted(names[:3]))
        self.assertEqual(pr.prune(str(self.root), OUT), pr.Pruned(names[:3], (), ()))

    def test_same_time_is_ordered_by_name(self):
        for number in range(4):
            self.put(zip_name(number), 0)
        self.assertEqual(pr.prune(self.root, OUT).removed, (zip_name(0),))


class RecheckTests(PruneCase):
    """PK2PRUNE1: only the file that was looked at is deleted. Zips 3 and 4 are the ones to go."""

    KEPT = tuple(map(zip_name, (0, 1, 2)))

    def setUp(self):
        super().setUp()
        for number in range(5):
            self.put(zip_name(number), number)

    def prune_after(self, step, change):
        """prune() with ``change`` run right after its own ``step`` (a function of the module) is done."""
        real = getattr(pr, step)

        def then_change(*args):
            result = real(*args)
            change()
            return result

        with mock.patch.object(pr, step, then_change):
            return pr.prune(self.root, OUT)

    def test_file_swapped_before_unlink_kept(self):
        """Same name, size and time, but another file."""
        spare = self.put("spare", 4)
        result = self.prune_after("_zips", lambda: os.replace(spare, self.folder / zip_name(4)))
        self.assertEqual(result, pr.Pruned(self.KEPT, (zip_name(3),), (zip_name(4),)))
        self.assertEqual(self.names(), sorted((*self.KEPT, zip_name(4))))

    def test_file_rewritten_before_unlink_kept(self):
        """The same file with a new time: it may be the newest zip now."""
        result = self.prune_after("_zips", lambda: self.put(zip_name(4), -9))
        self.assertEqual(result, pr.Pruned(self.KEPT, (zip_name(3),), (zip_name(4),)))
        self.assertIn(zip_name(4), self.names())

    def test_file_gone_before_unlink_is_stuck_and_the_rest_goes(self):
        result = self.prune_after("_zips", (self.folder / zip_name(3)).unlink)
        self.assertEqual(result, pr.Pruned(self.KEPT, (zip_name(4),), (zip_name(3),)))

    def test_hard_linked_zip_kept(self):
        """It is not ours, so it does not take one of the three places either."""
        for number in (1, 4):
            os.link(self.folder / zip_name(number), self.tmp / f"other{number}")
        self.assertEqual(pr.prune(self.root, OUT), pr.Pruned(tuple(map(zip_name, (0, 2, 3))), (), ()))
        self.assertEqual(self.names(), sorted(map(zip_name, range(5))))

    def test_hard_link_made_before_unlink_kept(self):
        result = self.prune_after("_zips", lambda: os.link(self.folder / zip_name(4), self.tmp / "other"))
        self.assertEqual(result, pr.Pruned(self.KEPT, (zip_name(3),), (zip_name(4),)))
        self.assertIn(zip_name(4), self.names())

    def test_folder_swapped_refused(self):
        """The old folder's own zips are moved into the new one, so only the folder tells them apart."""
        moved = self.tmp / "moved"

        def swap():
            self.folder.rename(moved)
            self.folder.mkdir()
            for path in list(moved.iterdir()):
                path.rename(self.folder / path.name)

        self.assertEqual(self.prune_after("_zips", swap),
                         fp.Refusal("the folder was replaced during the run; zips deleted before that: 0"))
        self.assertEqual(self.names(), sorted(map(zip_name, range(5))))

    def test_folder_moved_away_after_a_delete_refused(self):
        real_unlink = os.unlink

        def unlink(path):
            real_unlink(path)
            self.folder.rename(self.tmp / "moved")

        with mock.patch.object(pr.os, "unlink", unlink):
            result = pr.prune(self.root, OUT)
        self.assertEqual(result, fp.Refusal("the folder was replaced during the run; zips deleted before that: 1"))
        self.assertEqual(self.names(self.tmp / "moved"), sorted((*self.KEPT, zip_name(4))))

    def test_folder_turned_into_a_link_before_the_listing_refused(self):
        """A junction put there after the path check: its target's zips are not ours."""
        talk = self.root / "talk"
        self.folder.rename(talk)
        self.folder.mkdir()

        def link():
            self.folder.rmdir()
            self.junction(self.folder, talk)

        self.assertEqual(self.prune_after("_folder", link),
                         fp.Refusal("the folder was replaced during the run; zips deleted before that: 0"))
        self.assertEqual(self.names(talk), sorted(map(zip_name, range(5))))

    def test_look_alike_folder_refused(self):
        """In a case-sensitive build folder FACE_PACK is another folder, but the two paths compare equal."""
        other = self.root / "build" / "FACE_PACK"
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        real_lstat = os.lstat

        def lstat(path):
            return real_lstat(elsewhere if str(path) == str(other) else path)

        for real in (other, other / "sub"):
            with self.subTest(real=real.name), mock.patch.object(pr, "_out_dir", lambda root, out, real=real: real), \
                    mock.patch.object(pr.os, "lstat", lstat):
                self.assertEqual(pr.prune(self.root, OUT), fp.Refusal("the folder is not build/face_pack"))
        self.assertEqual(self.names(), sorted(map(zip_name, range(5))))


class CliTests(PruneCase):
    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = pr.main(list(argv))
        return code, out.getvalue()

    def test_cli_lists_names_and_exit_codes(self):
        for number in range(5):
            self.put(zip_name(number), number)
        args = ("--root", str(self.root), "--out", OUT)
        with open(self.folder / zip_name(4), "rb"):
            code, out = self.run_main(*args)
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), [*(f"kept: {zip_name(n)}" for n in range(3)),
                                            f"removed: {zip_name(3)}", f"stuck: {zip_name(4)}"])
        self.assertEqual(self.run_main(*args)[0], 0)

    def test_neg_cli_has_no_default_path(self):
        for argv in ((), ("--root", str(self.root)), ("--out", OUT)):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_main(*argv), (2, ""))
        code, out = self.run_main("--root", str(self.root), "--out", "talk")
        self.assertEqual((code, out), (2, "refused: --out must be inside build/face_pack\n"))

    def test_odd_argument_refused(self):
        for number in range(5):
            self.put(zip_name(number), number)
        root = str(self.root)
        for argv in (5, [5], ["--root", 5, "--out", OUT], [b"--root", root, "--out", OUT], [Path("--root"), root]):
            with self.subTest(argv=argv):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(pr.main(argv), 2)
                self.assertRegex(out.getvalue(), r"\Arefused: bad arguments: \w+\n\Z")
        self.assertEqual(self.run_main("--root", root, "--out", None)[0], 2)
        self.assertEqual(len(self.names()), 5)


REPO = Path(__file__).resolve().parents[1]

# What the window asks for and the package leaves out on purpose. Each stands behind an "except ImportError" in the window.
LEFT_OUT = {
    "jarvis.app_home": "a stored copy's marker; the package of the second device is never a copy",
    "jarvis.app_switch": "which stored copy is active; the package of the second device is never a copy",
    "jarvis.dora_shot": "reads this machine's screens through the service side; without it a screenshot always asks",
    "jarvis.face.launch": "starts the service, which is on the other machine",
    "jarvis.face.local_service": "the service inside this process",
    "jarvis.first_answer": "a measuring aid behind --first-log",
    "jarvis.job_sources": "the service's folders; the receive folder is given without it",
    "jarvis.run_registry": "the service's process list",
    "jarvis.table_xlsx": "the Excel export, refused in a remote window",
}
# Service side, stores and keys of the service: none may be in the package or be asked for without a way out.
SERVICE = ("jarvis.face.service_host", "jarvis.face.service_config", "jarvis.face.net_server", "jarvis.face.devices",
           "jarvis.face.watch", "jarvis.face.outbox", "jarvis.face.proposals", "jarvis.face.file_blobs",
           "jarvis.face.local_pair", "jarvis.brain_out", "jarvis.job_registry", "jarvis.memory", *LEFT_OUT)
ASKED = re.compile(r"""["']([\w ./\\:-]*\w\.(?:qml|ttf|ico|svg|png))["']""")
# Where a bare name in a .py file is looked for; every other name counts from the folder of the file that holds it.
ASSET_HOME = {".qml": "jarvis/face/qml", ".ttf": "jarvis/face/fonts", ".ico": "jarvis/ui/qml/assets"}
MADE = {("jarvis/face/tg_render.py", "out.png")}  # a picture this file writes in its own temp folder, no asset

# Runs in a fresh interpreter: argv = package folder, work folder. The one line it prints is its answer.
WALK = """
import importlib, json, sys, time
from pathlib import Path
pkg, work = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(pkg))
said = {}
for path in sorted((pkg / "jarvis").rglob("*.py")):
    importlib.import_module(".".join(path.relative_to(pkg).with_suffix("").parts).removesuffix(".__init__"))
from PySide6.QtCore import QUrl
from PySide6.QtGui import QFontDatabase
from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtWidgets import QApplication
from jarvis.face import shell, tokens, tray, view
port = view.port
SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 20">'
       b'<rect x="0" y="0" width="40" height="20" fill="#ff0000"/></svg>')
DATA = [b"# bir", b"x,y", SVG]
chips = tuple(port.Chip(n, len(d), "file") for n, d in zip(("a.md", "b.csv", "c.svg"), DATA))
row = port.Row("reply:1", "text", "JARVIS", "", "Üç dosya hazır.", "09:24", chips=chips)

class Remote:
    asked = {}
    def view(self, device=None):
        return port.ViewModel((row,), "idle", "Proje", "yazili", "reader", link="ok")
    def upload(self, *a, **k):
        raise AssertionError("nothing is uploaded here")
    def send(self, command):
        self.asked[command["job"]] = command["index"]
        return port.Command(**command)
    def fetch_output(self, job):
        return DATA[self.asked[job]]

app = QApplication([])
QQuickStyle.setStyle("Basic")
engine = QQmlApplicationEngine()
warned = []
engine.warnings.connect(lambda found: warned.extend(w.toString() for w in found))
opened = []
(work / "downloads").mkdir()
keep = work / "downloads" / "JARVIS"
outputs = shell.Outputs(None, str(keep), lambda p: opened.append(Path(p).name) or True, home=work / "user")
win, face = shell.build(engine, Remote(), lambda: 0.0, shell.MemoryStore(), [(0, 0, 1920, 1040)], 1.0,
                        outputs=outputs)
face.setConnection("remote", "10.0.0.2")
face.refresh()
said["buttons"] = face.outputAvailable

def until(ready):
    for _ in range(6000):  # a hang guard only
        if ready():
            return True
        app.processEvents()
        time.sleep(0.01)
    return False

def click(ask, index):
    asked = ask("reply:1", index)
    if asked is not None:
        return asked.reason
    until(lambda: face.outputNotice)
    return face.outputNotice.get("text", "no answer")

if said["buttons"]:
    said["save"] = click(face.outputSave, 1)
    said["open"] = click(face.outputOpen, 0)
    face.outputPictureAsk("reply:1", 2)
    until(lambda: "reply:1#2" in face.outputPictures)
    said["picture"] = face.outputPictures.get("reply:1#2")
said["opened"] = opened
said["kept"] = {p.name: p.read_text("utf-8") for p in keep.iterdir()} if keep.is_dir() else {}
said["icon"] = tray.picture(app, shell.ICON)[1]
said["fonts"] = [name for family in tokens.FONT_FAMILIES.values() for name in family["files"]
                 if QFontDatabase.addApplicationFont(str(tokens.FONT_DIR / name)) < 0]
shell.stow(app, win, tray)
broken = []
for path in sorted((pkg / "jarvis/face/qml").rglob("*.qml")):
    part = QQmlComponent(engine, QUrl.fromLocalFile(str(path)))
    if part.isError():
        broken.append(part.errorString())
said["qml"], said["warned"] = broken, warned
said["outside"] = sorted(n for n, m in sys.modules.items() if n.split(".")[0] in ("jarvis", "dev", "tests")
                         and not Path(m.__file__).resolve().is_relative_to(pkg.resolve()))
print("WALK " + json.dumps(said), flush=True)
"""

# Runs in the package folder. A window that asks where its data lives must answer with the package itself.
HOMELESS = """
import importlib.util
from jarvis.face import shell
print("absent" if importlib.util.find_spec("jarvis.app_home") is None else "present")
print("root" if getattr(shell, "data_root", lambda: shell.ROOT)() == shell.ROOT else "elsewhere")
"""


def lacking(plan):
    """What the packaged window asks for and the package does not hold, except LEFT_OUT: modules and named files.

    A name counts when it stands whole between quotes. Not read: a name put together at run time (f"Inter-{w}.ttf",
    a join or a sum), one without quotes, one with other characters than ASKED has, and other endings. The source is
    read as written: the backslash of an escape ("..\\fonts" is a form feed at run time) counts as a separator, and
    words in front of a name in the same quotes belong to the name, so such a text is named as missing.
    """
    names = {entry.split(": ", 1)[1] for entry in plan.optional} - set(LEFT_OUT)
    held = {rel for rel, _ in plan.files}
    for rel, data in plan.files:
        if rel.endswith((".py", ".qml")):
            for name in ASKED.findall(data.decode("utf-8")):
                folder, path = posixpath.dirname(rel), name.replace("\\", "/")
                if rel.endswith(".py") and "/" not in path:
                    folder = ASSET_HOME.get(posixpath.splitext(path)[1], folder)
                absolute = path.startswith("/") or ":" in path  # a drive or a scheme: never a file of the package
                if (absolute or posixpath.normpath(f"{folder}/{path}") not in held) and (rel, name) not in MADE:
                    names.add(name)
    return sorted(names | set(plan.missing))


class PackageTests(unittest.TestCase):
    """FACEPACK3: a package of today's tree, unpacked in a temp folder. The window of the Nitro has nothing else."""

    @classmethod
    def setUpClass(cls):
        cls.plan = fp.plan(REPO, "a" * 40)
        if isinstance(cls.plan, fp.Refusal):
            raise AssertionError(cls.plan.reason)
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name).resolve()
        cls.package, cls.copy = cls.work / "package", cls.work / "copy"
        with zipfile.ZipFile(io.BytesIO(fp._zip_bytes(cls.plan))) as packed:
            packed.extractall(cls.package)
            packed.extractall(cls.copy)  # the one that edited() changes
        cls.said = None

    def child(self, *args):
        """One interpreter that knows the package only: no repo path, and a home and TEMP of its own."""
        home = self.work / "home"
        home.mkdir(exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
        env |= {"QT_QPA_PLATFORM": "offscreen", **dict.fromkeys(
            ("TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA"), str(home))}
        return subprocess.run([sys.executable, "-B", "-X", "utf8", *args], cwd=self.package, env=env,  # nosec B603
                              capture_output=True, encoding="utf-8", errors="replace", timeout=300, check=False)

    def walk(self):
        if self.said is None:
            done = self.child("-c", WALK, str(self.package), str(self.work))
            lines = [line[5:] for line in done.stdout.splitlines() if line.startswith("WALK ")]
            self.assertEqual((done.returncode, len(lines)), (0, 1), done.stderr[-800:])
            type(self).said = json.loads(lines[0])
        return self.said

    def edited(self, rel, more):
        """The plan of a tree that is today's package with more text at the end of rel."""
        path = self.copy / rel
        was = path.read_bytes()
        try:
            path.write_bytes(was + more.encode())
            return fp.plan(self.copy, "a" * 40)
        finally:
            path.write_bytes(was)

    @staticmethod
    def named(rel, names):
        """One line per asset name: a comment in QML, a value in Python."""
        line = "\nNEW = '{0}'\n" if rel.endswith(".py") else '\n// source: "{0}"\n'
        return "".join(line.format(name) for name in names)

    def test_neg_no_service_module_is_in_the_package(self):
        names = {rel.removesuffix(".py").replace("/", ".") for rel, _ in self.plan.files}
        for name in SERVICE:
            with self.subTest(name=name):
                self.assertTrue((REPO / (name.replace(".", "/") + ".py")).is_file(), "a stale name")
                self.assertNotIn(name, names)
                got = self.edited("jarvis/output_file.py", f"\nimport {name}\n")
                self.assertIn(name, getattr(got, "reason", "packed"))
        beside = {rel for rel, _ in self.plan.files if not rel.startswith("jarvis/face/")}
        self.assertEqual(beside, {"jarvis/output_file.py", "jarvis/open_output.py", "jarvis/out_name.py",
                                  "jarvis/ui/qml/assets/app.ico"})
        kinds = {Path(rel).suffix for rel, _ in self.plan.files}
        self.assertEqual(kinds, {".py", ".qml", ".ttf", ".txt", ".ico"})

    def test_neg_a_module_the_window_needs_and_the_package_lacks_is_named(self):
        self.assertEqual(lacking(self.plan), [])
        asked = {entry.split(": ", 1)[1] for entry in self.plan.optional}
        self.assertEqual(asked | {"jarvis.app_home"}, set(LEFT_OUT))  # asked for from E7HOME3RL on; the row may wait
        lazy = "\ndef later():\n    try:\n        import jarvis.{0}\n    except ImportError:\n        pass\n"
        for rel, more, name in (
                ("jarvis/face/shell.py", lazy.format("face.new_part"), "jarvis.face.new_part"),
                ("jarvis/face/view.py", lazy.format("new_part"), "jarvis.new_part"),
                ("jarvis/open_output.py", lazy.format("new_part"), "jarvis.new_part"),
                ("jarvis/face/shell.py", "\nNEW = 'New.ttf'\n", "New.ttf"),
                ("jarvis/face/qml/Theme.qml", "\n// source: \"icons/new.svg\"\n", "icons/new.svg")):
            with self.subTest(rel=rel, name=name):
                self.assertEqual(lacking(self.edited(rel, more)), [name])

    def test_neg_an_asset_with_a_packed_name_in_another_folder_is_named(self):
        qml, py = "jarvis/face/qml/Theme.qml", "jarvis/face/view.py"
        for rel, names in ((qml, ["Inter-Regular.ttf", "app.ico", "icons/app.ico"]),
                           (py, ["fonts/Theme.qml", "icons/app.ico"])):
            with self.subTest(rel=rel, names=names):
                self.assertEqual(lacking(self.edited(rel, self.named(rel, names))), names)
        for rel, names in ((qml, ["../fonts/Inter-Regular.ttf", "../../ui/qml/assets/app.ico"]),
                           (py, ["app.ico", "Theme.qml", "Inter-Regular.ttf", "fonts/Inter-Regular.ttf"])):
            with self.subTest(rel=rel, held=names):
                self.assertEqual(lacking(self.edited(rel, self.named(rel, names))), [])

    def test_neg_a_font_named_in_qml_is_checked(self):
        kinds = ("ttf", "svg", "png", "ico", "qml")
        names = sorted([f"New.{kind}" for kind in kinds] + [f"../fonts/New.{kind}" for kind in kinds])
        for rel in ("jarvis/face/qml/Theme.qml", "jarvis/face/view.py"):
            with self.subTest(rel=rel):
                self.assertEqual(lacking(self.edited(rel, self.named(rel, names))), names)
        # The picture that tg_render makes is let through there only.
        self.assertEqual(lacking(self.edited("jarvis/face/view.py", "\nNEW = 'out.png'\n")), ["out.png"])
        self.assertEqual(lacking(self.edited("jarvis/face/tg_render.py", "\nNEW = 'missing.png'\n")), ["missing.png"])

    def test_neg_a_name_with_a_space_or_a_backslash_is_checked(self):
        for rel in ("jarvis/face/qml/Theme.qml", "jarvis/face/view.py"):
            for name in (r"icons\missing.png", r"icons\\missing.png", "Open Sans.ttf", r"my icons\new one.svg"):
                with self.subTest(rel=rel, name=name):
                    self.assertEqual(lacking(self.edited(rel, self.named(rel, [name]))), [name])
        for rel, name in (("jarvis/face/qml/Theme.qml", r"..\\fonts\\Inter-Regular.ttf"),
                          ("jarvis/face/view.py", r"fonts\\Inter-Regular.ttf")):
            with self.subTest(rel=rel, held=name):
                self.assertEqual(lacking(self.edited(rel, self.named(rel, [name]))), [])

    def test_neg_an_absolute_name_is_missing(self):
        for rel, held in (("jarvis/face/qml/Theme.qml", "Theme.qml"),
                          ("jarvis/face/view.py", "fonts/Inter-Regular.ttf")):
            for name in ("/" + held, "//" + held, "\\" + held, "C:/" + held, "C:\\" + held, "qrc:/" + held):
                with self.subTest(rel=rel, name=name):
                    self.assertEqual(lacking(self.edited(rel, self.named(rel, [name]))), [name])

    def test_neg_a_listed_file_that_is_absent_is_named(self):
        # No packed file asks for this one by name, so only the plan's own list can tell.
        plan = dataclasses.replace(self.plan, missing=("jarvis/out_name.py",))
        self.assertEqual(lacking(plan), ["jarvis/out_name.py"])

    def test_the_window_starts_from_the_package_without_app_home(self):
        self.assertNotIn("jarvis/app_home.py", {rel for rel, _ in self.plan.files})
        done = self.child("-c", HOMELESS)
        self.assertEqual((done.returncode, done.stdout.split()), (0, ["absent", "root"]), done.stderr[-800:])
        done = self.child("-m", "jarvis.face.shell", "--check")
        self.assertEqual(0, done.returncode, done.stderr[-800:])

    def test_the_window_starts_from_the_package_alone(self):
        done = self.child("-m", "jarvis.face.shell", "--check")
        self.assertEqual(0, done.returncode, done.stderr[-800:])
        self.assertNotRegex(done.stderr, r"\.qml:\d|QML|Binding loop")
        said = self.walk()
        self.assertEqual((said["qml"], said["warned"], said["outside"], said["fonts"]), ([], [], [], []))
        self.assertIs(said["icon"], True)

    def test_the_file_buttons_work_from_the_package(self):
        said = self.walk()
        self.assertIs(said["buttons"], True)
        self.assertEqual((said["save"], said["open"]),
                         ("İndirilenler içindeki JARVIS klasörüne kaydedildi", "Açıldı"))
        self.assertEqual(said["opened"], ["a.md"])
        self.assertEqual(said["kept"], {"a.md": "# bir", "b.csv": "x,y"})
        self.assertTrue(said["picture"]["source"], said["picture"])


if __name__ == "__main__":
    unittest.main()
