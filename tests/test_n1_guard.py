"""N1GUARD1: the service_host import closure never reaches the legacy concurrency debts D1-D4.

Static only: every jarvis/**/*.py file is read as bytes and parsed with ast; no jarvis module is
imported by this test. The closure follows, anywhere in a module (functions and try blocks too):
  - "import a.b.c"           -> a, a.b, a.b.c (importing a submodule runs every parent package)
  - "from x import y"        -> x and its parents, plus x.y when x.y is a module of the tree
  - relative "from .. import y" / "from .m import y", resolved against the importing module's
    package (an __init__.py is its own package).
TYPE_CHECKING exclusion: the body of "if TYPE_CHECKING:" or "if typing.TYPE_CHECKING:" is not
followed (it never runs); its else branch is followed like any other code.
Lazy exports (PEP 562 __getattr__, table LAZY): "from jarvis import AgentCore" (also "*", relative
forms), any ".AgentCore" attribute and any call passing the string "AgentCore" add the jarvis.core
edge, because using the name runs that import. A same-named x.py and x/__init__.py map to the
package, as Python's finder does. The serving __getattr__ holds a static function-local import of
each LAZY target (so ast.walk based guards, e.g. the N6 guard in tests/test_conv_request.py, see the
package -> target edge); this walker does not follow that one import, because LAZY models it.
shortcut: string imports (importlib.import_module, __import__) are invisible to the AST; the
closure's sites are pinned (none today) by LazyAgentCoreTests.test_string_imports_in_closure_are_pinned.
"""

import ast
import contextlib
import hashlib
import io
import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

ROOT = pathlib.Path(__file__).resolve().parent.parent
ENTRY = "jarvis.face.service_host"
DEBTS = frozenset({"jarvis.intent", "jarvis.app", "jarvis.ui.backend", "jarvis.ui.bridge", "jarvis.core"})
LAZY = {"jarvis": {"AgentCore": "jarvis.core"}}  # package -> {name its __getattr__ serves: module imported on use}
_LAZY_NAMES = {n: m for exports in LAZY.values() for n, m in exports.items()}


def module_map(root):
    """{dotted name: path} for every .py file under <root>/jarvis."""
    names = {}
    for path in sorted((pathlib.Path(root) / "jarvis").rglob("*.py")):
        parts = path.relative_to(root).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        key = ".".join(parts)
        if path.name == "__init__.py" or key not in names:  # x/__init__.py shadows x.py, as at runtime
            names[key] = path
    return names


def _is_type_checking(test):
    return ((isinstance(test, ast.Name) and test.id == "TYPE_CHECKING")
            or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
                and isinstance(test.value, ast.Name) and test.value.id == "typing"))


def _with_parents(name):
    parts = name.split(".")
    return [".".join(parts[:i]) for i in range(1, len(parts) + 1)]


class _Imports(ast.NodeVisitor):
    def __init__(self, name, is_package, known, serving=None):
        self.package = name if is_package else name.rpartition(".")[0]
        self.known = known
        self.found = set()
        self.serving, self.lazy_off = serving, False  # serving: the LAZY package's own module-level __getattr__

    def visit_FunctionDef(self, node):  # inside the serving __getattr__ the name's use is the edge LAZY models
        prev, self.lazy_off = self.lazy_off, self.lazy_off or node is self.serving
        self.generic_visit(node)
        self.lazy_off = prev

    def _add(self, name):
        self.found.update(n for n in _with_parents(name) if n in self.known)

    def visit_If(self, node):
        if not _is_type_checking(node.test):
            self.visit(node.test)
            for child in node.body:
                self.visit(child)
        for child in node.orelse:
            self.visit(child)

    def _served(self, name):  # the serving __getattr__'s own import of a LAZY target: LAZY already models it
        return self.lazy_off and name in LAZY.get(self.package, {}).values()

    def visit_Import(self, node):
        for alias in node.names:
            if not self._served(alias.name):
                self._add(alias.name)

    def visit_ImportFrom(self, node):
        if node.level:
            parts = self.package.split(".") if self.package else []
            parts = parts[:len(parts) - (node.level - 1)] if node.level > 1 else parts
            base = ".".join(parts + ([node.module] if node.module else []))
        else:
            base = node.module or ""
        if not base or self._served(base):
            return
        self._add(base)
        lazy = LAZY.get(base, {})
        for alias in node.names:
            if f"{base}.{alias.name}" in self.known:
                self._add(f"{base}.{alias.name}")
            for target in (lazy.values() if alias.name == "*" else [lazy.get(alias.name)]):
                if target:
                    self._add(target)

    def visit_Attribute(self, node):  # fail-closed: x.AgentCore whatever x is bound to
        if node.attr in _LAZY_NAMES and not self.lazy_off:
            self._add(_LAZY_NAMES[node.attr])
        self.generic_visit(node)

    def visit_Call(self, node):  # getattr(jarvis, "AgentCore"), attrgetter("AgentCore"), ...
        for arg in [] if self.lazy_off else [*node.args, *(k.value for k in node.keywords)]:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value in _LAZY_NAMES:
                self._add(_LAZY_NAMES[arg.value])
        self.generic_visit(node)


def closure(root, entry, read=None):
    """(set of reached tree modules, [(module, error)]); never raises. read(path) -> bytes."""
    read = read or (lambda p: p.read_bytes())
    known = module_map(root)
    if entry not in known:
        return set(), [(entry, "entry not in tree")]
    seen, errors, todo = set(), [], [n for n in _with_parents(entry) if n in known]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        path = known[name]
        try:
            tree = ast.parse(read(path), filename=str(path))
        except (OSError, SyntaxError, ValueError) as exc:
            errors.append((name, f"{type(exc).__name__}: {str(exc)[:80]}"))
            continue
        serving = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "__getattr__"),
                       None) if name in LAZY else None
        visitor = _Imports(name, path.name == "__init__.py", known, serving)
        visitor.visit(tree)
        todo.extend(visitor.found - seen)
    return seen, errors


def _write(root, files):
    for rel, text in files.items():
        path = pathlib.Path(root) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


BASE_TREE = {  # a fake jarvis tree: every debt module exists, so only edges decide the result
    "jarvis/__init__.py": "",
    "jarvis/intent.py": "", "jarvis/app.py": "", "jarvis/core.py": "",
    "jarvis/ui/__init__.py": "", "jarvis/ui/backend.py": "", "jarvis/ui/bridge.py": "",
    "jarvis/ui/other.py": "",
    "jarvis/face/__init__.py": "",
}


def _debts_in(files, entry=ENTRY):
    with tempfile.TemporaryDirectory() as tmp:
        _write(tmp, {**BASE_TREE, **files})
        seen, errors = closure(tmp, entry)
    return sorted(seen & DEBTS), errors


class ServiceHostClosureTests(unittest.TestCase):
    """Acceptance 1, 2: the real tree, from jarvis.face.service_host."""

    def test_closure_reaches_no_debt_module(self):
        seen, errors = closure(ROOT, ENTRY)
        self.assertEqual(errors, [])  # an unparsable file would hide edges: red, never skipped
        self.assertIn(ENTRY, seen)
        self.assertIn("jarvis.face.net_server", seen)  # the walk really ran (not a one-node closure)
        self.assertGreater(len(seen), 40)
        self.assertEqual(sorted(seen & DEBTS), [])

    def test_debt_names_exist_in_tree(self):
        # The guard is only meaningful while every debt name is a real module of the tree.
        self.assertEqual(sorted(DEBTS - set(module_map(ROOT))), [])


class WalkerSelfTests(unittest.TestCase):
    """Acceptance 3 on a temp tree; acceptance 2 exact names and the jarvis.ui rule."""

    def test_direct_import(self):
        self.assertEqual(_debts_in({"jarvis/face/service_host.py": "import jarvis.core\n"}),
                         (["jarvis.core"], []))

    def test_dotted_import_runs_parent_package(self):
        files = {"jarvis/ui/__init__.py": "from . import bridge\n",
                 "jarvis/face/service_host.py": "import jarvis.ui.other\n"}
        self.assertEqual(_debts_in(files), (["jarvis.ui.bridge"], []))

    def test_from_import_of_submodule(self):
        self.assertEqual(_debts_in({"jarvis/face/service_host.py": "from jarvis import app\n"}),
                         (["jarvis.app"], []))

    def test_from_module_import_name(self):
        self.assertEqual(_debts_in({"jarvis/face/service_host.py": "from jarvis.intent import Thing\n"}),
                         (["jarvis.intent"], []))

    def test_relative_import_in_module(self):
        self.assertEqual(_debts_in({"jarvis/face/service_host.py": "from .. import core\n"}),
                         (["jarvis.core"], []))

    def test_relative_import_in_package_init(self):
        files = {"jarvis/face/__init__.py": "from ..ui import backend\n",
                 "jarvis/face/service_host.py": ""}
        self.assertEqual(_debts_in(files), (["jarvis.ui.backend"], []))

    def test_chain_of_three_modules(self):
        files = {"jarvis/face/service_host.py": "from jarvis.face import a\n",
                 "jarvis/face/a.py": "from . import b\n",
                 "jarvis/face/b.py": "def f():\n    import jarvis.face.c\n",
                 "jarvis/face/c.py": "try:\n    from jarvis.ui.bridge import X\nexcept ImportError:\n    pass\n"}
        self.assertEqual(_debts_in(files), (["jarvis.ui.bridge"], []))

    def test_type_checking_only_import_ignored(self):
        files = {"jarvis/face/service_host.py": (
            "from typing import TYPE_CHECKING\nimport typing\n"
            "if TYPE_CHECKING:\n    import jarvis.core\n    from jarvis import app\n"
            "if typing.TYPE_CHECKING:\n    from ..ui import bridge\n")}
        self.assertEqual(_debts_in(files), ([], []))

    def test_type_checking_else_branch_followed(self):
        files = {"jarvis/face/service_host.py": "if TYPE_CHECKING:\n    pass\nelse:\n    import jarvis.intent\n"}
        self.assertEqual(_debts_in(files), (["jarvis.intent"], []))

    def test_other_ui_module_allowed(self):
        files = {"jarvis/face/service_host.py": "import jarvis.ui.other\nfrom jarvis.ui import other\n"}
        self.assertEqual(_debts_in(files), ([], []))

    def test_exact_names_only(self):
        files = {"jarvis/core_extra.py": "", "jarvis/application.py": "", "jarvis/ui/bridge_x.py": "",
                 "jarvis/face/service_host.py": "import jarvis.core_extra, jarvis.application, jarvis.ui.bridge_x\n"}
        self.assertEqual(_debts_in(files), ([], []))

    def test_unparsable_module_reported(self):
        files = {"jarvis/face/service_host.py": "import jarvis.face.bad\n", "jarvis/face/bad.py": "def (:\n"}
        _, errors = _debts_in(files)
        self.assertEqual([e[0] for e in errors], ["jarvis.face.bad"])

    def test_missing_entry_reported(self):
        self.assertEqual(_debts_in({}), ([], [(ENTRY, "entry not in tree")]))

    def test_hostile_text_in_strings_and_comments_makes_no_edge(self):
        def check(value):
            text = f"X = {value!r}\nY = 'import jarvis.core'\n# from jarvis import app\n"
            self.assertEqual(_debts_in({"jarvis/face/service_host.py": text}), ([], []))
        each(self, HOSTILE_TEXT, check)


class IsolationTests(unittest.TestCase):
    """Acceptance 4; negatives 2 (no network) and 3 (protected paths never opened)."""

    def test_reads_only_tree_sources_without_import_or_network(self):
        reads, jarvis_root = [], (ROOT / "jarvis").resolve()

        def read(path):
            reads.append(pathlib.Path(path).resolve())
            return pathlib.Path(path).read_bytes()
        before = {m for m in sys.modules if m == "jarvis" or m.startswith("jarvis.")}
        with mock.patch.object(socket, "socket", side_effect=AssertionError("network")), \
                mock.patch.object(socket, "create_connection", side_effect=AssertionError("network")):
            seen, errors = closure(ROOT, ENTRY, read=read)
        after = {m for m in sys.modules if m == "jarvis" or m.startswith("jarvis.")}
        self.assertEqual(errors, [])
        self.assertEqual(sorted(after - before), [])  # the walk imported nothing
        self.assertEqual(len(reads), len(seen))
        self.assertEqual([p for p in reads if p.suffix != ".py" or jarvis_root not in p.parents], [])
        lowered = [p.as_posix().lower() for p in reads]
        self.assertEqual([p for p in lowered if "/data/" in p or "/.jarvis/" in p or "/talk/" in p
                          or "/.env" in p or p.endswith(".db")], [])

    def test_this_module_imports_no_jarvis_module(self):
        tree = ast.parse(pathlib.Path(__file__).read_bytes())
        names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        self.assertEqual([n for n in names if n == "jarvis" or n.startswith("jarvis.")], [])


class LazyExportEdgeTests(unittest.TestCase):
    """N1GUARD1FIX2 F1: every use form of the lazy AgentCore export is a jarvis.core edge (temp tree)."""

    def test_use_forms_reach_core(self):
        def check(files):
            self.assertEqual(_debts_in(files), (["jarvis.core"], []))
        sh = "jarvis/face/service_host.py"
        each(self, [
            {sh: "def f():\n    from jarvis import AgentCore\n    return AgentCore\n"},  # function-local
            {sh: "from jarvis import AgentCore as Core\n"},
            {sh: "def f():\n    from jarvis import *\n"},
            {sh: "def f():\n    from .. import AgentCore\n"},  # relative, from a module
            {sh: "import jarvis.face.x\n", "jarvis/face/x/__init__.py": "def f():\n    from ... import AgentCore\n"},
            {sh: "from jarvis import contracts\n", "jarvis/contracts.py": "def f():\n    from . import AgentCore\n"},
            {sh: "def f():\n    import jarvis\n    return jarvis.AgentCore\n"},  # attribute
            {sh: "import jarvis as j\ndef f():\n    return j.AgentCore()\n"},  # aliased package
            {sh: "import jarvis\ndef f():\n    return getattr(jarvis, 'AgentCore')\n"},
            {sh: "import jarvis\ndef f(load):\n    return load(jarvis, attr='AgentCore')\n"},
            {sh: "class C:\n    def m(self):\n        return [jarvis.AgentCore for _ in ()]\n"},
        ], check)

    def test_non_lazy_forms_add_no_edge(self):
        def check(text):
            self.assertEqual(_debts_in({"jarvis/face/service_host.py": text}), ([], []))
        each(self, [
            "from jarvis import agentcore\n",  # case variant: not served
            "from jarvis import contracts\n",
            "from jarvis.face import thing\n",
            "if TYPE_CHECKING:\n    from jarvis import AgentCore\n    import jarvis\n    jarvis.AgentCore\n",
            "X = 'AgentCore'\nY = 'jarvis.AgentCore'\n# from jarvis import AgentCore\n",
            "def f(x):\n    return x.agent_core\n",
        ], check)

    def test_lazy_table_matches_tree(self):
        """A new module-level __getattr__ or a new name served by jarvis.__getattr__ turns this red."""
        served = {}
        for name, path in module_map(ROOT).items():
            for fn in ast.parse(path.read_bytes()).body:
                if isinstance(fn, ast.FunctionDef) and fn.name == "__getattr__":
                    consts = {c.value for n in ast.walk(fn) if isinstance(n, ast.Compare)
                              for c in [n.left, *n.comparators] if isinstance(c, ast.Constant)}
                    imports = {(n.module, a.name) for n in ast.walk(fn) if isinstance(n, ast.ImportFrom)
                               for a in n.names} | {(a.name, None) for n in ast.walk(fn)
                                                    if isinstance(n, ast.Import) for a in n.names}
                    arg = fn.args.args[0].arg  # shape pin: only `if <arg> == "X": from M import X; return X` and a raise
                    shape = all(isinstance(s, ast.Raise) or _served_branch(s, arg) for s in fn.body)
                    served[name] = (consts, imports, shape)
        self.assertEqual({k: (set(v), {(m, n) for n, m in v.items()}, True) for k, v in LAZY.items()}, served)

    def test_shape_pin_rejects_other_branch_bodies(self):
        def branch(body):
            return ast.parse(f"def __getattr__(name):\n    if name == 'AgentCore':\n{body}").body[0].body[0]
        self.assertTrue(_served_branch(branch("        from jarvis.core import AgentCore\n        return AgentCore\n"), "name"))
        each(self, [
            "        import jarvis.core\n        return jarvis.core.AgentCore\n",
            "        from jarvis.core import AgentCore as A\n        return A\n",
            "        from .core import AgentCore\n        return AgentCore\n",
            "        from jarvis.core import AgentCore, X\n        return AgentCore\n",
            "        from jarvis.core import AgentCore\n        import jarvis.app\n        return AgentCore\n",
            "        from jarvis.core import AgentCore\n        return X\n",
            "        import importlib\n        return importlib.import_module('jarvis.core').AgentCore\n",
        ], lambda body: self.assertFalse(_served_branch(branch(body), "name")))


def _served_branch(s, arg):
    """`if <arg> == "X":` (no else) whose body is exactly `from <module> import X` then `return X`."""
    if not (isinstance(s, ast.If) and not s.orelse and isinstance(s.test, ast.Compare)
            and isinstance(s.test.left, ast.Name) and s.test.left.id == arg
            and [type(o) for o in s.test.ops] == [ast.Eq] and isinstance(s.test.comparators[0], ast.Constant)
            and len(s.body) == 2 and isinstance(s.body[0], ast.ImportFrom) and isinstance(s.body[1], ast.Return)):
        return False
    want, imp, ret = s.test.comparators[0].value, s.body[0], s.body[1].value
    return (imp.level == 0 and [(a.name, a.asname) for a in imp.names] == [(want, None)]
            and isinstance(ret, ast.Name) and ret.id == want)


class StaticLazyEdgeTests(unittest.TestCase):
    """N1GUARD1FIXCI F1: CI red (N6 guard, tests/test_conv_request.py:389) - ast.walk based import guards
    must still see jarvis -> each LAZY target, so the serving import is static (and function-local)."""

    def test_package_init_holds_static_import_of_each_lazy_target(self):
        for pkg, exports in LAZY.items():
            tree = ast.parse(module_map(ROOT)[pkg].read_bytes())
            walked = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
            top = {n.module for n in tree.body if isinstance(n, ast.ImportFrom)}
            self.assertLessEqual(set(exports.values()), walked)  # visible to ast.walk walkers
            self.assertEqual(set(exports.values()) & top, set())  # never at module level (no eager run)

    def test_serving_import_not_followed_by_n1_walker(self):
        init = "def __getattr__(name):\n    if name == 'AgentCore':\n        from jarvis.core import AgentCore\n        return AgentCore\n    raise AttributeError(name)\n"
        self.assertEqual(_debts_in({"jarvis/__init__.py": init, "jarvis/face/service_host.py": "import jarvis\n"}), ([], []))

    def test_other_imports_still_followed(self):
        def check(init):
            self.assertEqual(_debts_in({"jarvis/__init__.py": init, "jarvis/face/service_host.py": "import jarvis\n"}),
                             (["jarvis.core"], []))
        each(self, [
            "def f():\n    from jarvis.core import AgentCore\n",  # a non-serving function
            "from jarvis.core import AgentCore\n",  # module level
            "def __getattr__(name):\n    from . import core\n",  # relative form is not the exempt import
            "def __getattr__(name):\n    return 1\ndef __getattr__(name):\n    import jarvis.core\n",  # only the first def is exempt (fail-closed)
        ], check)
        self.assertEqual(_debts_in({"jarvis/__init__.py": "def __getattr__(name):\n    import jarvis.core, jarvis.app\n",
                                    "jarvis/face/service_host.py": "import jarvis\n"}), (["jarvis.app"], []))
        self.assertEqual(_debts_in({"jarvis/face/__init__.py": "def __getattr__(name):\n    from jarvis.core import X\n",
                                    "jarvis/face/service_host.py": ""}), (["jarvis.core"], []))  # not a LAZY package


class ModuleMapTests(unittest.TestCase):
    """N1GUARD1FIX2 F2: a package shadows a same-named module, so its imports are the ones scanned."""

    def test_package_wins_over_same_named_module(self):
        files = {"jarvis/face/x.py": "", "jarvis/face/x/__init__.py": "import jarvis.core\n",
                 "jarvis/face/service_host.py": "import jarvis.face.x\n"}
        self.assertEqual(_debts_in(files), (["jarvis.core"], []))
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, files)
            self.assertEqual(module_map(tmp)["jarvis.face.x"].name, "__init__.py")

    def test_module_without_package_kept(self):
        files = {"jarvis/face/x.py": "import jarvis.app\n", "jarvis/face/service_host.py": "import jarvis.face.x\n"}
        self.assertEqual(_debts_in(files), (["jarvis.app"], []))


def _child(code):
    """Run code in a fresh interpreter at the repo root; this process never imports jarvis."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=env, capture_output=True,
                         timeout=300, text=True, encoding="utf-8", errors="replace")
    return out.returncode, out.stdout.strip(), out.stderr[-400:]


_LOADED = 'print(sorted(m for m in ("jarvis.core", "jarvis.intent") if m in sys.modules))'


class LazyAgentCoreTests(unittest.TestCase):
    """N1GUARD1FIX F1: `import jarvis` runs no jarvis.core; the AgentCore re-export still resolves on use."""

    def test_service_host_import_loads_no_core(self):
        self.assertEqual(_child("import sys, jarvis.face.service_host\n" + _LOADED), (0, "[]", ""))

    def test_package_import_loads_no_core(self):
        self.assertEqual(_child("import sys, jarvis\n" + _LOADED), (0, "[]", ""))

    def test_from_jarvis_import_agentcore_still_works(self):
        code = ("import sys\nfrom jarvis import AgentCore\nimport jarvis.core\n"
                "print(AgentCore is jarvis.core.AgentCore, 'jarvis.core' in sys.modules)")
        self.assertEqual(_child(code), (0, "True True", ""))

    def test_attribute_and_star_import_resolve_agentcore(self):
        code = ("import jarvis, jarvis.core\nns = {}\nexec('from jarvis import *', ns)\n"
                "print(jarvis.AgentCore is jarvis.core.AgentCore, ns['AgentCore'] is jarvis.core.AgentCore)")
        self.assertEqual(_child(code), (0, "True True", ""))

    def test_string_imports_in_closure_are_pinned(self):
        """The walker's string-import blind spot: every such site in the closure is pinned here."""
        seen, errors = closure(ROOT, ENTRY)
        self.assertEqual(errors, [])
        paths, sites = module_map(ROOT), []
        for name in sorted(seen):
            for node in ast.walk(ast.parse(paths[name].read_bytes())):
                func = getattr(node, "func", None)
                called = getattr(func, "attr", None) or getattr(func, "id", None)
                if isinstance(node, ast.Call) and called in ("import_module", "__import__"):
                    arg = node.args[0] if node.args else None
                    sites.append((name, arg.value if isinstance(arg, ast.Constant) else ast.dump(arg)[:60] if arg else ""))
        self.assertEqual(sites, [])  # N1GUARD1FIXCI: the lazy export is a static import now

    def test_unknown_attribute_raises_and_loads_no_core(self):
        code = ("import sys, jarvis\nprint(hasattr(jarvis, 'NoSuchName'), hasattr(jarvis, 'agentcore'))\n"
                "try:\n    jarvis.NoSuchName\nexcept AttributeError as e:\n    print(type(e).__name__)\n" + _LOADED)
        self.assertEqual(_child(code), (0, "False False\nAttributeError\n[]", ""))


# Another module's tempfile.TemporaryDirectory(dir=tests/fixtures) while parallel runs overlap: untracked, a direct
# child folder named like a tempfile default (tmp + 8 of [a-z0-9_]) or a path inside it; a bare tmp* FILE stays
# reported (no trailing slash). Matched on the raw bytes, never on decoded text.
_TRANSIENT = re.compile(rb"\?\? tests/fixtures/tmp[a-z0-9_]{8}/[^\0]*")


def _entries(raw, *, shared=True):
    """Only a shared checkout can contain another module's transient fixture folder."""
    return [e.decode("utf-8", "replace") for e in raw.split(b"\0")
            if e and not (shared and _TRANSIENT.fullmatch(e))]


def _git(root, *args):
    # An inherited GIT_DIR or GIT_WORK_TREE overrides -C, even inside a fresh repo.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(["git", "-C", str(root), *args], env=env,
                          capture_output=True, check=True, timeout=60).stdout


def _git_status(root=None):
    shared = root is None  # test_brain_canary_out uses the no-argument checkout snapshot
    if shared:
        root = ROOT
    out = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    entries = _entries(out, shared=shared)

    def digest(entry):  # a rewrite of an already dirty or untracked file keeps its status line; its bytes change
        path = root / entry[3:]
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
    return sorted((e, digest(e)) for e in entries)


@contextlib.contextmanager
def _checked_repo(case):
    """Run the module's source scans, child imports and relative writes in the same private repo."""
    module = sys.modules[type(case).__module__]
    source = module.ROOT
    test_file = pathlib.Path(module.__file__).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp).resolve()
        _git(root, "init", "--quiet", "--template=")
        # Untracked sources have digests, so even a rewrite with unchanged porcelain is visible.
        for path in [test_file, *(source / "jarvis").rglob("*.py")]:
            target = root / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
        before = _git_status(root)
        with contextlib.chdir(root), mock.patch.object(module, "ROOT", root), \
                mock.patch.object(module, "__file__", str(root / test_file.relative_to(source))):
            yield root
        after = _git_status(root)
        case.assertEqual([e for e in after if e not in before], [])  # nothing new: tracked or untracked
        case.assertEqual([e for e in before if e not in after], [])  # nothing deleted or reverted


def _check_module_flows(case, min_classes):
    module = sys.modules[type(case).__module__]
    classes = [c for c in vars(module).values() if isinstance(c, type) and issubclass(c, unittest.TestCase)
               and c is not type(case)]
    case.assertGreaterEqual(len(classes), min_classes)  # a later class joins by itself
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c) for c in classes)
    with _checked_repo(case):
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        case.assertTrue(result.wasSuccessful(), (result.failures + result.errors)[:1])
        case.assertGreater(result.testsRun, 0)
        case.assertEqual(result.skipped, [])  # a skipped flow would prove nothing


class GitStatusTests(unittest.TestCase):
    """Negative 1: running every flow of this module leaves the private repository unchanged."""

    def test_module_flows_leave_git_status_unchanged(self):
        _check_module_flows(self, min_classes=7)

    def test_git_status_check_uses_temp_repo(self):
        checkout = ROOT
        with _checked_repo(self) as root:
            self.assertNotEqual(root, checkout)
            self.assertEqual(ROOT, pathlib.Path.cwd())
            self.assertEqual(ROOT, root)
            self.assertTrue((root / ".git").is_dir())
            self.assertIn("?? tests/test_n1_guard.py", dict(_git_status(root)))
        self.assertEqual(ROOT, checkout)
        self.assertFalse(root.exists())

    def test_neg_dirty_temp_repo_detected(self):
        checkout = ROOT
        with self.assertRaisesRegex(AssertionError, r"test_n1_guard\.py"):
            with _checked_repo(self) as root:
                self.assertNotEqual(root, checkout)
                (root / "tests/test_n1_guard.py").write_bytes(b"# changed\n")
        with self.assertRaisesRegex(AssertionError, "leaked"):
            with _checked_repo(self) as root:
                _write(root, {"tests/fixtures/tmpabcdefgh/leaked": "unexpected"})

    def test_filter_drops_only_another_modules_tmp_folder(self):  # parser rows: fed text, no git call
        def whole(raw):  # the unfiltered parse: nothing dropped
            return [x.decode("utf-8", "replace") for x in raw.split(b"\0") if x]
        ignored = [b"?? tests/fixtures/tmpabcdefgh/a.wav", b"?? tests/fixtures/tmpab_d0fgh/sub/x.json",
                   b"?? tests/fixtures/tmp0123_789/repo/", b"?? tests/fixtures/tmpabcdefgh/", b"?? tests/fixtures/tmpz_______/\xff.bin"]
        self.assertEqual(_entries(b"\0".join(ignored) + b"\0"), [])
        kept = [b"?? tests/fixtures/tmpX/a", b"?? tests/fixtures/tmpabcdefg/a", b"?? tests/fixtures/tmpabcdefghi/a",
                b"?? tests/fixtures/tmpABCDEFGH/a", "?? tests/fixtures/tmpabcdefgé/a".encode(), b"?? tests/fixtures/tmp-bcdefgh/a",
                b"?? tests/fixtures/tmpabcdefgh", b"?? tests/fixtures/data.json", b"?? tests/fixtures/",
                b" M tests/fixtures/tmpabcdefgh", b" M tests/fixtures/tmpabcdefgh/a", b"M  tests/fixtures/tmpabcdefgh/a",
                b" D tests/fixtures/tmpabcdefgh/a", b"A  tests/fixtures/tmpabcdefgh/a", b"!! tests/fixtures/tmpabcdefgh/a",
                b"?? tests/tmpabcdefgh/a", b"?? tmpabcdefgh/a", b"?? tests/fixtures/sub/tmpabcdefgh/a",
                b"?? tests/fixturesX/tmpabcdefgh/a", b"?? x/tests/fixtures/tmpabcdefgh/a", b"??  tests/fixtures/tmpabcdefgh/a",
                b"?? tests\\fixtures\\tmpabcdefgh\\a", b"?? tests/fixtures/tmpabcdefgh\\a", b"?? Tests/Fixtures/tmpabcdefgh/a"]
        each(self, kept, lambda e: self.assertEqual(_entries(e + b"\0"), whole(e)))
        mixed = b"\0".join(x for pair in zip(ignored, kept) for x in pair) + b"\0" + b"\0".join(kept[len(ignored):]) + b"\0"
        self.assertEqual(_entries(mixed), [e.decode("utf-8", "replace") for e in kept])  # order kept, only tmp dropped
        hostile = [str(v).encode("utf-8", "surrogatepass") for v in HOSTILE_TEXT + HOSTILE_PATH_PARTS]
        each(self, hostile, lambda p: self.assertEqual(_entries(b"?? tests/fixtures/" + p + b"\0"),
                                                       whole(b"?? tests/fixtures/" + p)))
        each(self, [b"", b"\0", b"\0\0"], lambda raw: self.assertEqual(_entries(raw), []))


if __name__ == "__main__":
    unittest.main()
