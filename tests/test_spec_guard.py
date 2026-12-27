"""SPECGUARD2: structured spec guard checker (scripts/spec_guard.py)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import shutil
import subprocess  # nosec B404 - local git init/update-index in temp roots only
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each, narrow_stdout

REPO = Path(__file__).resolve().parent.parent
FIX = REPO / "tests" / "fixtures" / "spec_guard"
_spec = importlib.util.spec_from_file_location("spec_guard_under_test", REPO / "scripts" / "spec_guard.py")
sg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sg)

# Guarded module names are built, never written whole (their own guards scan for them).
CARD = "talk_" + "card"
BF = "brain_" + "fs"
TH = "talk_" + "home"
IMPORTERS = ("talk_redact.importers", BF + ".users", CARD + ".name",
             "conv_request.importers", "engine_proc.importers", "outbox.importers")
D = sg.DECLARE
EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"

SYNTH = {
    sg.FACE_PORT_TEST: "from jarvis.face import port\n",
    sg.TALK_HOME_TEST: 'X = self.assertEqual(self._users(REPO / "jarvis"), ["talk_box_store.py", "talk_stt.py"])\n',
    sg.TOKENS_PY: ('TOKENS = {"size": {"ring": 72, "control_min": 44}, "color": {"base": "#000000"},'
                   ' "space": {str(n): n for n in (4, 8)}}\n'),
}


def decl(*names: str) -> str:
    return D + " " + (", ".join(names) if names else "yok") + "\n"


def owned_of(text: str) -> list[str]:
    line = next(x for x in text.splitlines() if x.startswith("OWNED:"))
    return [x.strip() for x in line[len("OWNED:"):].split(",")]


def fill(text: str) -> str:
    return text.replace("{card}", CARD).replace("{bf}", BF)


def redeclare(text: str, names) -> str:
    return "".join(decl(*names) if x.startswith(D) else x + "\n" for x in text.splitlines())


def declared_of(text: str) -> list[str]:
    line = next(x for x in text.splitlines() if x.startswith(D))
    return [x.strip() for x in line[len(D):].split(",")]


def with_files(owned: list[str], names) -> list[str]:
    have = {o.replace("(new)", "").strip().casefold() for o in owned}
    return owned + [f for n in names for f in sg.DICT[n][0] if f not in have]


def track(root: Path, rels: list[str]) -> None:
    """Make root a local git repo whose index ("main") lists rels; index entries only, no objects, no network."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    run = dict(cwd=root, env=env, check=True, capture_output=True)
    if not (root / ".git").exists():
        subprocess.run(["git", "init", "-q"], **run)  # nosec B603 B607
    info = "".join("100644 " + EMPTY_BLOB + "\t" + r.replace("\\", "/") + "\n" for r in rels)
    subprocess.run(["git", "update-index", "--add", "--index-info"], input=info.encode(), **run)  # nosec B603 B607


class Base(unittest.TestCase):
    def root(self, owned=(), overrides=None) -> Path:
        tmp = Path(tempfile.mkdtemp(prefix="specguard2-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        files: dict[str, object] = {}
        for tests, _ in sg.DICT.values():
            files.update({t: "x = 1\n" for t in tests})
        files.update(SYNTH)
        for o in owned:
            if isinstance(o, str) and not o.strip().endswith("(new)") and o.strip():
                files.setdefault(o.strip().replace("\\", "/"), "x = 1\n")
        files.update(overrides or {})
        for rel, body in files.items():
            if body is None:
                continue
            path = tmp / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(body, bytes):
                path.write_bytes(body)
            else:
                path.write_text(body, encoding="utf-8", newline="\n")
        track(tmp, [rel for rel, body in files.items() if body is not None])
        return tmp

    def run_check(self, spec: str, owned: list[str], overrides=None) -> sg.Verdict:
        return sg.check(spec, owned, self.root(owned, overrides))

    def refused(self, verdict, reason: str) -> None:
        self.assertFalse(verdict.ok, verdict)
        self.assertIn(reason, verdict.reasons)


class InputContractTests(Base):
    def test_spec_text_type(self):
        root = self.root()
        each(self, [v for v in HOSTILE_NUMBERS if not isinstance(v, str)] + [None, b"x", ["x"]],
             lambda v: self.assertEqual(sg.check(v, [], root), (False, ("bad_spec",))))

    def test_spec_text_hostile(self):
        root = self.root()

        def one(v):
            got = sg.check(v, [], root)
            self.assertFalse(got.ok)
            self.assertNotIn("internal_error", got.reasons)
        each(self, HOSTILE_TEXT, one)

    def test_spec_too_large_chars_and_bytes(self):
        root = self.root()
        self.assertEqual(sg.check("a" * (sg.MAX_PROMPT + 1), [], root).reasons, ("too_large",))
        self.assertEqual(sg.check("\u00e9" * (sg.MAX_PROMPT // 2 + 1), [], root).reasons, ("too_large",))
        self.assertTrue(sg.check(decl() + "a" * (sg.MAX_PROMPT - 40), [], root).ok)

    def test_owned_type(self):
        root = self.root()
        each(self, list(HOSTILE_NUMBERS) + ["a.py", {"a.py": 1}, None],
             lambda v: self.assertEqual(sg.check(decl(), v, root).reasons, ("bad_owned",)))

    def test_owned_bad_entries(self):
        root = self.root()
        cases = [["x.md (new)"] * 201, ["a" * 201], ["a\x00b"], [1], ["CON"], ["nul.txt"], ["x/COM1 (new)"],
                 ["a/../b"], ["a/./b"], ["a//b"], ["a/b."], ["a b"], ["/abs"], ["C:/x"]]
        each(self, cases, lambda v: self.assertEqual(sg.check(decl(), v, root).reasons, ("bad_owned",)))
        self.assertTrue(sg.check(decl(), ["x.md (new)"] * 200, root).ok)
        self.assertTrue(sg.check(decl(), ["", " "], root).ok)

    def test_owned_hostile(self):
        root = self.root()

        def one(v):
            got = sg.check(decl(), [v], root)
            self.assertFalse(got.ok)
            self.assertNotIn("internal_error", got.reasons)
        each(self, list(HOSTILE_PATH_PARTS) + list(HOSTILE_TEXT), one)

    def test_root(self):
        tmp = self.root()
        (tmp / "f.txt").write_text("x", encoding="utf-8")
        bad = list(HOSTILE_NUMBERS) + [None, "", "a\x00b", str(tmp / "nope"), str(tmp / "f.txt"),
                                       "\\\\server\\share", "//server/share"]
        each(self, bad, lambda v: self.assertEqual(sg.check(decl(), [], v).reasons, ("bad_root",)))
        each(self, HOSTILE_PATH_PARTS,
             lambda v: self.assertNotIn("internal_error", sg.check(decl(), [], v).reasons))
        self.assertTrue(sg.check(decl(), [], str(tmp)).ok)


class DeclarationTests(Base):
    def v(self, spec: str):
        return self.run_check(spec, [])

    def test_neg1_unknown_name(self):
        self.refused(self.v(decl("face_shell.alow")), "unknown_guard: 'face_shell.alow'")
        self.refused(self.v(decl("Tokens")), "unknown_guard: 'Tokens'")

    def test_neg2_missing_line(self):
        self.assertEqual(self.v("SPEC (X): no machine line\n").reasons, ("no_declaration",))
        self.assertEqual(self.v("  " + decl()).reasons, ("no_declaration",))
        self.assertEqual(self.v("DOKUNULAN KORUMALAR yok\n").reasons, ("no_declaration",))

    def test_two_lines(self):
        self.assertEqual(self.v(decl() + decl()).reasons, ("two_declarations",))

    def test_yok_with_names(self):
        self.assertEqual(self.v(decl("yok", "tokens")).reasons, ("yok_with_names",))

    def test_bad_declaration(self):
        self.assertEqual(self.v(D + "\n").reasons, ("bad_declaration",))
        self.assertEqual(self.v(D + " tokens,,durations\n").reasons, ("bad_declaration",))
        self.assertEqual(self.v(decl(*["tokens"] * 65)).reasons, ("bad_declaration",))

    def test_token_lines(self):
        self.assertEqual(self.v(decl() + "TOKEN: color.base\nTOKEN: space.4\n").reasons, ("two_token_lines",))
        self.assertEqual(self.v(decl() + "TOKEN: Color.base\n").reasons, ("bad_token: 'Color.base'",))
        self.assertEqual(self.v(decl() + "TOKEN: " + ", ".join(["color.base"] * 65) + "\n").reasons,
                         ("bad_token: too many",))
        self.assertTrue(self.v(decl() + "TOKEN: color.base, space.4\n").ok)


class CheckTests(Base):
    def test_neg3_test_file_not_owned(self):
        got = self.run_check(decl("port.commands"), ["jarvis/face/port.py"])
        self.refused(got, "guard_file_not_owned: tests/test_face_port.py")

    def test_two_test_files_both_required(self):
        got = self.run_check(decl("telegram.nowhere"), ["jarvis/talk_tgx.py (new)", "tests/test_telegram_client.py"])
        self.refused(got, "guard_file_not_owned: tests/test_talk_tg_media_work.py")
        self.assertNotIn("guard_file_not_owned: tests/test_telegram_client.py", got.reasons)

    def test_neg4_owned_missing(self):
        owned = ["jarvis/face/new_mod.py"]
        self.refused(self.run_check(decl(), owned, {"jarvis/face/new_mod.py": None}),
                     "owned_missing: jarvis/face/new_mod.py")

    def test_neg5_yok_with_new_face_module(self):
        self.refused(self.run_check(decl(), ["jarvis/face/x.py (new)"]), "guard_missing: face_shell.allow")

    def test_neg6_unknown_token(self):
        got = self.run_check(decl() + "TOKEN: color.nope\n", ["docs/x.md (new)"])
        self.assertEqual(got.reasons, ("unknown_token: color.nope",))

    def test_tokens_py_owned_skips_token_check(self):
        got = self.run_check(decl("tokens") + "TOKEN: color.nope\n", [sg.TOKENS_PY, "tests/test_face_tokens.py"],
                             {sg.TOKENS_PY: "x = 1\n"})
        self.assertFalse([r for r in got.reasons if r.startswith(("unknown_token", "reader_failed"))], got)

    def test_space_alias(self):
        self.assertTrue(self.run_check(decl() + "TOKEN: space.space_8, space.4\n", []).ok)
        self.assertEqual(self.run_check(decl() + "TOKEN: space.space_12\n", []).reasons,
                         ("unknown_token: space.space_12",))

    def test_guard_extra(self):
        got = self.run_check(decl("tokens"), ["docs/x.md (new)", "tests/test_face_tokens.py"])
        self.assertEqual(got.reasons, ("guard_extra: tokens",))

    def test_every_dictionary_glob(self):
        for name, (_, globs) in sg.DICT.items():
            if not globs:
                continue
            sample = globs[0].replace("**/", "").replace("*", "x")
            with self.subTest(name=name, sample=sample):
                self.refused(self.run_check(decl(), [sample + " (new)"]), "guard_missing: " + name)

    def test_protected_paths(self):
        for p in ("data/x.db (new)", "a/.jarvis/k (new)", ".env.local (new)", "uv.lock", "Data/y (new)"):
            with self.subTest(p=p):
                got = self.run_check(decl("protected_paths"), [p])
                self.refused(got, "protected_path: " + p.replace(" (new)", ""))
        self.assertTrue(self.run_check(decl("protected_paths"), ["docs/x.md (new)"]).ok)
        self.assertTrue(self.run_check(decl(), ["docs/data/x.md (new)"]).ok)

    def test_face_port_exempt_by_import(self):
        for src in ("from jarvis.face import port\n", "from . import port\n", "import jarvis.face.port as p\n",
                    "from jarvis.face.port import COMMANDS\n"):
            with self.subTest(src=src):
                got = self.run_check(decl(), ["jarvis/face/foo.py"], {"jarvis/face/foo.py": src})
                self.refused(got, "guard_missing: face_port.exempt")
        got = self.run_check(decl(), ["jarvis/face/port.py"], {"jarvis/face/port.py": "from . import port\n"})
        self.assertNotIn("guard_missing: face_port.exempt", got.reasons)

    def test_face_port_exempt_by_table(self):
        table = 'EXEMPT = frozenset({REPO / "jarvis" / "face" / "app.py", "jarvis/face/qml/A.qml"})\n'
        for p in ("jarvis/face/app.py", "jarvis/face/qml/A.qml"):
            with self.subTest(p=p):
                got = self.run_check(decl(), [p], {sg.FACE_PORT_TEST: table})
                self.refused(got, "guard_missing: face_port.exempt")

    def test_talk_home_consumers(self):
        got = self.run_check(decl(), ["jarvis/foo.py"], {"jarvis/foo.py": "from jarvis import " + TH + "\n"})
        self.refused(got, "guard_missing: " + TH + ".consumers")
        self.refused(self.run_check(decl(), ["jarvis/talk_stt.py"]), "guard_missing: " + TH + ".consumers")
        self.assertNotIn("guard_missing: " + TH + ".consumers", self.run_check(decl(), ["jarvis/zz.py"]).reasons)

    def test_backlog_writers(self):
        self.refused(self.run_check(decl(), ["build/conveyor/backlog.json (new)"]), "guard_missing: backlog.crlf")
        got = self.run_check(decl(), ["scripts/w.py"], {"scripts/w.py": 'P = "build/conveyor/backlog.json"\n'})
        self.refused(got, "guard_missing: backlog.crlf")
        self.assertTrue(self.run_check(decl(), ["scripts/w.py"]).ok)

    def test_new_marker_on_existing_path(self):
        w = {"scripts/w.py": 'P = "build/conveyor/backlog.json"\n'}
        self.refused(self.run_check(decl(), ["scripts/w.py (new)"], w), "owned_new_exists: scripts/w.py")
        self.refused(self.run_check(decl("backlog.crlf"), ["scripts/w.py (new)"], w), "owned_new_exists: scripts/w.py")
        face = {"jarvis/face/old.py": "from jarvis.face import port\n"}
        self.refused(self.run_check(decl(), ["jarvis/face/old.py (new)"], face), "owned_new_exists: jarvis/face/old.py")
        self.refused(self.run_check(decl(), ["jarvis/talk_stt.py (new)"], {"jarvis/talk_stt.py": "x = 1\n"}),
                     "owned_new_exists: jarvis/talk_stt.py")
        root = self.root()
        (root / "docs" / "d.md").mkdir(parents=True)
        self.assertIn("owned_new_exists: docs/d.md", sg.check(decl(), ["docs/d.md (new)"], root).reasons)
        self.assertTrue(sg.check(decl(), ["docs/fresh.md (new)"], root).ok)

    def test_owned_directory_refused(self):
        # CLREV-SPECGUARD2FIXR F1: a directory entry matched no guard glob and passed with "yok"
        root = self.root(overrides={"jarvis/face/port.py": "x = 1\n", "jarvis/face/qml/A.qml": "x\n",
                                    "scripts/w.py": "x = 1\n", "pkg.py/m.py": "x = 1\n"})
        cases = {"jarvis/face": "jarvis/face", "jarvis/face/": "jarvis/face", "jarvis": "jarvis",
                 "scripts": "scripts", "jarvis/face/qml": "jarvis/face/qml", "jarvis\\face\\": "jarvis/face",
                 "jarvis/face (new)": "jarvis/face", "jarvis/face/ (new)": "jarvis/face",
                 "newdir/ (new)": "newdir", "docs/new/ (new)": "docs/new", "pkg.py": "pkg.py", "pkg.py/": "pkg.py"}
        for entry, name in cases.items():
            with self.subTest(entry=entry):
                self.refused(sg.check(decl(), [entry], root), "owned_directory: " + name)
                self.refused(sg.check(decl(), ["docs/x.md (new)", entry], root), "owned_directory: " + name)
        self.assertFalse(sg.check(decl(), ["JARVIS/FACE"], root).ok)
        self.assertEqual(sg.check(decl(), ["jarvis/face", "jarvis/face/"], root).reasons.count(
            "owned_directory: jarvis/face"), 1)
        self.assertTrue(sg.check(decl(), ["docs/fresh.md (new)"], root).ok)
        self.assertNotIn("owned_directory: jarvis/face/port.py",
                         sg.check(decl(), ["jarvis/face/port.py"], root).reasons)

    def test_new_extensionless_refused(self):
        # CLREV-SPECGUARD2FIX2 F1: a missing extensionless "(new)" entry owns everything below it by prefix
        root = self.root(overrides={"jarvis/face/port.py": "x = 1\n", "LICENSE": "x\n"})
        cases = {"jarvis/face/newpkg (new)": "jarvis/face/newpkg", "jarvis/newpkg (new)": "jarvis/newpkg",
                 "tests/test_tuicrash (new)": "tests/test_tuicrash",
                 "dev/n6/acceptance/SHA256SUMS (new)": "dev/n6/acceptance/SHA256SUMS",
                 "jarvis\\face\\newpkg (new)": "jarvis/face/newpkg", "  Jarvis/Face/NewPkg   (new) ": "Jarvis/Face/NewPkg",
                 "newtop (new)": "newtop", ".github (new)": ".github", "docs/.hidden (new)": "docs/.hidden"}
        for entry, name in cases.items():
            with self.subTest(entry=entry):
                self.refused(sg.check(decl(), [entry], root), "owned_extension: " + name)
                self.refused(sg.check(decl(), ["docs/x.md (new)", entry], root), "owned_extension: " + name)
        self.refused(sg.check(decl(), ["jarvis/face/newpkg.py (new)"], root), "guard_missing: face_shell.allow")
        self.assertNotIn("owned_directory: jarvis/face/newpkg.py",
                         sg.check(decl(), ["jarvis/face/newpkg.py (new)"], root).reasons)
        self.assertTrue(sg.check(decl(), ["LICENSE"], root).ok)
        self.assertTrue(sg.check(decl(), ["docs/fresh.md (new)"], root).ok)

    def test_owned_link_refused(self):
        # SPECGUARD2FIX2 F2 probe: a link inside the root named jarvis/face/port.py by an unguarded path and passed
        root = self.root(overrides={"jarvis/face/port.py": "x = 1\n"})
        cases = ["lnk/port.py", "lnk/new.py (new)", "lnk"]
        try:
            os.symlink(root / "jarvis" / "face", root / "lnk", target_is_directory=True)
            os.symlink(root / "jarvis" / "face" / "port.py", root / "flink.py")
            cases.append("flink.py")
        except OSError:  # no symlink privilege on Windows: a junction needs none (directories only)
            import _winapi
            _winapi.CreateJunction(str(root / "jarvis" / "face"), str(root / "lnk"))
        for entry in cases:
            with self.subTest(entry=entry):
                self.refused(sg.check(decl(), [entry], root), "owned_link: " + entry.removesuffix(" (new)"))
        self.assertTrue(sg.check(decl(), ["docs/fresh.md (new)"], root).ok)
        self.assertNotIn("owned_link: JARVIS/FACE", sg.check(decl(), ["JARVIS/FACE"], root).reasons)

    def test_case_folding(self):
        self.refused(self.run_check(decl(), ["Jarvis/Face/Port.py"]), "guard_missing: port.commands")
        got = self.run_check(decl("tokens"), ["jarvis/face/qml/X.qml (new)", "TESTS/test_face_tokens.py"])
        self.assertTrue(got.ok, got)


class OwnedShapeTests(Base):
    """K62: an owned entry is an exact file on main, or a "(new)" listed-extension file under folders."""

    def shape(self, verdict) -> list[str]:
        return [r for r in verdict.reasons if r.startswith("owned_")]

    def setUp(self):
        self.r = self.root(overrides={"jarvis/face/port.py": "x = 1\n", "scripts/conveyor.py": "x = 1\n",
                                      "uv.lock": "x\n", "jarvis/brain_tools.py": "x = 1\n", "LICENSE": "x\n",
                                      "jarvis/face/qml/A.qml": "x\n"})
        (self.r / "jarvis" / "face" / "newmod").write_text("x\n", encoding="utf-8")  # on disk, not on main
        (self.r / "docs").mkdir(exist_ok=True)
        (self.r / "docs" / "loose.txt").write_text("x\n", encoding="utf-8")

    def test_rule1_new_extension_not_listed(self):
        for e in ("jarvis/face/newpkg.d", "jarvis/face/pkg.v2", "jarvis/face/pkg.d/x.p", "jarvis/face/port.p",
                  "jarvis/face/newmod.p", "jarvis/brain_tools.p", "jarvis/talk_tg_x.p", "scripts/conveyor.p",
                  "uv.l", "jarvis/face/qml/x.qm", "docs/x.pyc", "docs/x.py.bak", "docs/x.Md5"):
            with self.subTest(e=e):
                self.refused(sg.check(decl(), [e + " (new)"], self.r), "owned_extension: " + e)
                self.refused(sg.check(decl(), ["docs/ok.md (new)", e + " (new)"], self.r), "owned_extension: " + e)

    def test_rule1_existing_entry_must_be_tracked_file(self):
        for e in ("jarvis/face/newmod", "scripts/conveyor.p", "uv.l", "jarvis/face/port", "docs/loose.txt"):
            with self.subTest(e=e):
                self.refused(sg.check(decl(), [e], self.r), "owned_missing: " + e)

    def test_rule1_positives(self):
        for e in ("LICENSE", "uv.lock", "scripts/conveyor.py", "Scripts/Conveyor.PY", "jarvis/brain_tools.py"):
            with self.subTest(e=e):
                self.assertEqual(self.shape(sg.check(decl(), [e], self.r)), [])
        for ext in sg.NEW_EXTENSIONS + (".MD",):
            with self.subTest(ext=ext):
                self.assertEqual(self.shape(sg.check(decl(), ["docs/n" + ext + " (new)"], self.r)), [])

    def test_rule2_new_parents(self):
        for e in ("dev/engines/fake_worker.py", "jarvis/face/newmod.py", "a/b/c/d.md", "jarvis/face/qml/new/X.qml"):
            with self.subTest(e=e):
                self.assertEqual(self.shape(sg.check(decl(), [e + " (new)"], self.r)), [])
        for e in ("jarvis/face/port.py/x.py", "Jarvis/Face/Port.py/sub/x.py", "uv.lock/x.md", "LICENSE/x.md",
                  "docs/loose.txt/x.md", "jarvis/face/newmod/x.py"):
            with self.subTest(e=e):
                self.refused(sg.check(decl(), [e + " (new)"], self.r), "owned_parent: " + e)

    def test_new_entry_on_main_but_not_on_disk(self):
        (self.r / "scripts" / "conveyor.py").unlink()
        self.refused(sg.check(decl(), ["scripts/conveyor.py (new)"], self.r), "owned_new_exists: scripts/conveyor.py")
        self.refused(sg.check(decl(), ["Scripts/Conveyor.py (new)"], self.r), "owned_new_exists: Scripts/Conveyor.py")

    def test_tracked_directory_not_on_disk(self):
        shutil.rmtree(self.r / "jarvis" / "face" / "qml")
        self.refused(sg.check(decl(), ["jarvis/face/qml"], self.r), "owned_directory: jarvis/face/qml")

    def test_reader_fails_closed(self):
        with mock.patch.object(sg.subprocess, "Popen", side_effect=OSError("no git")):
            self.refused(sg.check(decl(), ["docs/x.md (new)"], self.r), "reader_failed: git ls-files")
        with mock.patch.object(sg, "MAX_LS", 1):
            self.refused(sg.check(decl(), ["docs/x.md (new)"], self.r), "reader_failed: git ls-files")
        bad = Path(tempfile.mkdtemp(prefix="specguard2-"))
        self.addCleanup(shutil.rmtree, bad, ignore_errors=True)
        (bad / ".git").write_text("gitdir: missing\n", encoding="utf-8")  # git exits non-zero, never walks up
        self.refused(sg.check(decl(), ["docs/x.md (new)"], bad), "reader_failed: git ls-files")
        self.assertTrue(sg.check(decl(), [], bad).ok)


class ReaderFailureTests(Base):
    FACE = ["jarvis/face/qml/X.qml (new)"]

    def fails(self, spec, owned, overrides, reason):
        self.refused(self.run_check(spec, owned, overrides), "reader_failed: " + reason)

    def test_face_port_reader(self):
        for body in (None, "def (\n", "x = 1\n", "EXEMPT = {foo()}\n", b"\xff\xfe"):
            with self.subTest(body=body):
                self.fails(decl("tokens"), self.FACE, {sg.FACE_PORT_TEST: body}, sg.FACE_PORT_TEST)

    def test_talk_home_reader(self):
        line = 'self.assertEqual(self._users(REPO / "jarvis"), {})\n'
        for body in (None, "x = 1\n", 'self._users(REPO / "jarvis"), []\n', "def (\n", line.format("[]"),
                     line.format("[name]"), line.format('["a.py", 1]'), line.format('["a.py"]') + line.format('["b.py"]'),
                     '# _users(REPO / "jarvis"), ["talk_stt.py"]\n', 'S = \'_users(REPO / "jarvis"), ["a.py"]\'\n',
                     'self.assertEqual(self._users(REPO / "other"), ["a.py"])\n'):
            with self.subTest(body=body):
                self.fails(decl("tokens"), self.FACE, {sg.TALK_HOME_TEST: body}, sg.TALK_HOME_TEST)

    def test_talk_home_reader_ignores_comments(self):
        body = '# self.assertEqual(self._users(REPO / "jarvis"), ["other.py"])\n' + SYNTH[sg.TALK_HOME_TEST]
        self.assertEqual(sg._th_users(body), {"talk_box_store.py", "talk_stt.py"})
        same = SYNTH[sg.TALK_HOME_TEST] * 2
        self.assertEqual(sg._th_users(same), {"talk_box_store.py", "talk_stt.py"})

    def test_tokens_reader(self):
        for body in (None, "def (\n", "x = 1\n", "TOKENS = {**A}\n", 'TOKENS = {"c": {**A}}\n',
                     'TOKENS = {"s": {str(n): n for n in (4,) if n}}\n'):
            with self.subTest(body=body):
                self.fails(decl() + "TOKEN: color.base\n", [], {sg.TOKENS_PY: body}, sg.TOKENS_PY)

    def test_owned_source_reader(self):
        for body in ("def (\n", b"\xff\xfe"):
            with self.subTest(body=body):
                self.fails(decl(), ["scripts/x.py"], {"scripts/x.py": body}, "scripts/x.py")

    def test_oversize_guard_file(self):
        root = self.root(self.FACE)
        os.truncate(root / sg.FACE_PORT_TEST, sg.MAX_GUARD + 1)
        self.refused(sg.check(decl("tokens"), self.FACE, root), "reader_failed: " + sg.FACE_PORT_TEST)


class ChildEnvTests(unittest.TestCase):
    """READERKEY2: the environment `git ls-files` gets; made-up values, no real one is read."""

    SECRETS = tuple(form(f"JARVIS_{mid}{end}") for end in ("KEY", "TOKEN", "SECRET", "PASSWORD")
                    for mid in ("", "X_") for form in (str.upper, str.lower, str.title))
    KEPT = ("PATH", "Path", "SystemRoot", "HOME", "UserProfile", "TEMP", "XDG_CONFIG_HOME")
    # PK4SEC1: the conveyor's rule lets these through, the short list of this child does not
    DROPPED = ("JARVIS_HOME", "jarvis_mode", "JARVIS_KEY_FILE", "JARVIS_TOKENS_MAX", "JARVISKEY",
               "MY_JARVIS_KEY", "OTHER_TOKEN")

    def child_env(self, environ: dict[str, str]) -> dict[str, str]:
        with mock.patch.object(sg.os, "environ", environ), \
                mock.patch.object(sg.subprocess, "Popen", side_effect=OSError) as popen:
            self.assertIsNone(sg._tracked(REPO))
        popen.assert_called_once()
        return popen.call_args.kwargs["env"]

    def test_child_git_gets_no_api_key(self):
        keys = ("ANTHROPIC_API_KEY", "openai_api_key", "GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "DB_PASSWORD",
                "DATABASE_URL", "SSH_AUTH_SOCK", "git_dir", "PATH_KEY", "")
        for key in keys:
            with self.subTest(key=key):
                self.assertEqual(self.child_env({key: "v", "Path": "p"}), {"Path": "p"})

    def test_neg_the_child_of_tracked_carries_no_jarvis_secret(self):
        got = self.child_env(dict.fromkeys((*self.SECRETS, *self.KEPT, *self.DROPPED, "GIT_DIR"), "v"))
        self.assertEqual(sorted(got), sorted(self.KEPT))

    def test_the_rule_is_the_one_of_the_conveyor(self):
        name = "conveyor_for_spec_guard_test"
        spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / "conveyor.py")
        conveyor = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {name: conveyor}), mock.patch.object(sys, "path", list(sys.path)):
            spec.loader.exec_module(conveyor)
        self.assertEqual(sg.SECRET_ENDS, conveyor.SECRET_ENDS)
        environ = dict.fromkeys((*self.SECRETS, *self.KEPT, *self.DROPPED), "v")
        with mock.patch.object(conveyor.os, "environ", environ):
            want = conveyor.child_env()
        self.assertEqual(sorted(want), sorted((*self.KEPT, *self.DROPPED)))
        self.assertEqual(self.child_env(environ), {k: v for k, v in want.items() if k not in self.DROPPED})


class FailClosedEdgeTests(Base):
    """SPECGUARDPOL1: four edge cases that used to pass silently now refuse."""

    def test_bare_new_marker_refused(self):  # F5
        root = self.root()
        cases = [["(new)"], [" (new) "], ["(new)", "docs/x.md (new)"], ["docs/x.md (new)", "  (new)"]]
        each(self, cases, lambda v: self.assertEqual(sg.check(decl(), v, root).reasons, ("bad_owned",)))
        self.assertTrue(sg.check(decl(), ["", "docs/n.md (new)"], root).ok)  # blank comma field stays skipped

    def test_protected_py_never_opened(self):  # F7
        owned = ["data/x.py", "scripts/y.py"]
        root = self.root(owned, {"data/x.py": "import os\n", "scripts/y.py": "import os\n"})
        real, seen = Path.open, []

        def spy(path, *a, **k):
            seen.append(Path(path).resolve())
            return real(path, *a, **k)
        with mock.patch.object(Path, "open", spy):
            got = sg.check(decl("protected_paths"), owned, root)
        self.refused(got, "protected_path: data/x.py")
        self.assertNotIn((root / "data" / "x.py").resolve(), seen)
        self.assertIn((root / "scripts" / "y.py").resolve(), seen)  # the spy does see owned sources

    def test_ls_files_deadline_kills_and_reaps(self):  # F11
        root, procs, real = self.root(), [], subprocess.Popen

        def hang(argv, **kw):
            procs.append(real([sys.executable, "-c", "import time; time.sleep(30)"], **kw))  # nosec B603
            return procs[-1]
        with mock.patch.object(sg, "LS_TIMEOUT", 0.5), mock.patch.object(sg.subprocess, "Popen", side_effect=hang):
            got = sg.check(decl(), ["docs/x.md (new)"], root)
        self.refused(got, "reader_failed: git ls-files")
        self.assertEqual(len(procs), 1)
        self.assertIsNotNone(procs[0].poll())  # killed and reaped, not left running

    def test_tokens_unpack_refused_whole(self):  # F12
        token = decl() + "TOKEN: color.base\n"
        for body in ('TOKENS = {"color": {"base": "#000"}, **X}\n', 'TOKENS = {"color": {"base": "#000"}, K: {"a": 1}}\n'):
            with self.subTest(body=body):
                self.assertEqual(sg._token_groups(body), {})
                self.refused(self.run_check(token, [], {sg.TOKENS_PY: body}), "reader_failed: " + sg.TOKENS_PY)


class FixtureTests(Base):
    STOPS = {
        "JOBCARD1": ("talk_redact.importers", None, {}),
        "BRAINVIEWSRV1B": (BF + ".users", None, {}),
        "FACEATTCHIP1": ("tokens", "TOKEN: size.control_min, space.4", {}),
        "KONTROLLISTE1": ("backlog.crlf", None, {"scripts/conveyor.py": 'BACKLOG = "build/conveyor/backlog.json"\n'}),
    }

    def test_acceptance1_stop_cases(self):
        for lane, (missing, token_fix, over) in self.STOPS.items():
            with self.subTest(lane=lane):
                text = fill((FIX / ("stop_" + lane + ".md")).read_text(encoding="utf-8"))
                owned = owned_of(text)
                got = self.run_check(text, owned, over)
                self.assertFalse(got.ok)
                self.assertEqual([r for r in got.reasons if r.startswith("guard_")][:1], ["guard_missing: " + missing])
                self.assertEqual([r for r in got.reasons if r.startswith("guard_missing")], ["guard_missing: " + missing])
                if token_fix:
                    self.assertIn("unknown_token: size.control", got.reasons)
                    self.assertIn("unknown_token: space.3", got.reasons)
                names = declared_of(text) + [missing]
                fixed = redeclare(text, names)
                if token_fix:
                    fixed = "".join(token_fix + "\n" if x.startswith("TOKEN:") else x + "\n" for x in fixed.splitlines())
                fixed_owned = with_files(owned, names)
                good = self.run_check(fixed, fixed_owned, over)
                self.assertTrue(good.ok, good)

    def test_acceptance2_clean_specs(self):
        text = fill((FIX / "clean_specs.md").read_text(encoding="utf-8"))
        sections = [s for s in text.split("=== ") if s.strip()]
        self.assertEqual(len(sections), 4)
        for section in sections:
            with self.subTest(section=section.splitlines()[0]):
                got = self.run_check(section, owned_of(section))
                self.assertTrue(got.ok, got)


class RedosTests(Base):
    def test_acceptance3_adversarial_megabyte(self):
        root = self.root()
        n = sg.MAX_PROMPT
        specs = [
            D + " " + "a," * ((n - 30) // 2),
            D + " " + "a" * (n - 30),
            D + " " + "a." * ((n - 30) // 2),
            "TOKEN: " + "a." * ((n - 30) // 2),
            "TOKEN: " + "a" * (n - 30) + ".",
            "TOKEN: " + "a_" * ((n - 30) // 2) + "!",
            (D[:-1] + "\n") * (n // len(D)),
            "\n" * n,
            "x" * n,
            ("DOKUNULAN KORUMALAR: tokens, " * (n // 40))[:n],
        ]
        for i, spec in enumerate(specs):
            with self.subTest(i=i):
                self.assertLessEqual(len(spec.encode("utf-8")), n)
                start = time.perf_counter()
                got = sg.check(spec, ["jarvis/face/x.py (new)"], root)
                self.assertLess(time.perf_counter() - start, 2.0)
                self.assertFalse(got.ok)
                self.assertNotIn("internal_error", got.reasons)

    def test_talk_home_reader_megabyte(self):
        n = 1 << 20
        needle = '_users(REPO / "jarvis"), ['
        valid = SYNTH[sg.TALK_HOME_TEST]
        bodies = [needle * (n // len(needle)), (needle + '"a.py"') * (n // (len(needle) + 6)),
                  valid * (n // len(valid))]
        for i, body in enumerate(bodies):
            with self.subTest(i=i):
                self.assertGreater(len(body), n - 100)
                root = self.root(overrides={sg.TALK_HOME_TEST: body})
                start = time.perf_counter()
                got = sg.check(decl(), ["jarvis/talk_stt.py"], root)
                self.assertLess(time.perf_counter() - start, 2.0)
                want = "guard_missing: " + TH + ".consumers" if i == 2 else "reader_failed: " + sg.TALK_HOME_TEST
                self.assertIn(want, got.reasons)


class RealRepoTests(Base):
    def test_main_tables_readable(self):
        self.assertIsNotNone(sg._port_exempt(sg._read(REPO, sg.FACE_PORT_TEST)))
        self.assertIsNotNone(sg._th_users(sg._read(REPO, sg.TALK_HOME_TEST)))
        groups = sg._token_groups(sg._read(REPO, sg.TOKENS_PY))
        self.assertIn("control_min", groups["size"])
        self.assertTrue(sg._token_known(groups, "space", "4"))
        self.assertTrue(sg.check(decl() + "TOKEN: space.space_4\n", ["docs/x.md (new)"], REPO).ok)

    def test_every_guard_test_path_is_tracked(self):
        # SPECGUARD4: a guard naming a missing test file asks every spec to own it, which no spec can satisfy
        tracked = sg._tracked(REPO)
        self.assertIsNotNone(tracked)
        for name, (tests, _) in sg.DICT.items():
            for path in tests:
                with self.subTest(guard=name, path=path):
                    self.assertIn(path.casefold(), tracked)

    def test_shard_slice_needs_no_test_file(self):
        shard = "scripts/test_durations.d/SPECGUARD4X.json (new)"
        self.assertEqual(self.run_check(decl("durations"), [shard]).reasons, ())
        self.refused(self.run_check(decl(), [shard]), "guard_missing: durations")

    def test_source_never_names_a_guarded_module_whole(self):
        # Import guards scan scripts/*.py for these names (CI shard 14/16 on 4cc10bf: the telegram guard).
        source = (REPO / "scripts" / "spec_guard.py").read_text(encoding="utf-8")
        for name in ("telegram_" + "client", CARD, BF, "talk_" + "redact", "brain_" + "tools",
                     "brain_" + "runtime"):
            with self.subTest(name=name):
                self.assertNotIn(name, source)


class CliTests(Base):
    def cli(self, args: list[str]):
        with narrow_stdout() as out, contextlib.redirect_stderr(io.StringIO()):
            code = sg.main(args)
            out.flush()
            return code, out.buffer.getvalue().decode("cp1252").replace("\r\n", "\n")

    def prompt(self, body) -> tuple[Path, Path]:
        root = self.root()
        p = root / "PROMPT.md"
        if isinstance(body, bytes):
            p.write_bytes(body)
        else:
            p.write_text(body, encoding="utf-8")
        return root, p

    def test_ok_and_refused(self):
        root, p = self.prompt(decl())
        self.assertEqual(self.cli([str(p), "--owned", "docs/x.md (new),", "--root", str(root)]), (0, "OK\n"))
        root, p = self.prompt("no line\n")
        self.assertEqual(self.cli([str(p), "--owned", "", "--root", str(root)]), (1, "no_declaration\n"))
        root, p = self.prompt(D + " k\u0131\n")
        code, out = self.cli([str(p), "--owned", "", "--root", str(root)])
        self.assertEqual((code, out), (1, "unknown_guard: 'k\\u0131'\n"))

    def test_bad_input_exit_2(self):
        root, p = self.prompt(decl())
        self.assertEqual(self.cli([str(p), "--owned", "../x", "--root", str(root)]), (2, "bad_owned\n"))
        self.assertEqual(self.cli([str(p), "--owned", "", "--root", str(root / "nope")]), (2, "bad_root\n"))
        self.assertEqual(self.cli([str(root / "missing.md"), "--owned", "", "--root", str(root)]), (2, "bad_spec\n"))
        self.assertEqual(self.cli([])[0], 2)
        self.assertEqual(self.cli([str(p)])[0], 2)
        root, p = self.prompt(b"\xff\xfe" + decl().encode())
        self.assertEqual(self.cli([str(p), "--owned", "", "--root", str(root)]), (2, "bad_spec\n"))
        root, p = self.prompt(decl())
        os.truncate(p, sg.MAX_PROMPT + 1)
        self.assertEqual(self.cli([str(p), "--owned", "", "--root", str(root)]), (2, "too_large\n"))

    def test_closed_stdout_exit_2(self):
        root, p = self.prompt(decl())
        stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        stream.close()
        with contextlib.redirect_stdout(stream):
            self.assertEqual(sg.main([str(p), "--owned", "", "--root", str(root)]), 2)


if __name__ == "__main__":
    unittest.main()
