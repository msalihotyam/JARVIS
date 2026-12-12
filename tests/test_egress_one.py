"""EGRESSONE1: egress_render (scan exactly the bytes that are sent) and the static sender guard.

Fakes and temp dirs only; no network, no client, never the live DB or the real talk folder.
"""
import copy
import dataclasses
import re
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from jarvis import egress_one, talk_redact
from tests.adversarial import HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]
NAME = "send" + "Message"  # built so this file never trips its own scanner
GRANDFATHERED = frozenset({
    "jarvis/talk_tg_wire.py",
    "jarvis/telegram_client.py",
    "jarvis/telegram_out.py",
})
_IMPORT = re.compile(
    r"^[ \t]*(?:import\s+jarvis\.egress_one\b"
    r"|from\s+jarvis\.egress_one\s+import\b"
    r"|from\s+jarvis\s+import\s+[^#\n]*\begress_one\b"
    r"|from\s+\.\s*egress_one\s+import\b"
    r"|from\s+\.\s+import\s+[^#\n]*\begress_one\b)", re.M)


def scan_senders(root, grandfathered=GRANDFATHERED):
    """Problems under root/jarvis: a file naming the send method without the import,
    or a grandfathered file that no longer names it. Returns sorted 'path: why' lines."""
    root = Path(root)
    problems = []
    seen = set()
    for path in sorted((root / "jarvis").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        names = NAME in text
        if names:
            seen.add(rel)
        if names and rel not in grandfathered and not _IMPORT.search(text):
            problems.append(rel + ": names " + NAME + " without importing jarvis.egress_one")
    for rel in sorted(set(grandfathered) - seen):
        problems.append(rel + ": grandfathered but no longer names " + NAME)
    return problems


class Sub(str):
    pass


def f3_texts():
    # CDX-WIRECARD2AFIX F3 shape: clean as a whole, flagged once cut after "token" + ellipsis.
    head = "a" * 4090
    return head + "token xyz" + "z" * 50, head + "token…"


class RenderTests(unittest.TestCase):
    def test_clean_text_is_exact_utf8(self):
        for text in ("merhaba", "şğüöçı İ 🙂 ok\nline2"):
            r = egress_one.egress_render(text)
            self.assertIsInstance(r, egress_one.Rendered)
            self.assertEqual((r.verdict, r.kinds, r.data), ("clean", (), text.encode("utf-8")))

    def test_secret_marker_is_held_with_empty_data(self):
        r = egress_one.egress_render("password: hunter2")
        self.assertIsInstance(r, egress_one.Rendered)
        self.assertEqual((r.verdict, r.data), ("held", b""))
        self.assertTrue(r.kinds)
        self.assertNotIn(b"hunter2", repr(r).encode())

    def test_f3_truncated_final_text_is_held(self):
        full, final = f3_texts()
        self.assertFalse(talk_redact.redact(full).flagged)  # the pre-cut scan is clean
        self.assertTrue(talk_redact.redact(final).flagged)  # the sent text is not
        r = egress_one.egress_render(final)
        self.assertEqual((r.verdict, r.data), ("held", b""))

    def test_scans_the_object_it_encodes(self):
        seen = []
        real = talk_redact.redact

        def spy(text):
            seen.append(text)
            return real(text)

        # edge whitespace: a strip or normalise before the scan would hand the scanner another object
        for text in ("x" * 10, "  edge text \n", "\tlead", "trail\r\n", " nbsp ", "é nfd "):
            seen.clear()
            with self.subTest(text=repr(text)):
                with mock.patch.object(talk_redact, "redact", spy):
                    r = egress_one.egress_render(text)
                self.assertEqual(len(seen), 1)
                self.assertIs(seen[0], text)
                self.assertEqual(r.data, text.encode("utf-8"))

    def test_equal_but_distinct_detector_text_is_refused(self):
        # identity, not equality: the detector must return the very object it scanned
        for text in ("hello world", "  edge \n"):
            twin = "".join(list(text))
            self.assertTrue(twin == text and twin is not text)
            with self.subTest(text=repr(text)):
                with mock.patch.object(talk_redact, "redact",
                                       return_value=talk_redact.RedactResult(twin, False, ())):
                    self.assertEqual(egress_one.egress_render(text), egress_one.Refused("redaction_failed"))

    def test_refused_inputs(self):
        cap = egress_one.TEXT_CAP
        cases = (
            (None, "not_text"), (b"abc", "not_text"), (5, "not_text"), (["a"], "not_text"),
            ("", "empty_text"), (" \n\t", "empty_text"),
            ("a" * (cap + 1), "text_too_long"), ("\U0001F642" * (cap // 2 + 1), "text_too_long"),
            ("ab\ud800cd", "bad_encoding"), ("\udfff", "bad_encoding"),
            (Sub("abc"), "not_text"), (Sub(""), "not_text"),
            ("a" * (cap - 1) + "\U0001F642", "text_too_long"),  # 4095 + 2 UTF-16 units
        )
        for value, reason in cases:
            with self.subTest(value=repr(value)[:40]):
                self.assertEqual(egress_one.egress_render(value), egress_one.Refused(reason))
        # exact UTF-16 boundary: 4096 units is clean whether BMP, astral or mixed
        for value in ("a" * cap, "\U0001F642" * (cap // 2), "a" * (cap - 2) + "\U0001F642"):
            with self.subTest(units=len(value.encode("utf-16-le")) // 2, chars=len(value)):
                r = egress_one.egress_render(value)
                self.assertEqual((r.verdict, r.data), ("clean", value.encode("utf-8")))

    def test_hostile_text_never_raises(self):
        def check(value):
            r = egress_one.egress_render(value)
            self.assertIsInstance(r, (egress_one.Rendered, egress_one.Refused))
            if isinstance(r, egress_one.Rendered) and r.verdict == "held":
                self.assertEqual(r.data, b"")

        each(self, HOSTILE_TEXT, check)

    def test_detector_failures_are_refused(self):
        for bad in (
            mock.Mock(side_effect=RuntimeError("boom")),
            mock.Mock(side_effect=RecursionError()),
            mock.Mock(return_value=talk_redact.Refusal("redaction_failed")),
            mock.Mock(return_value=None),
            mock.Mock(return_value=types.SimpleNamespace(text="ok", flagged=False, kinds=())),
            mock.Mock(return_value=talk_redact.RedactResult("changed", False, ())),
            mock.Mock(return_value=talk_redact.RedactResult("ok", True, ())),
        ):
            with self.subTest(bad=bad):
                with mock.patch.object(talk_redact, "redact", bad):
                    self.assertEqual(egress_one.egress_render("ok"), egress_one.Refused("redaction_failed"))

    def test_rendered_only_from_the_helper(self):
        for args in ((b"x", "clean", ()), (b"", "held", ("credential",))):
            with self.subTest(args=args):
                with self.assertRaises(TypeError):
                    egress_one.Rendered(*args)
        r = egress_one.egress_render("hello")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            r.data = b"other"

    def test_copy_paths_cannot_keep_the_seal(self):
        # CDX F1: replace() must not carry the seal onto unscanned bytes or a held->clean flip
        clean = egress_one.egress_render("hello")
        held = egress_one.egress_render("password: hunter2")
        self.assertEqual((clean.verdict, held.verdict), ("clean", "held"))
        replacers = [dataclasses.replace]
        if hasattr(copy, "replace"):
            replacers.append(copy.replace)
        for rep in replacers:
            for src, changes in ((clean, {"data": b"unscanned"}), (held, {"verdict": "clean"}),
                                 (held, {"data": b"secret", "verdict": "clean", "kinds": ()}),
                                 (clean, {"kinds": ("credential",)}), (clean, {})):
                with self.subTest(rep=rep.__module__, changes=changes):
                    with self.assertRaises(TypeError):
                        rep(src, **changes)
        self.assertNotIn("_seal", [f.name for f in dataclasses.fields(egress_one.Rendered)])
        self.assertIsNone(getattr(clean, "_seal", None))  # nothing stored on the instance to copy


class SenderGuardTests(unittest.TestCase):
    def test_repo_grandfathered_set_is_exact(self):
        self.assertEqual(scan_senders(ROOT), [])

    def test_negative_fixture_without_import_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "jarvis"
            pkg.mkdir()
            (pkg / "old.py").write_text('M = "' + NAME + '"\n', encoding="utf-8")
            (pkg / "bad.py").write_text('M = "' + NAME + '"\n', encoding="utf-8")
            (pkg / "good.py").write_text(
                "from jarvis import egress_one\nM = '" + NAME + "'\n", encoding="utf-8")
            (pkg / "good2.py").write_text(
                "import jarvis.egress_one\nM = '" + NAME + "'\n", encoding="utf-8")
            (pkg / "plain.py").write_text("X = 1\n", encoding="utf-8")
            problems = scan_senders(tmp, frozenset({"jarvis/old.py"}))
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("jarvis/bad.py"))

    def test_comment_or_string_import_does_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "jarvis"
            pkg.mkdir()
            (pkg / "sneaky.py").write_text(
                "# import jarvis.egress_one\nM = '" + NAME + "'\n", encoding="utf-8")
            self.assertEqual(len(scan_senders(tmp, frozenset())), 1)

    def test_stale_grandfathered_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "jarvis"
            pkg.mkdir()
            (pkg / "a.py").write_text("X = 1\n", encoding="utf-8")
            problems = scan_senders(tmp, frozenset({"jarvis/a.py", "jarvis/gone.py"}))
        self.assertEqual(len(problems), 2)
        self.assertTrue(all("no longer names" in p for p in problems))

    def test_nested_package_is_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = Path(tmp) / "jarvis" / "face"
            sub.mkdir(parents=True)
            (sub / "x.py").write_text("M = '" + NAME + "'\n", encoding="utf-8")
            problems = scan_senders(tmp, frozenset())
        self.assertEqual(len(problems), 1)
        self.assertIn("jarvis/face/x.py", problems[0])


# Exact allowlists: a denylist misses relative, private (_io, nt, _socket, _sqlite3) and re-exported names.
RENDER_CHAIN_IMPORTS = {
    "jarvis/egress_one.py": {
        "dataclasses", "dataclasses.InitVar", "dataclasses.dataclass", "jarvis", "jarvis.talk_redact"},
    "jarvis/talk_redact.py": {
        "dataclasses", "dataclasses.dataclass", "functools", "functools.lru_cache", "re",
        "unicodedata", "jarvis.contracts", "jarvis.contracts.redact_credentials"},
}
DYNAMIC_NAMES = frozenset({
    "open", "__import__", "importlib", "eval", "exec", "compile", "getattr", "setattr",
    "globals", "locals", "vars", "__builtins__", "breakpoint", "input",
})
PROTECTED_TEXTS = (
    "data\\jarvis.db", "DATA/JARVIS.DB", "~/.jarvis/token", "C:\\Users\\x\\.jarvis\\cfg",
    ".env", ".env.local", "open('data/jarvis.db')",
)
# Child process (-B: no bytecode writes): the audit hook goes in BEFORE the render chain is
# imported (CDX F7), so the package import, jarvis.contracts and below, and the first render
# (lazy codec imports) are observed. That phase may raise only module-loader events, opening
# read-only .py/.pyc under jarvis/ or the Python install; the second render raises none.
AUDIT_CHILD = """
import json, os, sys
texts = json.loads(sys.stdin.read())
root = os.path.normcase(os.path.realpath(sys.argv[1]))
seen, on = [], [True]
sys.addaudithook(lambda event, args: on[0] and seen.append((event, args)))
sys.path.insert(0, root)
from jarvis import egress_one
for t in texts:
    egress_one.egress_render(t)
warm = len(seen)
out = [egress_one.egress_render(t) for t in texts]
on[0] = False
LOADER = {"import", "exec", "compile", "marshal.loads", "builtins.id", "object.__getattr__",
          "object.__setattr__", "sys._getframemodulename", "open", "os.listdir"}
code = [os.path.join(root, "jarvis")] + [os.path.normcase(os.path.realpath(p)) for p in
        {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix}]
def under(p):
    return any(p == c or p.startswith(c + os.sep) for c in code)
def bad(event, args):
    if event not in LOADER:
        return event
    if event in ("open", "os.listdir"):
        p = os.path.normcase(os.path.realpath(os.fspath(args[0])))
        if event == "os.listdir" and p == root:
            return None  # the sys.path entry itself
        if not under(p):
            return event + " " + p[-80:]
        if event == "open" and (args[1] not in ("r", "rb") or not p.endswith((".py", ".pyc"))):
            return event + " " + p[-80:] + " " + str(args[1])
    return None
print(json.dumps({
    "import_phase": sorted({b for b in (bad(e, a) for e, a in seen[:warm]) if b}),
    "loaded": sorted({os.path.basename(str(a[0])) for e, a in seen[:warm] if e == "open"}),
    "events": [e for e, _ in seen[warm:]],
    "verdicts": [getattr(r, "verdict", "refused") for r in out]}))
"""


def _tree(rel):
    import ast
    return ast.parse((ROOT / rel).read_text(encoding="utf-8"))


def _imports(rel):
    import ast
    names = set()
    for node in ast.walk(_tree(rel)):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            # relative names resolve against the jarvis package, so "from . import x" is jarvis.x
            base = ".".join(filter(None, ["jarvis"] * bool(node.level) + [node.module]))
            names.add(base)
            names.update(base + "." + a.name for a in node.names)
    return names


class NegativeTests(unittest.TestCase):
    """Spec NEG items, each a named test (EGRESSONE1R2 ön tarama F1)."""

    def test_render_chain_imports_no_network_client_model_or_auth_module(self):
        # NEG no network / client / model / auth call: only the allowlisted names are importable.
        for rel, allowed in RENDER_CHAIN_IMPORTS.items():
            with self.subTest(rel=rel):
                self.assertEqual(_imports(rel), allowed)

    def test_relative_import_resolves_into_the_package(self):
        import ast
        with mock.patch(f"{__name__}._tree", return_value=ast.parse("from . import telegram_out")):
            self.assertEqual(_imports("x.py"), {"jarvis", "jarvis.telegram_out"})

    def test_render_chain_has_no_dynamic_import_exec_open_or_dunder_access(self):
        import ast
        for rel in RENDER_CHAIN_IMPORTS:
            with self.subTest(rel=rel):
                nodes = list(ast.walk(_tree(rel)))
                used = {n.id for n in nodes if isinstance(n, ast.Name)} & DYNAMIC_NAMES
                dunder = {n.attr for n in nodes
                          if isinstance(n, ast.Attribute) and n.attr.startswith("__")}
                self.assertEqual((used, dunder), (set(), set()))

    def test_render_opens_no_file_socket_db_or_process(self):
        # NEG data\jarvis.db, ~\.jarvis, .env* never opened; no network call, even when the text names them.
        import json
        import subprocess
        import sys
        texts = list(PROTECTED_TEXTS) + ["hello", "password: hunter2"]
        proc = subprocess.run(
            [sys.executable, "-B", "-c", AUDIT_CHILD, str(ROOT)], input=json.dumps(texts),
            capture_output=True, text=True, encoding="utf-8", timeout=120, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        got = json.loads(proc.stdout)
        self.assertEqual(got["import_phase"], [])
        # the hook really saw the chain load (it was installed before the import)
        for name in ("egress_one", "talk_redact", "contracts"):
            self.assertTrue(any(n.startswith(name + ".") for n in got["loaded"]), name)
        self.assertEqual(got["events"], [])
        self.assertEqual(got["verdicts"], ["clean"] * len(PROTECTED_TEXTS) + ["clean", "held"])

    def test_sender_scan_reads_only_jarvis_sources(self):
        # NEG (test side): the guard scan reads repo sources only, never data/, ~/.jarvis, .env*, *.db.
        real = Path.read_text
        read = []

        def spy(self, *a, **k):
            read.append(Path(self).resolve())
            return real(self, *a, **k)

        with mock.patch.object(Path, "read_text", spy):
            scan_senders(ROOT)
        pkg = (ROOT / "jarvis").resolve()
        self.assertTrue(read)
        for p in read:
            low = p.as_posix().lower()
            self.assertTrue(p.is_relative_to(pkg) and p.suffix == ".py", str(p)[:80])
            self.assertNotIn("/.jarvis/", low)
            self.assertFalse(p.name.startswith(".env") or p.suffix == ".db", str(p)[:80])


if __name__ == "__main__":
    unittest.main()
