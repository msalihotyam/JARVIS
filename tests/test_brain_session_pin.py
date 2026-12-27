"""BRAINALIGN1: one source for the brain tool names, and a pinned session argv."""

import ast
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_session as bs
from jarvis import brain_tools as bt
from tests.adversarial import each

TMP = "<TMP>"
BUILTINS = ("Bash", "Write", "Edit", "MultiEdit", "Read", "Glob", "Grep", "WebFetch", "WebSearch", "Task", "NotebookEdit")
BANNED_PARTS = ("dangerously", "bypassPermissions", "skip-permissions", "add-dir")
TOOL_FLAGS = ("--tools", "--allowedTools", "--mcp-config")  # every value that enables or allows a tool
# Golden argv for the minimal config below. A flag change must edit this list on purpose.
GOLDEN = [
    TMP + "\\claude.exe", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
    "--tools", "", "--setting-sources", "", "--strict-mcp-config",
    "--mcp-config", '{"mcpServers":{"jarvis_brain":{"command":"' + TMP + '\\\\python.exe","args":[]}}}',
    "--permission-mode", "dontAsk",
    "--allowedTools", "mcp__jarvis_brain__read_file,mcp__jarvis_brain__list_dir,mcp__jarvis_brain__search,"
                      "mcp__jarvis_brain__propose,mcp__jarvis_brain__view_attachment,mcp__jarvis_brain__read_document,"
                      "mcp__jarvis_brain__web_search,mcp__jarvis_brain__ask_command,mcp__jarvis_brain__write_output",
    "--disable-slash-commands", "--no-chrome", "--no-session-persistence",
    "--max-turns", "8", "--max-budget-usd", "1.0000", "--model", "opus",
    # persona row (N5PERSONA1ARGV): the CLI reads the versioned file itself; only its constant path is in argv
    "--append-system-prompt-file", str(Path(bs.__file__).with_name("brain_persona.md")),
    # formats row (CHARTPROMPT1): a second appended file after the persona; only its constant path is in argv
    "--append-system-prompt-file", str(Path(bs.__file__).with_name("brain_formats.md")),
]


def violations(argv, tmp):
    """Every pin rule the argv breaks; [] when it is the pinned command."""
    out = []
    for name in bs.ALLOWED_TOOLS:
        if sum(part.count(name) for part in argv) != 1:
            out.append("allowed_count:" + name)
    values = [argv[i + 1] for i, part in enumerate(argv[:-1]) if part in TOOL_FLAGS]
    out += ["builtin:" + b for b in BUILTINS if any(b in value for value in values)]
    out += ["banned:" + p for p in BANNED_PARTS if any(p in part for part in argv)]
    configs = [argv[i + 1] for i, part in enumerate(argv[:-1]) if part == "--mcp-config"]
    try:
        servers = [json.loads(c)["mcpServers"] for c in configs]
    except (ValueError, KeyError, TypeError):
        servers = []
    if len(servers) != 1 or list(servers[0]) != [bs.TOOL_SERVER_NAME]:
        out.append("tool_servers")
    escaped = json.dumps(tmp)[1:-1]
    if [part.replace(escaped, TMP).replace(tmp, TMP) for part in argv] != GOLDEN:
        out.append("golden")
    return out


class PinTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "repo").mkdir()
        config = bs.BrainConfig(command=str(self.tmp / "claude.exe"), root=str(self.tmp / "repo"), model="opus",
                                tool_server_command=str(self.tmp / "python.exe"))
        command = bs.build(config, {"SYSTEMROOT": "C:\\Windows"})
        self.assertIs(type(command), bs.BrainCommand, command)
        self.argv = list(command.argv)

    def test_pinned_argv_breaks_no_rule(self):
        self.assertEqual(violations(self.argv, str(self.tmp)), [])

    def test_each_rule_catches_its_drift(self):
        allowed = self.argv.index("--allowedTools") + 1
        tools = self.argv.index("--tools") + 1
        mcp = self.argv.index("--mcp-config") + 1
        two = json.dumps({"mcpServers": {bs.TOOL_SERVER_NAME: {}, "other": {}}})
        cases = [
            (self.argv + ["--extra"], "golden"),
            (self.argv + ["--dangerously-skip-permissions"], "banned:dangerously"),
            (self.argv + ["--permission-mode", "bypassPermissions"], "banned:bypassPermissions"),
            (self.argv + ["--add-dir", "C:\\"], "banned:add-dir"),
            (self.argv[:tools] + ["Bash"] + self.argv[tools + 1:], "builtin:Bash"),
            (self.argv[:allowed] + [self.argv[allowed] + ",WebFetch"] + self.argv[allowed + 1:], "builtin:WebFetch"),
            (self.argv[:allowed] + [self.argv[allowed] + "," + bs.ALLOWED_TOOLS[0]] + self.argv[allowed + 1:],
             "allowed_count:" + bs.ALLOWED_TOOLS[0]),
            (self.argv[:mcp] + [two] + self.argv[mcp + 1:], "tool_servers"),
            (self.argv + ["--mcp-config", self.argv[mcp]], "tool_servers"),
        ]
        for argv, rule in cases:
            with self.subTest(rule=rule, tail=argv[-1][:80]):
                self.assertIn(rule, violations(argv, str(self.tmp)))
        self.assertEqual(violations(self.argv, str(self.tmp)), [])


class SingleSourceTest(unittest.TestCase):
    def test_names_come_from_brain_tools(self):
        self.assertIs(bs.TOOL_NAMES, bt.TOOL_NAMES)
        self.assertEqual(bs.ALLOWED_TOOLS, tuple(f"mcp__{bs.TOOL_SERVER_NAME}__{n}" for n in bt.TOOL_NAMES))
        self.assertIn("propose", bs.TOOL_NAMES)

    def test_imports_only_tool_names_from_brain_tools(self):
        tree = ast.parse(Path(bs.__file__).read_text(encoding="utf-8"))
        imports = [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                   and "brain_tools" in ast.unparse(n)]
        self.assertEqual(imports, ["from jarvis.brain_tools import TOOL_NAMES"])

    def test_fresh_import_follows_patched_names(self):
        names = ("read_file", "list_dir", "search", "propose", "fifth")
        spec = importlib.util.spec_from_file_location("brain_session_fresh", bs.__file__)
        fresh = importlib.util.module_from_spec(spec)  # not in sys.modules: the real module stays untouched
        with mock.patch.object(bt, "TOOL_NAMES", names):
            spec.loader.exec_module(fresh)
        self.assertIs(fresh.TOOL_NAMES, names)
        self.assertEqual(fresh.ALLOWED_TOOLS, tuple(f"mcp__jarvis_brain__{n}" for n in names))
        self.assertIs(bs.TOOL_NAMES, bt.TOOL_NAMES)

    def test_config_naming_any_other_tool_refused(self):
        tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        base = dict(command=str(tmp / "claude.exe"), root=str(tmp), model="opus",
                    tool_server_command=str(tmp / "python.exe"))
        self.assertIs(type(bs.build(bs.BrainConfig(**base), {})), bs.BrainCommand)  # refusal below is the name's
        asks = ["write_proposal", "fifth", "mcp__jarvis_brain__write_proposal", "mcp__jarvis_brain__fifth", *BUILTINS]
        for field in ("builtin_tools", "extra_tool_servers"):
            each(self, asks, lambda name: self.assertIs(
                type(bs.build(bs.BrainConfig(**base, **{field: (name,)}), {})), bs.Refused, name))

    def test_no_typed_out_names_in_session_source(self):
        tree = ast.parse(Path(bs.__file__).read_text(encoding="utf-8"))
        literals = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and type(n.value) is str}
        self.assertEqual(literals & {*bt.TOOL_NAMES, "write_proposal"}, set())

    def test_old_name_nowhere_under_jarvis(self):
        package = Path(bs.__file__).parent
        hits = [str(p.relative_to(package)) for p in package.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts and b"write_proposal" in p.read_bytes()]
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
