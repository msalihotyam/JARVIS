"""CODEMAP1: scripts/code_map.py maps a tree by parsing only, deterministically."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import code_map  # noqa: E402

# Compactness guard for lanes reading MAP.md; raised 29 Nov from 2500 when main reached 2498.
MAX_MAP_LINES = 4000

FIXTURE = {
    "pkg/__init__.py": '"""Pkg doc.\n\nMore."""\n',
    "pkg/a.py": (
        '"""Module A."""\nimport os\nfrom . import b\n\n\nclass A(Base):\n    """The A."""\n\n'
        "    def hidden(self):\n        pass\n\n\nclass _Private:\n    pass\n\n\n"
        'def f(x, y=1) -> int:\n    """Does f.\n\n    Long."""\n    return x\n\n\n'
        "async def g(*a, k: str = 'v'):\n    pass\n\n\ndef _h():\n    pass\n"
    ),
    "pkg/b.py": "import pkg.a\nfrom pkg.sub.c import thing\n",
    "pkg/sub/c.py": "from ..a import f\nthing = f\n",
    "tools/t.py": "import pkg.a\nimport tools.tools_x\nimport json\n",
    "tools/tools_x.py": '"""X."""\n',
}

# Documented and undocumented symbols, functions before classes, a "|" inside a signature.
MIXED = (
    "def z(p: int | None):\n    pass\n\n\nclass Y(Base):\n    pass\n\n\nclass X:\n    pass\n\n\n"
    'def w():\n    """W doc."""\n\n\ndef v() -> str:\n    pass\n'
)


def make(tmp: Path, files: dict) -> None:
    for rel, text in files.items():
        p = tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8"))


class CodeMapTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.src = self.tmp / "src"
        make(self.src, FIXTURE)

    def test_fixture_maps_to_expected_lines_and_edges(self):
        data = code_map.build(self.src, ("pkg", "tools"))
        lines = code_map.render(data).splitlines()
        for want in (
            "modules: 6  unparsed: 0",
            "## pkg/",
            "- pkg/__init__.py [3] Pkg doc.",
            "- pkg/a.py [29] Module A.",
            "  imports: pkg/b.py",
            "  class A(Base) @6 - The A.",
            "  def f(x, y=1) -> int @17 - Does f.",
            "  no doc: async def g(*a, k: str='v') @24",
            "## pkg/sub/",
            "  imports: pkg/a.py",
            "## tools/",
            "  imports: pkg/a.py, tools/tools_x.py",
        ):
            self.assertIn(want, lines)
        self.assertFalse([ln for ln in lines if "_Private" in ln or "_h(" in ln or "hidden" in ln])
        mods = data["modules"]
        self.assertEqual(mods["pkg/a.py"]["imported_by"], ["pkg/b.py", "pkg/sub/c.py", "tools/t.py"])
        self.assertEqual(mods["pkg/b.py"]["imports"], ["pkg/a.py", "pkg/sub/c.py"])
        self.assertEqual(mods["pkg/b.py"]["imported_by"], ["pkg/a.py"])
        self.assertEqual(mods["tools/tools_x.py"]["imported_by"], ["tools/t.py"])

    def _blocks(self, text):
        """path -> the lines of that module's block, head line first."""
        blocks, cur = {}, None
        for ln in text.splitlines():
            if ln.startswith("- "):
                cur = blocks.setdefault(ln.split()[1], [])
            elif not ln.startswith("  "):
                cur = None
            if cur is not None:
                cur.append(ln)
        return blocks

    def _check_every_symbol(self, root, out, roots):
        code_map.write(root, out, roots)
        mods = json.loads((out / "map.json").read_bytes())["modules"]
        blocks = self._blocks((out / "MAP.md").read_bytes().decode("utf-8"))
        for rel, mod in mods.items():
            symbols = mod["classes"] + mod["functions"]
            want = [f"  {s['signature']} @{s['line']} - {s['doc']}" for s in symbols if s["doc"]]
            bare = [f"{s['signature']} @{s['line']}" for s in symbols if not s["doc"]]
            if bare:
                want.append("  no doc: " + " | ".join(bare))
            got = [ln for ln in blocks[rel][1:] if not ln.startswith("  imports: ")]
            self.assertTrue(got == want, f"{rel}: {str(got)[:80]}")
        return mods

    def test_neg_no_symbol_is_lost(self):
        make(self.src, {"pkg/mix.py": MIXED})
        mods = self._check_every_symbol(self.src, self.tmp / "fix", ("pkg", "tools"))
        self.assertEqual([len(mods["pkg/mix.py"][k]) for k in ("classes", "functions")], [2, 3])
        # by hand: classes first, then functions, source order; a "|" inside a signature stays
        text = (self.tmp / "fix" / "MAP.md").read_bytes().decode("utf-8")
        self.assertEqual(self._blocks(text)["pkg/mix.py"], [
            "- pkg/mix.py [18]",
            "  def w() @13 - W doc.",
            "  no doc: class Y(Base) @5 | class X @9 | def z(p: int | None) @1 | def v() -> str @17",
        ])
        self._check_every_symbol(ROOT, self.tmp / "real", code_map.ROOTS)

    def test_neg_a_symbol_with_a_doc_keeps_its_own_line(self):
        make(self.src, {"pkg/mix.py": MIXED})
        text = code_map.render(code_map.build(self.src, ("pkg", "tools")))
        lines = text.splitlines()
        for want in ("  class A(Base) @6 - The A.", "  def f(x, y=1) -> int @17 - Does f.", "  def w() @13 - W doc."):
            self.assertEqual(lines.count(want), 1)
        self.assertEqual([ln for ln in lines if "no doc: " in ln and ("def w(" in ln or "def f(" in ln or "class A(" in ln)], [])

    def test_a_module_with_only_documented_symbols_has_no_such_line(self):
        make(self.src, {"pkg/full.py": 'class C:\n    """C doc."""\n\n\ndef d():\n    """D doc."""\n'})
        text = code_map.render(code_map.build(self.src, ("pkg", "tools")))
        self.assertEqual(self._blocks(text)["pkg/full.py"],
                         ["- pkg/full.py [6]", "  class C @1 - C doc.", "  def d() @5 - D doc."])
        self.assertEqual(self._blocks(text)["tools/tools_x.py"], ["- tools/tools_x.py [1] X."])  # no symbol at all
        self.assertIn(" / no doc: signature @line | ", text.splitlines()[2])

    def test_syntax_error_is_listed_and_does_not_stop_the_rest(self):
        make(self.src, {"pkg/bad.py": "def broken(:\n    pass\n"})
        data = code_map.build(self.src, ("pkg", "tools"))
        self.assertEqual([u["path"] for u in data["unparsed"]], ["pkg/bad.py"])
        self.assertIn("pkg/a.py", data["modules"])
        self.assertNotIn("pkg/bad.py", data["modules"])
        self.assertTrue([ln for ln in code_map.render(data).splitlines() if ln.startswith("- pkg/bad.py [2] UNPARSED:")])

    def test_two_runs_are_byte_identical_and_only_out_is_written(self):
        before = sorted(p.relative_to(self.src).as_posix() for p in self.src.rglob("*"))
        outs = []
        for name in ("o1", "o2"):
            code_map.write(self.src, self.tmp / name, ("pkg", "tools"))
            outs.append({n: (self.tmp / name / n).read_bytes() for n in ("MAP.md", "map.json")})
        self.assertEqual(outs[0], outs[1])
        self.assertEqual(before, sorted(p.relative_to(self.src).as_posix() for p in self.src.rglob("*")))
        self.assertEqual(json.loads(outs[0]["map.json"])["version"], 1)

    def test_subpackage_between_top_level_files_keeps_each_heading_once(self):
        # "pkg/sub/c.py" sorts between "pkg/b.py" and "pkg/z_last.py" by full path
        make(self.src, {"pkg/z_last.py": "", "pkg/sub/__init__.py": "", "pkg/sub/zz.py": "", "pkg/bad.py": "def x(:\n"})
        text = code_map.render(code_map.build(self.src, ("pkg", "tools")))
        heads = [ln for ln in text.splitlines() if ln.startswith("## ")]
        self.assertEqual(heads, ["## pkg/", "## pkg/sub/", "## tools/"])
        paths = [ln.split()[1] for ln in text.splitlines() if ln.startswith("- ")]
        self.assertEqual(paths, [
            "pkg/__init__.py", "pkg/a.py", "pkg/b.py", "pkg/bad.py", "pkg/z_last.py",
            "pkg/sub/__init__.py", "pkg/sub/c.py", "pkg/sub/zz.py", "tools/t.py", "tools/tools_x.py"])
        self.assertEqual(text, code_map.render(code_map.build(self.src, ("pkg", "tools"))))

    def test_real_tree_maps_and_map_is_compact(self):
        text, data = code_map.write(ROOT, self.tmp / "real")
        heads = [ln for ln in text.splitlines() if ln.startswith("## ")]
        self.assertEqual(len(heads), len(set(heads)))
        self.assertEqual(text, code_map.render(code_map.build(ROOT)))
        self.assertEqual(data["unparsed"], [])
        self.assertIn("jarvis/core.py", data["modules"])
        self.assertIn("scripts/code_map.py", data["modules"])
        self.assertLess(len(text.splitlines()), MAX_MAP_LINES)


if __name__ == "__main__":
    unittest.main()
