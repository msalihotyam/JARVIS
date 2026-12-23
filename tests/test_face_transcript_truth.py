"""N5TRUTH1: pin the one real conversation source of truth (build/reports/N5DIAG1.md F2/F3, ÖN-2).

The window and the phone keep the conversation in talk/pc_keyed.jsonl; the brain keeps none. A second,
silently diverging transcript store (the unwired talk_log / talk_packet / talk_turn design, or the CLI's
own session store) must only appear through a slice that changes these pins on purpose and records why.

Static reads only: repository source files are parsed with ast; no jarvis module is imported, nothing is
run, and no data, profile, env or talk/ file is opened.
"""

from __future__ import annotations

import ast
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JARVIS = ROOT / "jarvis"
# The unwired design set itself (N5DIAG1 F3): scanned as targets, not as importers.
UNWIRED = ("talk_log", "talk_packet", "talk_turn")
READS: list[Path] = []


def _tree(path: Path) -> ast.Module:
    """Parse one repository source file; refuses anything outside jarvis/*.py (GİRDİ SÖZLEŞMESİ)."""
    path = path.resolve()
    if path.suffix != ".py" or JARVIS not in path.parents:
        raise AssertionError(f"not a jarvis source file: {str(path)[:80]}")
    READS.append(path)
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _production_files() -> list[Path]:
    files = sorted((JARVIS / "face").rglob("*.py"))
    files += sorted(p for p in JARVIS.glob("talk_*.py") if p.stem not in UNWIRED)
    files += sorted(JARVIS.glob("brain_*.py"))
    files += [JARVIS / "job_sources.py", JARVIS / "turn_jobs.py"]
    return files


def unwired_imports(tree: ast.Module, package: str) -> list[str]:
    """Every import in tree that reaches one of UNWIRED; package is the file's dotted package."""
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            hits += [a.name for a in node.names if a.name.split(".")[:2] in (["jarvis", m] for m in UNWIRED)]
        elif isinstance(node, ast.ImportFrom):
            base = package.split(".")
            base = base[: len(base) - node.level + 1] if node.level else []
            mod = ".".join(base + ([node.module] if node.module else []))
            for name in [mod] + [f"{mod}.{a.name}" for a in node.names]:
                if name.split(".")[:2] in (["jarvis", m] for m in UNWIRED):
                    hits.append(name)
        elif isinstance(node, ast.Constant) and node.value in {f"jarvis.{m}" for m in UNWIRED}:
            hits.append(node.value)  # importlib.import_module("jarvis.talk_log") and friends
    return hits


def _calls(tree, suffix):
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] == suffix]


class SingleStoreTests(unittest.TestCase):
    """N5DIAG1 F3: the real transcript is talk/pc_keyed.jsonl through talk_boundary.KeyedLog, nothing else."""

    def test_service_host_opens_exactly_one_transcript_store(self):
        """F3: service_host opens one KeyedFile, talk / LOG_NAME with talk = root / "talk". The phone's
        delivery log is passed as the factory reference keyed=local_service.KeyedFile (not a call here) and is
        a delivery record, not a transcript. A second opener needs a recorded decision before this changes."""
        tree = _tree(JARVIS / "face" / "service_host.py")
        opened = _calls(tree, "KeyedFile")
        self.assertEqual([ast.unparse(c) for c in opened], ["local_service.KeyedFile(talk / local_service.LOG_NAME)"])
        self.assertEqual([ast.unparse(c) for c in _calls(tree, "KeyedLog")], ["talk_boundary.KeyedLog(log)"])
        make = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_make_service"]
        self.assertEqual(len(make), 1)
        self.assertIn(opened[0], list(ast.walk(make[0])))
        binds = [ast.unparse(n) for n in ast.walk(make[0]) if isinstance(n, ast.Assign)
                 and "talk" in [t.id for t in ast.walk(n.targets[0]) if isinstance(t, ast.Name)]]
        self.assertEqual(binds, ["p, talk = (self._p, root / 'talk')"])

    def test_log_name_is_pc_keyed_jsonl(self):
        """F3: the one transcript file is named pc_keyed.jsonl; renaming it moves the source of truth."""
        tree = _tree(JARVIS / "face" / "local_service.py")
        values = [n.value.value for n in tree.body if isinstance(n, ast.Assign)
                  and [ast.unparse(t) for t in n.targets] == ["LOG_NAME"] and isinstance(n.value, ast.Constant)]
        self.assertEqual(values, ["pc_keyed.jsonl"])

    def test_no_production_module_imports_the_unwired_talk_modules(self):
        """F3: talk_log ("single writer") and talk_packet / talk_turn stay unwired; wiring one makes a second
        transcript store, so the wiring slice must change this pin and record the decision.
        talk_packet leaves this pin on purpose for local_service.py only (N5REFEED1, Salih 9 Dec 13:21)."""
        files = _production_files()
        names = {p.name for p in files}
        for must in ("service_host.py", "local_service.py", "brain_runtime.py", "job_sources.py", "turn_jobs.py",
                     "talk_boundary.py"):
            self.assertIn(must, names)
        self.assertGreater(len(files), 40)
        for path in files:
            package = ".".join(path.relative_to(ROOT).with_suffix("").parts[:-1])
            with self.subTest(path=path.name):
                hits = unwired_imports(_tree(path), package)
                if str(path).replace("\\", "/").endswith("face/local_service.py"):  # N5REFEED1: talk_packet only; talk_log / talk_turn stay unwired
                    hits = [h for h in hits if "talk_packet" not in str(h)]
                self.assertEqual(hits, [])


class StatelessBrainTests(unittest.TestCase):
    """N5DIAG1 F2 / ÖN-2: the brain keeps no history; CLI resume would be a second transcript store."""

    def test_production_config_is_not_resumable(self):
        """ÖN-2: production_config builds BrainConfig(resumable=False); resume needs Salih's ÖN-2 decision.
        That decision exists (E1RUNTIME1): Salih, 23 Dec 22:36, "1 ok" to the question whether the record of a
        chat may be kept on this PC's disk (a) while he has said "sıcak tut" and (b) between the steps of one task."""
        tree = _tree(JARVIS / "brain_runtime.py")
        fn = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "production_config"]
        self.assertEqual(len(fn), 1)
        configs = _calls(fn[0], "BrainConfig")
        self.assertEqual(len(configs), 1)
        kw = [k.value for k in configs[0].keywords if k.arg == "resumable"]
        self.assertEqual(len(kw), 1)
        self.assertIs(type(kw[0]), ast.Constant)
        self.assertIs(kw[0].value, False)
        # only adapter's per-turn is_open sets it besides that (e.g. no later replace(config, resumable=True))
        self.assertEqual([ast.unparse(k.value) for k in ast.walk(tree)
                          if isinstance(k, ast.keyword) and k.arg == "resumable"], ["False", "is_open"])

    def test_brain_session_keeps_no_session_persistence(self):
        """ÖN-2: a non-resumable session passes --no-session-persistence so the CLI keeps no transcript."""
        tree = _tree(JARVIS / "brain_session.py")
        shapes = [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.IfExp)
                  and ast.unparse(n.test) == "config.resumable"]
        self.assertEqual(shapes, ["[] if config.resumable else ['--no-session-persistence']"])


class ScannerTests(unittest.TestCase):
    """The pins are not vacuous: the import detector sees every import form, and reads stay in source."""

    def test_detector_catches_every_import_form(self):
        cases = [
            ("import jarvis.talk_log", "jarvis"),
            ("import jarvis.talk_turn as t", "jarvis.face"),
            ("from jarvis import talk_packet", "jarvis"),
            ("from jarvis.talk_log import TalkLog", "jarvis.face"),
            ("from . import talk_log", "jarvis"),
            ("from .talk_packet import build", "jarvis"),
            ("from .. import talk_turn", "jarvis.face"),
            ("from ..talk_log import x", "jarvis.face"),
            ("import importlib\nimportlib.import_module('jarvis.talk_packet')", "jarvis"),
        ]
        for source, package in cases:
            with self.subTest(source=source):
                self.assertNotEqual(unwired_imports(ast.parse(source), package), [])
        for clean in ("import jarvis.talk_boundary", "from . import talk_logx", "from .. import talk_core",
                      "from jarvis import talk_turns"):
            with self.subTest(source=clean):
                self.assertEqual(unwired_imports(ast.parse(clean), "jarvis.face"), [])

    def test_reads_are_source_only_and_import_nothing(self):
        """Negatives 1-3: only jarvis/*.py is read; no data/, talk/, ~/.jarvis or .env file; no jarvis import."""
        before = {m for m in sys.modules if m == "jarvis" or m.startswith("jarvis.")}
        READS.clear()
        for case in PINS:
            result = unittest.TestResult()
            unittest.defaultTestLoader.loadTestsFromTestCase(case).run(result)
            self.assertTrue(result.wasSuccessful())
        self.assertGreater(len(READS), 40)
        for path in READS:
            rel = path.relative_to(ROOT).parts
            self.assertEqual(rel[0], "jarvis")
            self.assertFalse({"data", "talk", ".jarvis"} & set(rel[:-1]), rel)
            self.assertFalse(path.name.startswith(".env") or path.name == "jarvis.db", rel)
        self.assertEqual({m for m in sys.modules if m == "jarvis" or m.startswith("jarvis.")}, before)
        with self.assertRaises(AssertionError):
            _tree(ROOT / "data" / "jarvis.db")

    def test_every_pin_names_its_finding(self):
        """Acceptance 2: every pin class names N5DIAG1 and every pin method names F2, F3 or ÖN-2."""
        for case in PINS:
            with self.subTest(case=case.__name__):
                self.assertEqual(pin_doc_gaps(case), [])

        class Bare(unittest.TestCase):
            """No finding here, only N5DIAG10."""

            def test_a(self):
                """F3: named."""

            def test_b(self):
                pass

            def test_c(self):
                """Mentions F30 and ÖN-20 only."""

            def testD(self):
                pass

        class Child(Bare):
            """N5DIAG1: inherits Bare's tests."""

        self.assertEqual(pin_doc_gaps(Bare), ["Bare", "Bare.testD", "Bare.test_b", "Bare.test_c"])
        self.assertEqual(pin_doc_gaps(Child), ["Child.testD", "Child.test_b", "Child.test_c"])
        self.assertTrue({SingleStoreTests, StatelessBrainTests} <= set(PINS) and ScannerTests not in PINS, PINS)

    def test_pins_open_files_read_only(self):
        """Negative 4: the pins open files for reading only, so a run leaves git status --short unchanged."""
        import builtins
        import io
        from unittest import mock

        real, modes = io.open, []

        def guarded(file, mode="r", *args, **kwargs):
            modes.append(mode)
            if set(mode) & set("wax+"):
                raise AssertionError(f"write open: {str(file)[:80]} {mode}")
            return real(file, mode, *args, **kwargs)

        with mock.patch.object(builtins, "open", guarded), mock.patch.object(io, "open", guarded):
            for case in PINS:
                result = unittest.TestResult()
                unittest.defaultTestLoader.loadTestsFromTestCase(case).run(result)
                self.assertTrue(result.wasSuccessful(), [str(e[1])[:80] for e in result.failures + result.errors])
        self.assertGreater(len(modes), 40)  # the guard saw the reads, so it was not bypassed
        with mock.patch.object(builtins, "open", guarded), self.assertRaises(AssertionError):
            open(ROOT / "jarvis" / "never.py", "w")


# Every TestCase in this module except ScannerTests is a pin, so a new pin class is checked without listing it.
PINS = tuple(c for c in list(globals().values())
             if isinstance(c, type) and issubclass(c, unittest.TestCase) and c is not ScannerTests)
_FINDING = re.compile(r"(?<![\w-])(F2|F3|ÖN-2)(?![\w-])")
_DIAG = re.compile(r"(?<![\w-])N5DIAG1(?![\w-])")


def pin_doc_gaps(case: type) -> list[str]:
    """Names of the class (no N5DIAG1) and test methods (no F2 / F3 / ÖN-2) whose docstring misses its finding."""
    gaps = [] if _DIAG.search(case.__doc__ or "") else [case.__name__]
    for name in unittest.defaultTestLoader.getTestCaseNames(case):  # what unittest runs, inherited included
        if not _FINDING.search(getattr(case, name).__doc__ or ""):
            gaps.append(f"{case.__name__}.{name}")
    return gaps


if __name__ == "__main__":
    unittest.main()
