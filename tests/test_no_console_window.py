"""NOWINDOW1 (Salih 18 Dec 14:53): no JARVIS child process may pop up a console window.

Static only: every subprocess spawn under jarvis/ passes creationflags, as a keyword or through a
**dict built in the same function that holds the "creationflags" key. Nothing is started here.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SPAWNS = frozenset(("Popen", "run", "call", "check_call", "check_output"))
# jarvis/ui/i18n.py: a developer-only translation tool run by hand from a console, never by the service.
ALLOWED = frozenset(("jarvis/ui/i18n.py",))


def _dict_with_flags(value):
    return isinstance(value, ast.Dict) and any(
        isinstance(k, ast.Constant) and k.value == "creationflags" for k in value.keys)


def _flag_dicts(scope):
    """Names assigned (plain or annotated) a dict literal holding "creationflags" in this scope."""
    names = set()
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign) and _dict_with_flags(node.value):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and _dict_with_flags(node.value) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def missing_flags(source):
    """Line numbers of subprocess spawns in source without creationflags, plus aliasing imports."""
    tree = ast.parse(source)
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            bad += [node.lineno for a in node.names if a.name in SPAWNS or a.name == "*"]
        elif isinstance(node, ast.Import):
            bad += [node.lineno for a in node.names if a.name == "subprocess" and a.asname]
    scopes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))]
    owner = {}
    for scope in [tree] + scopes:  # the innermost function wins: scopes come after their parents
        for node in ast.walk(scope):
            owner[node] = scope
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in SPAWNS
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"):
            continue
        if any(kw.arg == "creationflags" for kw in node.keywords):
            continue
        dicts = _flag_dicts(owner[node])
        if any(kw.arg is None and isinstance(kw.value, ast.Name) and kw.value.id in dicts for kw in node.keywords):
            continue
        bad.append(node.lineno)
    return bad


class NoConsoleWindowTests(unittest.TestCase):
    def test_every_jarvis_spawn_site_passes_creationflags(self):
        found, scanned = {}, 0
        for path in sorted((REPO / "jarvis").rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            if rel in ALLOWED:
                continue
            scanned += 1
            bad = missing_flags(path.read_text(encoding="utf-8"))
            if bad:
                found[rel] = bad
        self.assertGreater(scanned, 50)
        self.assertEqual(found, {})

    def test_the_scan_catches_every_spelling(self):
        cases = {
            "import subprocess\nsubprocess.Popen(['x'])": [2],
            "import subprocess\nsubprocess.run(['x'], shell=False)": [2],
            "import subprocess\nsubprocess.check_output(['x'])": [2],
            "import subprocess\ndef f(o):\n    subprocess.call(['x'], **o)": [3],
            "import subprocess\ndef f():\n    o = {'cwd': '.'}\n    subprocess.check_call(['x'], **o)": [4],
            "import subprocess\nk = {'creationflags': 0}\ndef f():\n    subprocess.run(['x'], **k)": [4],
            "from subprocess import Popen": [1],
            "from subprocess import *": [1],
            "import subprocess as sp": [1],
        }
        for source, lines in cases.items():
            with self.subTest(source=source):
                self.assertEqual(missing_flags(source), lines)

    def test_the_scan_accepts_a_keyword_or_a_local_flags_dict(self):
        for source in (
            "import subprocess\nsubprocess.Popen(['x'], creationflags=8)",
            "import subprocess\ndef f():\n    o = {'creationflags': 8}\n    subprocess.Popen(['x'], **o)",
            "import subprocess\ndef f():\n    o: dict = {'creationflags': 8}\n    subprocess.run(['x'], **o)",
            "import subprocess\nsubprocess.PIPE\nsubprocess.TimeoutExpired",
        ):
            with self.subTest(source=source):
                self.assertEqual(missing_flags(source), [])

    def test_the_allowlist_is_one_dev_tool(self):
        self.assertEqual(ALLOWED, frozenset(("jarvis/ui/i18n.py",)))
        self.assertTrue((REPO / "jarvis" / "ui" / "i18n.py").is_file())


if __name__ == "__main__":
    unittest.main()
