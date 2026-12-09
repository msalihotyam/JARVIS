"""N3PIN1: pin that the service host reaches no computer-use executor today.

Drift guard only. A static walk from jarvis/face/service_host.py over its
transitive jarvis.* imports (jarvis/__init__.py included; PEP 562 lazy exports
modelled as N1GUARD1 does). A string constant that names a jarvis module is an
edge too: brain_runtime starts jarvis.brain_serve through runpy by its
SERVE_MODULE string, so that child process is walked as part of the closure.
Source is read with open() and parsed with ast; no jarvis module is imported
or executed by this file.
"""

import ast
import functools
import io
import pathlib
import socket
import sys
import tempfile
import unittest
from unittest import mock

from tests.adversarial import HOSTILE_TEXT, each

ROOT = pathlib.Path(__file__).resolve().parents[1]
ENTRY = "jarvis.face.service_host"
FORBIDDEN = frozenset(
    {
        "jarvis.connectors.desktop_uia",
        "jarvis.desktop_win32",
        "jarvis.connectors.browser_cdp",
        "jarvis.browser_cdp",
        "jarvis.policy_proxy",
    }
)
# PEP 562 exports: package -> {exported name: module that defines it}.
LAZY = {"jarvis": {"AgentCore": "jarvis.core"}}
_LAZY_NAMES = {n: m for exports in LAZY.values() for n, m in exports.items()}
_PARSE_ERRORS = (OSError, SyntaxError, ValueError, RecursionError)


def _read(path):
    with open(path, "rb") as fh:
        return fh.read()


@functools.lru_cache(maxsize=None)
def _parse(data, filename):
    # Keyed by the exact bytes read, so every walk still reads; only re-parsing is saved.
    return ast.parse(data, filename=filename)


def module_map(root):
    """{dotted name: path} for root/jarvis/**/*.py; x/__init__.py shadows x.py."""
    names = {}
    for path in sorted((pathlib.Path(root) / "jarvis").rglob("*.py")):
        parts = path.relative_to(root).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        key = ".".join(parts)
        if path.name == "__init__.py" or key not in names:
            names[key] = path
    return names


def _is_type_checking(test):
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _with_parents(name):
    parts = name.split(".")
    return [".".join(parts[: i + 1]) for i in range(len(parts))]


class _Imports(ast.NodeVisitor):
    def __init__(self, name, is_package, known, serving):
        self.name, self.is_package, self.known, self.serving = name, is_package, known, serving
        self.found = set()
        self.lazy_off = False

    def _add(self, name):
        if name == "jarvis" or name.startswith("jarvis."):
            self.found.update(_with_parents(name))

    def visit_FunctionDef(self, node):
        # The package's own __getattr__ serves the lazy names; it is not a use of them.
        if node is self.serving:
            self.lazy_off = True
            self.generic_visit(node)
            self.lazy_off = False
        else:
            self.generic_visit(node)

    def visit_If(self, node):
        if _is_type_checking(node.test):
            for child in node.orelse:
                self.visit(child)
        else:
            self.generic_visit(node)

    def visit_Import(self, node):
        for alias in node.names:
            self._add(alias.name)

    def visit_ImportFrom(self, node):
        if node.level:
            pkg = self.name.split(".") if self.is_package else self.name.split(".")[:-1]
            pkg = pkg[: len(pkg) - (node.level - 1)] if node.level > 1 else pkg
            base = ".".join(pkg + ([node.module] if node.module else []))
        else:
            base = node.module or ""
        self._add(base)
        for alias in node.names:
            full = f"{base}.{alias.name}"
            if full in self.known:
                self._add(full)
            if not self.lazy_off:
                exports = LAZY.get(base, {})
                targets = exports.values() if alias.name == "*" else [exports.get(alias.name)]
                for target in targets:
                    if target:
                        self._add(target)

    def visit_Attribute(self, node):
        if not self.lazy_off and node.attr in _LAZY_NAMES:
            self._add(_LAZY_NAMES[node.attr])
        self.generic_visit(node)

    def visit_Call(self, node):
        # getattr(jarvis, "AgentCore") and friends reach the lazy export too.
        if not self.lazy_off:
            for arg in list(node.args) + [k.value for k in node.keywords]:
                if isinstance(arg, ast.Constant) and arg.value in _LAZY_NAMES:
                    self._add(_LAZY_NAMES[arg.value])
        self.generic_visit(node)

    def visit_Constant(self, node):
        # runpy / import_module / "-m" targets: a whole-string module name is an edge.
        # Inside the serving __getattr__ only the declared LAZY targets are exempt.
        if isinstance(node.value, str) and node.value in self.known:
            if not (self.lazy_off and node.value in LAZY.get(self.name, {}).values()):
                self._add(node.value)


def closure(root, entry, read=_read):
    """(seen module names, errors) of the static jarvis.* import closure of entry."""
    known = module_map(root)
    errors = [] if entry in known else [f"{entry}: not found"]
    seen, todo = set(), [n for n in _with_parents(entry) if n in known]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        path = known[name]
        try:
            tree = _parse(read(path), str(path))
        except _PARSE_ERRORS as exc:
            errors.append(f"{name}: {type(exc).__name__}")
            continue
        serving = None
        if name in LAZY:
            serving = next(
                (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "__getattr__"), None
            )
        visitor = _Imports(name, path.name == "__init__.py", known, serving)
        visitor.visit(tree)
        todo.extend(n for n in visitor.found if n in known and n not in seen)
    return seen, errors


def names_agentcore(tree):
    """Line numbers where the tree names AgentCore (name, attribute, import alias or string)."""
    hits = []
    for node in ast.walk(tree):
        if (
            (isinstance(node, ast.Name) and node.id == "AgentCore")
            or (isinstance(node, ast.Attribute) and node.attr == "AgentCore")
            or (isinstance(node, ast.alias) and "AgentCore" in (node.name, node.asname))
            or (isinstance(node, ast.Constant) and isinstance(node.value, str) and "AgentCore" in node.value)
        ):
            hits.append(getattr(node, "lineno", 0))
    return hits


def check(root, read=_read):
    """Problems with the pin; [] means service_host reaches no computer-use executor."""
    seen, problems = closure(root, ENTRY, read)
    problems += [f"reached {m}" for m in sorted(seen & FORBIDDEN)]
    path = module_map(root).get(ENTRY)
    if path is not None:
        try:
            tree = _parse(read(path), str(path))
        except _PARSE_ERRORS as exc:
            problems.append(f"{ENTRY}: {type(exc).__name__}")
        else:
            problems += [f"{ENTRY} names AgentCore at line {n}" for n in names_agentcore(tree)]
    return problems


def _appending(target_path, extra):
    """A read hook that appends extra source to one file only."""

    def read(path):
        data = _read(path)
        return data + extra if pathlib.Path(path) == target_path else data

    return read


def _tree(tmp, files):
    for rel, data in files.items():
        path = pathlib.Path(tmp) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


_SYNTH = {
    "jarvis/__init__.py": b"",
    "jarvis/helper.py": b"",
    "jarvis/face/__init__.py": b"",
    "jarvis/face/service_host.py": b"from jarvis import helper\n",
    "jarvis/connectors/__init__.py": b"",
    "jarvis/connectors/desktop_uia.py": b"",
}
_SERVICE_HOST = ROOT / "jarvis" / "face" / "service_host.py"
_NET_SERVER = ROOT / "jarvis" / "face" / "net_server.py"
_BRAIN_RUNTIME = ROOT / "jarvis" / "brain_runtime.py"
_BRAIN_SERVE = ROOT / "jarvis" / "brain_serve.py"
# N1GUARD1's lazy jarvis/__init__.py shape: AgentCore is served by a string import.
_LAZY_INIT = (
    b"def __getattr__(name):\n"
    b"    if name == 'AgentCore':\n"
    b"        import importlib\n"
    b"        return importlib.import_module('jarvis.core').AgentCore\n"
    b"    raise AttributeError(name)\n"
)
_LAZY_SYNTH = dict(
    _SYNTH,
    **{
        "jarvis/__init__.py": _LAZY_INIT,
        "jarvis/core.py": b"import jarvis.connectors.desktop_uia\n\n\nclass AgentCore:\n    pass\n",
    },
)


def _serve_module(tree):
    """The string a module-level SERVE_MODULE = "..." assigns, else None."""
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and [getattr(t, "id", None) for t in node.targets] == ["SERVE_MODULE"]
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            return node.value.value
    return None


class RealTreeTests(unittest.TestCase):
    # Acceptance 1: the production root reaches no computer-use executor.

    def test_closure_reaches_no_computer_use_executor(self):
        seen, errors = closure(ROOT, ENTRY)
        self.assertEqual(errors, [])
        for anchor in (ENTRY, "jarvis", "jarvis.face", "jarvis.face.net_server", "jarvis.brain_serve"):
            self.assertIn(anchor, seen)
        self.assertGreater(len(seen), 40)
        self.assertEqual(seen & FORBIDDEN, set())

    def test_every_forbidden_module_exists_so_the_pin_is_not_vacuous(self):
        self.assertLessEqual(FORBIDDEN, set(module_map(ROOT)))

    def test_service_host_never_names_agentcore(self):
        self.assertEqual(names_agentcore(ast.parse(_read(_SERVICE_HOST))), [])

    def test_check_is_clean_on_the_real_tree(self):
        self.assertEqual(check(ROOT), [])

    def test_brain_serve_child_is_walked_through_serve_module(self):
        # CDX-N3PIN1 F1: the runpy child of brain_runtime is part of the closure, tied by AST.
        seen, _ = closure(ROOT, ENTRY)
        self.assertIn("jarvis.brain_runtime", seen)
        serve = _serve_module(ast.parse(_read(_BRAIN_RUNTIME)))
        self.assertEqual(serve, "jarvis.brain_serve")
        self.assertIn(serve, seen)


class SyntheticFailureTests(unittest.TestCase):
    # Acceptance 2: one added edge, or an AgentCore call, fails the check.

    def test_one_added_edge_to_desktop_uia_fails(self):
        edges = (
            b"\nimport jarvis.connectors.desktop_uia\n",
            b"\nfrom jarvis.connectors import desktop_uia\n",
            b"\nfrom ..connectors import desktop_uia\n",
            b"\nfrom jarvis.connectors.desktop_uia import *\n",
            b"\nif TYPE_CHECKING:\n    pass\nelse:\n    import jarvis.connectors.desktop_uia\n",
        )

        def fails(edge):
            problems = check(ROOT, _appending(_NET_SERVER, edge))
            self.assertIn("reached jarvis.connectors.desktop_uia", problems)

        each(self, edges, fails)

    def test_one_added_edge_to_any_forbidden_module_fails(self):
        def fails(target):
            problems = check(ROOT, _appending(_NET_SERVER, f"\nimport {target}\n".encode()))
            self.assertIn(f"reached {target}", problems)

        each(self, sorted(FORBIDDEN), fails)

    def test_type_checking_only_edge_is_not_a_runtime_edge(self):
        edge = b"\nif TYPE_CHECKING:\n    import jarvis.connectors.desktop_uia\n"
        self.assertEqual(check(ROOT, _appending(_NET_SERVER, edge)), [])

    def test_synthetic_graph_with_one_added_edge_fails(self):
        def run(text):
            noise = f"# {ascii(text)}\nNOTE = {ascii(text)}\n".encode()
            with tempfile.TemporaryDirectory() as tmp:
                _tree(tmp, _SYNTH)
                (pathlib.Path(tmp) / "jarvis" / "helper.py").write_bytes(noise)
                self.assertEqual(check(tmp), [])
                (pathlib.Path(tmp) / "jarvis" / "helper.py").write_bytes(
                    noise + b"from jarvis.connectors import desktop_uia\n"
                )
                self.assertEqual(check(tmp), ["reached jarvis.connectors.desktop_uia"])

        each(self, HOSTILE_TEXT, run)

    def test_service_host_calling_agentcore_fails(self):
        calls = (
            b"\nAgentCore()\n",
            b"\nimport jarvis\njarvis.AgentCore()\n",
            b"\nfrom jarvis import AgentCore as Core\nCore()\n",
            b"\nimport jarvis\ngetattr(jarvis, 'AgentCore')()\n",
        )

        def fails(call):
            problems = check(ROOT, _appending(_SERVICE_HOST, call))
            self.assertTrue(any("names AgentCore" in p for p in problems), problems)

        each(self, calls, fails)

    def test_edge_behind_the_brain_serve_child_fails(self):
        problems = check(ROOT, _appending(_BRAIN_SERVE, b"\nimport jarvis.connectors.desktop_uia\n"))
        self.assertIn("reached jarvis.connectors.desktop_uia", problems)

    def test_synthetic_child_process_launch_forms_fail(self):
        # Each form names jarvis.child by string only; the child imports the executor.
        launches = (
            b"SERVE_MODULE = 'jarvis.child'\n",
            b"import runpy\nrunpy.run_module('jarvis.child', run_name='__main__')\n",
            b"import importlib\nimportlib.import_module('jarvis.child')\n",
            b"__import__('jarvis.child')\n",
            b"import sys\nARGV = [sys.executable, '-m', 'jarvis.child']\n",
        )

        def fails(launch):
            with tempfile.TemporaryDirectory() as tmp:
                _tree(tmp, dict(_SYNTH, **{"jarvis/child.py": b"import jarvis.connectors.desktop_uia\n"}))
                self.assertEqual(check(tmp), [])
                (pathlib.Path(tmp) / "jarvis" / "helper.py").write_bytes(launch)
                self.assertEqual(check(tmp), ["reached jarvis.connectors.desktop_uia"])

        each(self, launches, fails)

    def test_synthetic_service_host_calling_agentcore_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            _tree(tmp, dict(_SYNTH, **{"jarvis/face/service_host.py": b"core = AgentCore(None)\n"}))
            self.assertEqual(check(tmp), [f"{ENTRY} names AgentCore at line 1"])


class IsolationTests(unittest.TestCase):
    # Negatives 1 and 2: only jarvis/**/*.py is read, parsed never imported; no network.

    def test_reads_only_jarvis_py_through_open_and_imports_nothing(self):
        real_open, opened = open, []

        def spy(path, *args, **kwargs):
            opened.append(pathlib.Path(path))
            self.assertEqual(args[0] if args else kwargs.get("mode", "r"), "rb", path)
            return real_open(path, *args, **kwargs)

        refuse = mock.Mock(side_effect=AssertionError("forbidden call"))
        before = {m for m in sys.modules if m == "jarvis" or m.startswith("jarvis.")}
        with mock.patch("builtins.open", spy), mock.patch("builtins.exec", refuse), mock.patch(
            "builtins.eval", refuse
        ), mock.patch.object(pathlib.Path, "read_bytes", refuse), mock.patch.object(
            pathlib.Path, "read_text", refuse
        ):
            seen, errors = closure(ROOT, ENTRY)
        after = {m for m in sys.modules if m == "jarvis" or m.startswith("jarvis.")}
        self.assertEqual(errors, [])
        self.assertEqual(len(opened), len(seen))
        jarvis_dir = (ROOT / "jarvis").resolve()
        for path in opened:
            self.assertEqual(path.suffix, ".py", path)
            self.assertTrue(path.resolve().is_relative_to(jarvis_dir), path)
        self.assertEqual(after, before)
        refuse.assert_not_called()

    def test_undecodable_reached_file_fails_the_check(self):
        bad = (b"x = '\xff'\n", b"\xff\xfe\x00bad", b"x = 1\x00\n", b"def f(:\n")

        def fails(data):
            with tempfile.TemporaryDirectory() as tmp:
                _tree(tmp, dict(_SYNTH, **{"jarvis/helper.py": data}))
                seen, errors = closure(tmp, ENTRY)
                self.assertIn("jarvis.helper", seen)
                self.assertEqual(len(errors), 1, errors)
                self.assertTrue(errors[0].startswith("jarvis.helper: "), errors)
                self.assertNotEqual(check(tmp), [])

        each(self, bad, fails)

    def test_missing_entry_fails_the_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            _tree(tmp, {"jarvis/__init__.py": b""})
            self.assertEqual(check(tmp), [f"{ENTRY}: not found"])

    def test_no_network_call(self):
        refuse = mock.Mock(side_effect=AssertionError("network call"))
        with mock.patch.object(socket, "socket", refuse), mock.patch.object(
            socket, "create_connection", refuse
        ), mock.patch.object(socket, "getaddrinfo", refuse):
            self.assertEqual(check(ROOT), [])
        refuse.assert_not_called()

    def test_this_module_imports_no_jarvis_module(self):
        tree = ast.parse(_read(pathlib.Path(__file__)))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                self.assertFalse(name == "jarvis" or name.startswith("jarvis."), name)


class LazyExportTests(unittest.TestCase):
    # CLREV-N3PIN1 F1: a PEP 562 jarvis/__init__.py serves AgentCore from jarvis.core.

    def test_lazy_agentcore_pulls_jarvis_core_into_the_closure(self):
        forms = (
            b"from jarvis import AgentCore\n",
            b"from jarvis import AgentCore as C\n",
            b"from jarvis import *\n",
            b"import jarvis\njarvis.AgentCore\n",
            b"import jarvis\ngetattr(jarvis, 'AgentCore')\n",
            b"import jarvis as j\nj.AgentCore\n",
        )

        def reaches_core(source):
            with tempfile.TemporaryDirectory() as tmp:
                _tree(tmp, dict(_LAZY_SYNTH, **{"jarvis/face/service_host.py": source}))
                seen, errors = closure(tmp, ENTRY)
                self.assertEqual(errors, [])
                self.assertIn("jarvis.core", seen)
                self.assertIn("reached jarvis.connectors.desktop_uia", check(tmp))

        each(self, forms, reaches_core)

    def test_lazy_init_alone_does_not_pull_jarvis_core(self):
        # The string import inside the serving __getattr__ is not an edge by itself.
        with tempfile.TemporaryDirectory() as tmp:
            _tree(tmp, dict(_LAZY_SYNTH, **{"jarvis/face/service_host.py": b"import jarvis\njarvis.helper\n"}))
            seen, errors = closure(tmp, ENTRY)
            self.assertEqual(errors, [])
            self.assertNotIn("jarvis.core", seen)
            self.assertEqual(check(tmp), [])

    def test_undeclared_export_in_serving_getattr_is_an_edge(self):
        # Only the declared LAZY targets are exempt; a new string export there is still walked.
        init = _LAZY_INIT.replace(
            b"def __getattr__(name):\n",
            b"def __getattr__(name):\n    if name == 'Desk':\n"
            b"        import importlib\n"
            b"        return importlib.import_module('jarvis.connectors.desktop_uia')\n",
        )
        with tempfile.TemporaryDirectory() as tmp:
            _tree(tmp, dict(_LAZY_SYNTH, **{"jarvis/__init__.py": init,
                                            "jarvis/face/service_host.py": b"import jarvis\njarvis.helper\n"}))
            self.assertEqual(check(tmp), ["reached jarvis.connectors.desktop_uia"])


class WriteFootprintTests(unittest.TestCase):
    # Negative 3 (narrowed, CDX-N3PIN1 F2): the other tests write only inside a private temp dir.

    def test_other_tests_write_only_inside_a_private_temp_dir(self):
        with tempfile.TemporaryDirectory() as private:
            made = []
            real_mkdtemp = tempfile.mkdtemp

            def record(*args, **kwargs):
                made.append(real_mkdtemp(*args, **kwargs))
                return made[-1]

            suite = unittest.TestSuite(
                unittest.defaultTestLoader.loadTestsFromTestCase(cls)
                for cls in (RealTreeTests, SyntheticFailureTests, IsolationTests, LazyExportTests)
            )
            with mock.patch.object(tempfile, "tempdir", private), mock.patch.object(
                tempfile, "mkdtemp", record
            ):
                result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
            self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
            self.assertTrue(made)
            for path in made:
                self.assertTrue(pathlib.Path(path).resolve().is_relative_to(pathlib.Path(private).resolve()), path)
            self.assertEqual(list(pathlib.Path(private).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
