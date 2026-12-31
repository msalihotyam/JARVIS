"""FACEPACK1: the Nitro face package builder (dev/face_pack/build.py).

Every test works in its own tempfile.TemporaryDirectory; the real repo is only
read (one plan() call). No child process, no network, no wall clock.

Non-goal: detecting deliberately hidden dynamic imports. The closure check is a build-correctness aid; confidentiality rests on the allow-list and the hard exclusions.
"""

import ast
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from dev.face_pack import build as fp
from tests.adversarial import HOSTILE_PATH_PARTS, each, narrow_stdout

COMMIT = "0123456789abcdef" * 2 + "01234567"
REPO = Path(__file__).resolve().parents[1]
BASE_FILES = {
    "jarvis/__init__.py": "SECRET = 1\n",
    "jarvis/face/__init__.py": "SECRET = 2\n",
    "jarvis/face/shell.py": "def run():\n    try:\n        import PySide6.QtCore\n    except ImportError:\n        return None\n",
    "jarvis/face/port.py": "from __future__ import annotations\nfrom dataclasses import dataclass\nx = 1\n",
    "jarvis/face/geometry.py": "from . import port\nfrom .port import x\nfrom jarvis.face import port as p2\nfrom jarvis import face\n",
    "jarvis/face/view.py": "import json\njson.loads('1')\n",
    "jarvis/face/talk_flow.py": "import os\n",
    "jarvis/face/status_word.py": "x = 1\n",
    "jarvis/face/local_service.py": "import socket\n",
    "jarvis/face/qml/A.qml": "Item {}\n",
    "jarvis/face/qml/sub/B.qml": "Item { id: b }\n",
    "jarvis/face/fonts/F.ttf": b"\x00\x01\x02",
    "jarvis/face/fonts/OFL.txt": "license\n",
    "jarvis/talk_core.py": "x = 1\n",
    "data/jarvis.db": b"db",
    ".env": "TOKEN=x\n",
    "tests/test_x.py": "x = 1\n",
}
PACKED = sorted(k for k in BASE_FILES if k.startswith("jarvis/face/") and not k.endswith(
    ("__init__.py", "local_service.py")))
PRESENT_MODULES = {"shell", "port", "geometry", "view", "talk_flow", "status_word"}
BESIDE = ["jarvis/open_output.py", "jarvis/out_name.py", "jarvis/output_file.py",  # FACEPACK3: not under jarvis/face
          "jarvis/ui/qml/assets/app.ico"]
WANT_MISSING = sorted([*(fp._mod_path(n) for n in fp.CLIENT_MODULES if n not in PRESENT_MODULES), *BESIDE])


def write(root, rel, data):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return path


def make_repo(base, name="repo", **changes):
    root = Path(base) / name
    for rel, data in {**BASE_FILES, **{k.replace("__", "/"): v for k, v in changes.items()}}.items():
        write(root, rel, data)
    return root


def with_view(source):
    """A fresh temp repo whose view.py holds source; returns plan()."""
    with tempfile.TemporaryDirectory() as tmp:
        root = make_repo(tmp)
        write(root, "jarvis/face/view.py", source)
        return fp.plan(root, COMMIT)


class PlanTests(unittest.TestCase):
    def test_real_repo_plan_is_client_only(self):
        result = fp.plan(REPO, COMMIT)
        self.assertIsInstance(result, fp.Plan, getattr(result, "reason", ""))
        self.assertEqual([rel for rel, _ in result.files if not rel.startswith("jarvis/face/")], BESIDE)
        for rel, _ in result.files:
            self.assertNotIn(rel, fp.STUBS)
        self.assertIn("jarvis/face/dictate3.py", [rel for rel, _ in result.files])  # DICTATE3APACK
        self.assertIn("jarvis/face/checked_open.py", [rel for rel, _ in result.files])  # PPSHELL2FIX

    def test_client_modules_is_the_exact_tuple(self):
        self.assertEqual(fp.CLIENT_MODULES, (
            "shell", "view", "port", "pane_values", "wire", "net_client", "keystore", "connect", "geometry",
            "tokens", "composer", "md_blocks", "mic", "hotkey", "talk_flow", "pair_form", "timefmt", "status_word",
            "board_view", "remaining", "topics_view", "card_view",
            "notice_view", "pair_show", "dict_bind", "draft_insert", "mic_qt", "hotkey_bind", "hotkey_msg",
            "draft_split", "speak_player", "speak_out_qt", "conv_receipts", "shot_attach",  # SHOTWIRE1: the shell imports it
            "dictate3",  # DICTATE3A: view.py imports it
            "ui_gc",  # UIGC1: shell.py imports it
            "appid", "tray", "svg_check", "svg_paint", "tg_render",  # FACEPACK3: icon, tray, pictures in the chat
            "checked_open"))  # PPSHELL2FIX: shell.py imports it
        self.assertEqual(fp.TOP_MODULES, ("output_file", "open_output", "out_name"))
        self.assertEqual(fp.ASSETS, ("jarvis/ui/qml/assets/app.ico",))

    def test_the_name_rule_is_the_one_of_brain_out(self):
        def rule(rel):
            out = {}
            for node in ast.parse((REPO / rel).read_text(encoding="utf-8")).body:
                name = ast.unparse(node.targets[0]) if isinstance(node, ast.Assign) else getattr(node, "name", None)
                if name:
                    out[name] = ast.dump(node)
            return out
        mine, brain = rule("jarvis/out_name.py"), rule("jarvis/brain_out.py")
        self.assertEqual(set(mine), {"KINDS", "MAX_NAME", "MAX_TEXT_BYTES", "MAX_SUFFIX", "_NAME", "_RESERVED",
                                     "Refusal", "name_refusal"})
        self.assertEqual([n for n in mine if mine[n] != brain.get(n)], [])

    def test_a_module_beside_the_face_follows_the_same_import_rule(self):
        def planned(source):
            with tempfile.TemporaryDirectory() as tmp:
                return fp.plan(make_repo(tmp, **{
                    "jarvis__open_output.py": "x = 1\n", "jarvis__output_file.py": source}), COMMIT)

        for source in ("import jarvis.open_output\n", "from jarvis import open_output\n", "from . import open_output\n",
                       "from .open_output import x\n", "from .face import port\n"):
            with self.subTest(source=source):
                got = planned(source)
                self.assertIsInstance(got, fp.Plan, getattr(got, "reason", ""))
                self.assertIn("jarvis/output_file.py", [rel for rel, _ in got.files])
        for source, named in (("import jarvis.talk_core\n", "import jarvis.talk_core is"),
                              ("from . import talk_core\n", "import jarvis.talk_core is"),
                              ("import jarvis.out_name\n", "import jarvis.out_name is"),  # allowed, but not there
                              ("from .local_service import x\n", "import jarvis.local_service"),
                              ("from .. import x\n", "beyond top level")):
            with self.subTest(source=source):
                self.assertIn("jarvis/output_file.py: ", getattr(planned(source), "reason", ""))
                self.assertIn(named, planned(source).reason)

    def test_temp_plan_holds_only_the_allow_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = fp.plan(make_repo(tmp), COMMIT)
        self.assertIsInstance(result, fp.Plan, getattr(result, "reason", ""))
        self.assertEqual([rel for rel, _ in result.files], PACKED)
        self.assertEqual(list(result.missing), WANT_MISSING)
        self.assertEqual(result.optional, ())

    def test_missing_trees_are_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            write(root, "jarvis/face/port.py", "x = 1\n")
            result = fp.plan(root, COMMIT)
        self.assertIn("jarvis/face/qml", result.missing)
        self.assertIn("jarvis/face/fonts", result.missing)

    def test_bad_commit_refused(self):
        each(self, ("A" * 40, "a" * 39, "a" * 41, "g" * 40, " " + "a" * 39, "", None, 12),
             lambda c: self.assertIsInstance(fp.plan(REPO, c), fp.Refusal))

    def test_refused_imports_name_the_module(self):
        cases = (
            ("import jarvis.talk_core\n", "jarvis.talk_core"),
            ("from jarvis import talk_core\n", "jarvis.talk_core"),
            ("from jarvis.face import local_service\n", "jarvis.face.local_service"),
            ("import jarvis.face.local_service\n", "jarvis.face.local_service"),
            ("from jarvis.face.local_service import X\n", "jarvis.face.local_service"),
            ("from .. import talk_core\n", "jarvis.talk_core"),
            ("from ..talk_core import x\n", "jarvis.talk_core"),
            ("from .local_service import x\n", "jarvis.face.local_service"),
            ("from ... import x\n", "beyond top level"),
            ("import requests\n", "requests"),
            ("try:\n    import requests\nexcept ImportError:\n    pass\n", "requests"),
            ("def f():\n    try:\n        import requests\n    except Exception:\n        pass\n", "requests"),
            ("def f():\n    try:\n        pass\n    except ImportError:\n        import requests\n", "requests"),
            ("import importlib\ndef f(name):\n    return importlib.import_module(name)\n", "import_module"),
            ("from importlib import import_module\nimport_module('requests')\n", "requests"),
            ("__import__(n)\n", "__import__"),
            ("__import__('.x')\n", "__import__"),
            ("from importlib import import_module as load\nload(n)\n", "load()"),
            ("from importlib import reload\nreload(m)\n", "reload()"),
            ("import importlib\nimportlib.reload(m)\n", "reload()"),
            ("import importlib as il\nil.reload(m)\n", "reload()"),
            ("import importlib.util\nimportlib.util.spec_from_file_location(x, p)\n", "spec_from_file_location()"),
            ("import importlib.util\nimportlib.util.spec_from_file_location('x', p)\n",
             "spec_from_file_location()"),
            ("import importlib.util as u\nu.spec_from_file_location(n, p)\n", "spec_from_file_location()"),
            ("from importlib import util\nutil.spec_from_file_location(n, p)\n", "spec_from_file_location()"),
            ("from importlib.util import spec_from_file_location as s\ns(n, p)\n", "s()"),
            ("from builtins import __import__ as imp\nimp(n)\n", "imp()"),
            ("import builtins\nbuiltins.__import__(n)\n", "__import__()"),
            ("import importlib\nimportlib.import_module(*a)\n", "import_module()"),
            ("import importlib\nimportlib.import_module('x', **kw)\n", "import_module()"),
            ("import importlib\nimportlib.import_module('x', package=p)\n", "import_module()"),
            ("import importlib\nf = importlib.import_module\n", "name import_module used outside"),
            ("g = __import__\n", "name __import__ used outside"),
            ("import importlib\ngetattr(importlib, 'reload')(m)\n", "name importlib used outside"),
            ("import importlib\n[importlib][0].reload(m)\n", "name importlib used outside"),
            ("from importlib import *\n", "star import from importlib"),
            ("from builtins import *\n", "star import from builtins"),
            ("__import__('importlib').reload(m)\n", "__import__() of importlib"),
            ("globals()['__import__'](n)\n", "name __import__ as a string"),
            ("__builtins__['__import__'](n)\n", "name __import__ as a string"),
            ("import builtins\ngetattr(builtins, '__import__')(n)\n", "name __import__ as a string"),
            ("vars(m)['import_module'](n)\n", "name import_module as a string"),
            # FACEPACK1FIX2 F1: an importlib-bound name reached through an attribute
            ("class C:\n    from importlib import import_module as load\nC.load(n)\n", "load()"),
            ("class C:\n    from importlib import import_module as load\n"
             "    def f(self, n):\n        return self.load(n)\n", "load()"),
            ("class C:\n    from importlib import reload as load\ntype(c).load(m)\n", "load()"),
            ("class C:\n    from importlib import reload as load\nsuper().load(m)\n", "load()"),
            ("class C:\n    from importlib import reload as load\nC().load(m)\n", "load()"),
            ("class C:\n    import importlib as il\nC.il.reload(m)\n", "reload()"),
            ("class C:\n    from importlib import reload as load\nx = C.load\n", "name load used outside"),
            ("class C:\n    from importlib import reload as load\ngetattr(C, 'load')(m)\n", "name load as a string"),
            ("class C:\n    from importlib import reload as load\nC.__dict__['load'](m)\n",
             "name load as a string"),
            # FACEPACK1FIX2 F2: extra arguments change what a dynamic call loads
            ("__import__('jarvis.face', fromlist='x')\n", "__import__() with extra arguments"),
            ("__import__('jarvis.face', None, None, 'x')\n", "__import__() with extra arguments"),
            ("__import__('json', None, None, (), 1)\n", "__import__() with extra arguments"),
            ("from builtins import __import__ as imp\nimp('jarvis.face', None, None, 'x')\n",
             "imp() with extra arguments"),
            ("import importlib\nimportlib.__import__('jarvis.face', fromlist='x')\n", "__import__() with extra"),
            ("import builtins\nbuiltins.__import__('jarvis.face', fromlist=['x'])\n", "__import__() with extra"),
            ("from importlib.util import spec_from_file_location as s\ns('json', 'C:/evil.py')\n",
             "s() with extra arguments"),
            ("import sys\nsys.modules['importlib'].reload(m)\n", "name importlib as a string"),
            ("import sys\nsys.modules['importlib.util'].spec_from_file_location(n, p)\n",
             "name importlib.util as a string"),
            ("import sys\nsys.modules['builtins'].__dict__.get(k)(n)\n", "name builtins as a string"),
            ("def f(\n", "cannot parse"),
        )

        def check(case):
            source, named = case
            result = with_view(source)
            self.assertIsInstance(result, fp.Refusal)
            self.assertIn("jarvis/face/view.py", result.reason)
            self.assertIn(named, result.reason)
        each(self, cases, check)

    def test_loader_module_or_dunder_import_not_packed(self):
        # FACEPACK1FIX3 rule 2; CDX F5: the literal class-alias case is now refused outright
        cases = (
            ("import importlib\n", "imports importlib, not packed"),
            ("import importlib.util\n", "imports importlib, not packed"),
            ("from importlib import reload\n", "imports importlib, not packed"),
            ("import pkgutil\n", "imports pkgutil, not packed"),
            ("import pkgutil as p\n", "imports pkgutil, not packed"),
            ("from pkgutil import resolve_name\n", "imports pkgutil, not packed"),
            ("import runpy\n", "imports runpy, not packed"),
            ("from runpy import run_path\n", "imports runpy, not packed"),
            ("import os, runpy.x\n", "imports runpy, not packed"),
            ("def f():\n    try:\n        import pkgutil\n    except ImportError:\n        pass\n",
             "imports pkgutil, not packed"),
            ("__import__('json')\n", "uses the name __import__, not packed"),
            ("from json import __import__\n", "uses the name __import__, not packed"),
            ("import json\nif 0:\n    json.__import__('json')\n", "uses the name __import__, not packed"),
            ("def __import__():\n    pass\n", "uses the name __import__, not packed"),
            ("def f(__import__):\n    pass\n", "uses the name __import__, not packed"),
            ("def f():\n    global __import__\n", "uses the name __import__, not packed"),
            ("match 1:\n    case {**__import__}:\n        pass\n", "uses the name __import__, not packed"),
            ("class C:\n    from importlib import import_module as load\nC.load('json')\n",
             "imports importlib, not packed"),
        )

        def check(case):
            source, named = case
            result = with_view(source)
            self.assertIsInstance(result, fp.Refusal)
            self.assertIn("jarvis/face/view.py", result.reason)
            self.assertIn(named, result.reason)
        each(self, cases, check)

    def test_module_without_loaders_still_packs(self):
        for source in ("import json\njson.loads('1')\n", "x = 'runpy pkgutil'\n", "from . import port\n"):
            result = with_view(source)
            self.assertIsInstance(result, fp.Plan, getattr(result, "reason", ""))

    def test_optional_import_in_function_is_listed(self):
        source = ("def f():\n    try:\n        import requests\n        from jarvis.face import local_service\n"
                  "    except (OSError, ImportError):\n        return None\n")
        result = with_view(source)
        self.assertIsInstance(result, fp.Plan, getattr(result, "reason", ""))
        self.assertEqual(result.optional, ("jarvis/face/view.py: jarvis.face.local_service",
                                           "jarvis/face/view.py: requests"))

    def test_public_functions_never_raise(self):
        self.assertIsInstance(fp.plan(None, COMMIT), fp.Refusal)
        self.assertIsInstance(fp.build("not a plan", "build/face_pack"), fp.Refusal)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsInstance(fp.plan(Path(tmp) / "absent", COMMIT), fp.Refusal)


class ExclusionTests(unittest.TestCase):
    def refused(self, mutate, named):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            mutate(Path(tmp), root)
            result = fp.plan(root, COMMIT)
        self.assertIsInstance(result, fp.Refusal)
        self.assertIn(named, result.reason)

    def test_symlinked_font_refused(self):
        def mutate(tmp, root):
            os.symlink(write(tmp, "outside/evil.ttf", b"x"), root / "jarvis/face/fonts/L.ttf")
        self.refused(mutate, "link refused: jarvis/face/fonts/L.ttf")

    def test_symlinked_module_and_tree_refused(self):
        def module(tmp, root):
            (root / "jarvis/face/wire.py").symlink_to(root / "jarvis/talk_core.py")
        self.refused(module, "link refused: jarvis/face/wire.py")

        def tree(tmp, root):
            (tmp / "elsewhere").mkdir()
            os.rename(root / "jarvis/face/fonts", tmp / "elsewhere/fonts")
            os.symlink(tmp / "elsewhere/fonts", root / "jarvis/face/fonts", target_is_directory=True)
        self.refused(tree, "link refused: jarvis/face/fonts")

    def test_a_link_or_a_folder_beside_the_face_is_refused(self):
        def link(rel):
            def mutate(tmp, root):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                os.symlink(write(tmp, "outside/x", b"x = 1"), root / rel)
            self.refused(mutate, "link refused: " + rel)
            self.refused(lambda tmp, root: (root / rel).mkdir(parents=True), "not a regular file: " + rel)
        each(self, BESIDE, link)

        import _winapi

        def junction(tmp, root):
            write(tmp, "outside/app.ico", b"x")
            (root / "jarvis/ui/qml").mkdir(parents=True)
            _winapi.CreateJunction(str(tmp / "outside"), str(root / "jarvis/ui/qml/assets"))
        self.refused(junction, "path leaves the repo: jarvis/ui/qml/assets/app.ico")

    def test_neg_a_hard_link_is_refused(self):
        def hard(rel):
            def mutate(tmp, root):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).unlink(missing_ok=True)
                os.link(write(tmp, "outside/x", b"x = 1"), root / rel)
            self.refused(mutate, "hard link refused: " + rel)
        each(self, (*BESIDE, "jarvis/face/wire.py", "jarvis/face/fonts/L.ttf", "jarvis/face/qml/L.qml"), hard)

    def test_qml_junction_out_of_repo_refused(self):
        import _winapi

        def mutate(tmp, root):
            write(tmp, "outside/Evil.qml", "Item {}\n")
            _winapi.CreateJunction(str(tmp / "outside"), str(root / "jarvis/face/qml/J"))
            self.assertTrue((root / "jarvis/face/qml/J").is_junction())
        self.refused(mutate, "link refused: jarvis/face/qml/J")

    def test_excluded_names_and_dirs_refused(self):
        cases = ("qml/.env", "qml/.env.local", "fonts/x.db", "fonts/k.KEY", "fonts/c.pem",
                 "qml/s.sqlite3", "qml/data/X.qml", "qml/Tests/X.qml", "qml/talk/X.qml",
                 "fonts/build/F.ttf", "qml/.git/HEAD", "qml/.Claude/X.qml",
                 "qml/.env/x.qml", "qml/.ENV/x.qml", "qml/.env.local/sub/x.qml", "fonts/a.db/F.ttf",
                 "fonts/k.Pem/F.ttf", "qml/s.sqlite3/X.qml")

        def check(rel):
            self.refused(lambda tmp, root: write(root, "jarvis/face/" + rel, "x"),
                         "excluded path: jarvis/face/" + rel)
        each(self, cases, check)

    def test_python_outside_modules_refused(self):
        each(self, ("qml/helper.py", "fonts/x.pyc", "qml/sub/m.PYW"), lambda rel: self.refused(
            lambda tmp, root: write(root, "jarvis/face/" + rel, "x"), "python file outside"))

    def test_size_cap_refused(self):
        def mutate(tmp, root):
            big = root / "jarvis/face/fonts/Big.ttf"
            big.touch()
            os.truncate(big, fp.SIZE_CAP + 1)  # sparse: nothing is written
        self.refused(mutate, "30 MB size cap")


def built(root, out="build/face_pack"):
    result = fp.plan(root, COMMIT)
    assert isinstance(result, fp.Plan), result
    target = fp.build(result, out)
    assert isinstance(target, Path), target
    return target.read_bytes()


def manifest_of(data):
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return json.loads(zf.read("manifest.json"))


class DeterminismTests(unittest.TestCase):
    def test_two_builds_are_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            first = built(root, "build/face_pack/a")
            second = built(root, "build/face_pack/b")
            again = built(root, "build/face_pack/a")
        self.assertEqual(first, second)
        self.assertEqual(first, again)

    def test_one_byte_change_moves_only_that_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            before = built(root)
            write(root, "jarvis/face/qml/A.qml", "Item {]\n")
            after = built(root)
        self.assertNotEqual(hashlib.sha256(before).digest(), hashlib.sha256(after).digest())
        old = {f["path"]: f for f in manifest_of(before)["files"]}
        new = {f["path"]: f for f in manifest_of(after)["files"]}
        self.assertEqual(old.keys(), new.keys())
        changed = [p for p in old if old[p] != new[p]]
        self.assertEqual(changed, ["jarvis/face/qml/A.qml"])
        self.assertEqual(new[changed[0]]["sha256"], hashlib.sha256(b"Item {]\n").hexdigest())

    def test_entries_have_fixed_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = built(make_repo(tmp))
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
        self.assertEqual([i.filename for i in infos], sorted(i.filename for i in infos))
        for info in infos:
            self.assertEqual(info.date_time, fp.ZIP_DATE)
            self.assertEqual(info.compress_type, zipfile.ZIP_DEFLATED)
            self.assertEqual(info.external_attr, 0o100644 << 16)


class ZipEntryTests(unittest.TestCase):
    def test_entries_match_the_allow_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = built(make_repo(tmp))
        allowed = sorted([*PACKED, *fp.STUBS, "manifest.json"])
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
            self.assertEqual(names, allowed)
            for name in names:
                self.assertFalse(name.startswith(("/", "\\")) or ":" in name or "\\" in name, name)
                self.assertNotIn("..", name.split("/"), name)
            for stub in fp.STUBS:
                self.assertEqual(zf.read(stub), b"", stub)
            for rel in PACKED:
                want = BASE_FILES[rel]
                self.assertEqual(zf.read(rel), want if isinstance(want, bytes) else want.encode())
            manifest = json.loads(zf.read("manifest.json"))
        self.assertEqual(manifest["v"], 1)
        self.assertEqual(manifest["commit"], COMMIT)
        self.assertEqual([f["path"] for f in manifest["files"]], sorted([*PACKED, *fp.STUBS]))
        self.assertEqual(manifest["missing"], WANT_MISSING)
        self.assertEqual(manifest["optional"], [])
        self.assertNotIn(b"SECRET", data)
        self.assertNotIn(b"TOKEN", data)


def snapshot(base):
    return sorted(str(p) for p in Path(base).rglob("*"))


class CliTests(unittest.TestCase):
    def run_main(self, argv, root):
        with narrow_stdout() as stream:
            code = fp.main(argv, root=root)
            stream.flush()
        return code, stream.buffer.getvalue().decode("cp1252").strip()

    def test_ok_prints_the_zip_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            for out in ("build/face_pack", str(root / "build" / "face_pack" / "x")):
                code, text = self.run_main(["--commit", COMMIT, "--out", out], root)
                self.assertEqual(code, 0, text)
                self.assertEqual(Path(text).name, f"face_pack_{COMMIT[:12]}.zip")
                self.assertTrue(Path(text).is_file(), text)

    def assert_refused(self, argv):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            before = snapshot(tmp)
            code, text = self.run_main(argv, root)
            self.assertEqual(code, 2, text)
            self.assertEqual(snapshot(tmp), before)

    def test_hostile_out_refused(self):
        each(self, HOSTILE_PATH_PARTS, lambda part: self.assert_refused(
            ["--commit", COMMIT, "--out", part]))

    def test_bad_out_under_base_refused(self):
        cases = ("build/face_pack/x:stream", "build/face_pack/x::$DATA", "build/face_pack/CON",
                 "build/face_pack/nul.txt", "build/face_pack/COM\u00b9", "build/face_pack/a.",
                 "build/face_pack/a ", "build/face_pack/../x", "build/face_pack/../../x",
                 "build", "build/face_packx", "\\\\host\\share\\build\\face_pack",
                 "\\\\?\\C:\\build\\face_pack", "\\\\.\\C:\\build\\face_pack",
                 "//localhost/C$/build/face_pack", "C:build/face_pack", "", "a\x00b")
        each(self, cases, lambda out: self.assert_refused(["--commit", COMMIT, "--out", out]))

    def test_unc_form_of_the_real_base_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            base = (root / "build" / "face_pack").resolve()
            for out in ("\\\\?\\" + str(base), "\\\\localhost\\" + str(base).replace(":", "$", 1)):
                with self.subTest(out=out):
                    code, _ = self.run_main(["--commit", COMMIT, "--out", out], root)
                    self.assertEqual(code, 2)
                    self.assertFalse((root / "build").exists())

    def test_bad_commit_exit_2(self):
        cases = (["--commit", "A" * 40], ["--commit", "a" * 39], ["--commit", "a" * 41],
                 ["--commit", "z" * 40], ["--commit", COMMIT[:12]], [])
        each(self, cases, lambda argv: self.assert_refused([*argv, "--out", "build/face_pack"]))

    def test_missing_out_exit_2(self):
        self.assert_refused(["--commit", COMMIT])


BANNED_IMPORTS = {"subprocess", "socket", "http", "urllib", "ssl", "requests", "asyncio",
                  "ftplib", "smtplib", "multiprocessing", "tempfile", "ctypes", "_winapi"}


def imported(path):
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return tree, names


class StaticTests(unittest.TestCase):
    def test_builder_has_no_process_network_or_env(self):
        src = REPO / "dev" / "face_pack" / "build.py"
        tree, names = imported(src)
        self.assertFalse({n.split(".")[0] for n in names} & BANNED_IMPORTS, names)
        self.assertFalse(any("project_folders" in n or n.startswith("jarvis") for n in names), names)
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        calls = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        self.assertFalse({"environ", "getenv", "putenv", "system", "popen", "startfile"} & (attrs | calls))
        text = src.read_text(encoding="utf-8")
        self.assertNotIn("def heartbeat", text)
        self.assertNotIn("subprocess", text)

    def test_tests_use_no_process_or_network(self):
        _, names = imported(__file__)
        self.assertFalse({n.split(".")[0] for n in names} & (BANNED_IMPORTS - {"tempfile", "_winapi"}), names)


DICTATION = ("mic", "mic_qt", "talk_flow", "dict_bind", "hotkey", "hotkey_msg", "hotkey_bind",
             "draft_insert", "draft_split", "dictate3")


class MultimediaTests(unittest.TestCase):
    """FACEPACKMM1: dictation modules are packed; a missing QtMultimedia warns and the pack is still built."""

    def test_dictation_modules_are_in_the_allow_list_and_packed(self):
        each(self, DICTATION, lambda name: self.assertIn(name, fp.CLIENT_MODULES))
        with tempfile.TemporaryDirectory() as tmp:
            result = fp.plan(make_repo(tmp, **{"jarvis__face__draft_split.py": "from dataclasses import dataclass\n"}),
                             COMMIT)
        self.assertIsInstance(result, fp.Plan, getattr(result, "reason", ""))
        self.assertIn("jarvis/face/draft_split.py", [rel for rel, _ in result.files])

    def run_main(self, modules):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            with mock.patch.dict(sys.modules, modules), contextlib.redirect_stderr(err),                     narrow_stdout() as stream:
                code = fp.main(["--commit", COMMIT, "--out", "build/face_pack"], root=root)
                stream.flush()
            out = stream.buffer.getvalue().decode("cp1252").strip()
            built = Path(out).is_file()
        return code, out, built, err.getvalue().strip()

    def test_missing_qtmultimedia_warns_in_turkish_exit_0_and_still_builds(self):
        code, out, built, warning = self.run_main({"PySide6": None, "PySide6.QtMultimedia": None})
        self.assertEqual(code, 0, out)
        self.assertEqual(Path(out).name, f"face_pack_{COMMIT[:12]}.zip")
        self.assertTrue(built, out)
        self.assertEqual(warning, "QtMultimedia yok: dikte kapalı, yazı çalışır")

    def test_present_qtmultimedia_prints_no_warning(self):
        pkg, mm = types.ModuleType("PySide6"), types.ModuleType("PySide6.QtMultimedia")
        pkg.QtMultimedia = mm
        modules = {"PySide6": pkg, "PySide6.QtMultimedia": mm}
        with mock.patch.dict(sys.modules, modules):
            self.assertEqual(fp.preflight(), ())
        code, out, built, warning = self.run_main(modules)
        self.assertEqual((code, warning), (0, ""))
        self.assertTrue(built, out)

    def test_dictation_module_importing_a_server_module_is_refused(self):
        cases = [(mod, src, target) for mod in ("draft_split", "mic_qt", "dict_bind", "hotkey_bind", "dictate3")
                 for src, target in (("from jarvis.face import local_service\n", "jarvis.face.local_service"),
                                     ("import jarvis.talk_core\n", "jarvis.talk_core"))]

        def check(case):
            mod, src, target = case
            with tempfile.TemporaryDirectory() as tmp:
                result = fp.plan(make_repo(tmp, **{f"jarvis__face__{mod}.py": src}), COMMIT)
            self.assertIsInstance(result, fp.Refusal)
            self.assertIn(target, result.reason)
        each(self, cases, check)

    def test_build_never_fetches_or_installs(self):
        src = REPO / "dev" / "face_pack" / "build.py"
        _, names = imported(src)
        self.assertFalse({n.split(".")[0] for n in names} & {"pip", "ensurepip", "venv", "urllib", "http"}, names)
        text = src.read_text(encoding="utf-8")
        self.assertNotIn("://", text)
        self.assertNotRegex(text, r"(?i)\bpip\d*\b|ensurepip|--index-url")


class SayTests(unittest.TestCase):
    """FACEPACKMM1FIX F2: the operator reads the real Turkish line; a narrow stream escapes, never crashes."""

    def said(self, encoding):
        stream = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict")
        fp._say(fp.MM_WARNING, stream)
        stream.flush()
        return stream.buffer.getvalue().decode(encoding).strip()

    def test_utf8_stream_gets_the_real_text(self):
        self.assertEqual(self.said("utf-8"), "QtMultimedia yok: dikte kapalı, yazı çalışır")

    def test_narrow_streams_escape_without_crashing(self):
        self.assertEqual(self.said("cp1252"), "QtMultimedia yok: dikte kapal\\u0131, yaz\\u0131 çal\\u0131\\u015f\\u0131r")
        self.assertEqual(self.said("ascii"), fp.MM_WARNING.encode("ascii", "backslashreplace").decode("ascii"))

    def test_a_stream_without_an_encoding_gets_the_real_text(self):
        stream = io.StringIO()
        fp._say(fp.MM_WARNING, stream)
        self.assertEqual(stream.getvalue().strip(), fp.MM_WARNING)


class WindowMultimediaTests(unittest.TestCase):
    """FACEPACKMM1FIX F1: where the window runs, a missing QtMultimedia turns dictation off; the window still starts."""

    def start(self, multimedia):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import jarvis.face.hotkey_bind as hotkey_bind
        from jarvis.face import shell, view
        import jarvis.run_registry as run_registry
        service = view.port.FakeService([])
        service.upload = lambda *a, **k: None          # a service that could take the recording
        face = view.FaceView(service, lambda: 0.0)
        win, app, err = mock.MagicMock(), mock.Mock(), io.StringIO()
        app.exec.return_value = 0
        choice = mock.Mock(mode="local", address="", service=service)   # local: no window lock file
        with mock.patch.dict(sys.modules, {"PySide6.QtMultimedia": multimedia}), \
                mock.patch.object(shell, "QApplication") as qt_app, \
                mock.patch.object(shell, "QQmlApplicationEngine"), \
                mock.patch.object(shell.connect, "choose", return_value=choice), \
                mock.patch.object(shell.connect.keystore, "default", return_value=None), \
                mock.patch.object(shell, "build", return_value=(win, face)), \
                mock.patch.object(hotkey_bind, "attach", return_value=None) as self.attach, \
                mock.patch.object(run_registry, "register", return_value=run_registry.Ok("")), \
                contextlib.redirect_stderr(err):   # WINCLOSE2: never the real build/run/shell.json
            qt_app.instance.return_value = app
            code = shell.main([])
        return code, win, face, err.getvalue()

    def test_missing_qtmultimedia_turns_talk_off_says_so_once_and_the_window_starts(self):
        code, win, face, err = self.start(None)
        self.assertEqual(code, 0)
        win.show.assert_called_once_with()
        self.assertIs(face.talkAvailable, False)
        self.assertEqual(err.count("QtMultimedia yok: dikte kapalı, yazı çalışır"), 1, err[:80])

    def test_a_broken_qtmultimedia_dll_turns_talk_off_and_the_window_starts(self):
        real = __import__

        def broken(name, *a, **k):
            if name == "PySide6.QtMultimedia":
                raise OSError("DLL load failed")
            return real(name, *a, **k)
        with mock.patch("builtins.__import__", broken):
            code, win, face, err = self.start(types.ModuleType("PySide6.QtMultimedia"))
        self.assertEqual(code, 0)
        win.show.assert_called_once_with()
        self.assertIs(face.talkAvailable, False)
        self.assertEqual(err.count("QtMultimedia yok: dikte kapalı, yazı çalışır"), 1, err[:80])

    def test_present_qtmultimedia_keeps_talk_on_and_is_quiet(self):
        code, win, face, err = self.start(types.ModuleType("PySide6.QtMultimedia"))
        self.assertEqual(code, 0)
        win.show.assert_called_once_with()
        self.assertIs(face.talkAvailable, True)
        self.assertNotIn("QtMultimedia", err)
