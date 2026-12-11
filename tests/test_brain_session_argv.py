"""BRAINARGV1: the brain session's final argv has no built-in tool, no other tool server and no bypass."""

import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from jarvis import brain_session as bs
from jarvis.brain_port import METERED_ENV
from jarvis.brain_tools import TOOL_NAMES
from tests.adversarial import each

BUILTINS = ("Bash", "Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob", "Grep",
            "WebFetch", "WebSearch", "Task", "TodoWrite")
# Recomputed here, not read from the builder, so a changed ALLOWED_TOOLS cannot pass by itself.
EXPECTED_ALLOWED = tuple(f"mcp__jarvis_brain__{name}" for name in TOOL_NAMES)
# Computed here, not from the builder, so an empty or swapped persona path is a hole.
PERSONA_FILE = str(Path(__file__).resolve().parents[1] / "jarvis" / "brain_persona.md")
FORMATS_FILE = str(Path(__file__).resolve().parents[1] / "jarvis" / "brain_formats.md")  # CHARTPROMPT1
VALUE_FLAGS = frozenset(("--input-format", "--output-format", "--tools", "--setting-sources", "--mcp-config",
                         "--permission-mode", "--allowedTools", "--resume", "--max-turns", "--max-budget-usd",
                         "--model", "--effort", "--append-system-prompt-file"))
BARE_FLAGS = frozenset(("-p", "--verbose", "--strict-mcp-config", "--disable-slash-commands",
                        "--no-chrome", "--no-session-persistence"))  # --safe-mode is unknown: it drops the server
ONCE = ("-p", "--setting-sources", "--disable-slash-commands", "--tools", "--allowedTools", "--mcp-config",
        "--strict-mcp-config", "--permission-mode")  # the prompt files are checked as one exact list below


def holes(argv):
    """Every reason this argv could give the session more than the brain tool server; [] = closed."""
    found, seen, i = [], {}, 1
    argv = list(argv)
    while i < len(argv):  # every item is a known flag or the one value of the value flag before it
        item = argv[i]
        if item in VALUE_FLAGS:
            if i + 1 >= len(argv) or argv[i + 1].startswith("-"):
                found.append(f"no_value:{item}")
                i += 1
                continue
            seen.setdefault(item, []).append(argv[i + 1])
            i += 2
        elif item in BARE_FLAGS:
            seen.setdefault(item, []).append(None)
            i += 1
        else:
            found.append(f"unknown:{item[:40]}")
            i += 1
    for flag in ONCE:
        if len(seen.get(flag, ())) != 1:
            found.append(f"count:{flag}={len(seen.get(flag, ()))}")
    if seen.get("--tools") and seen["--tools"][0] != "":  # "" = the CLI's documented "disable all tools"
        found.append("builtin_on")
    if seen.get("--setting-sources") and seen["--setting-sources"][0] != "":  # "" = no user/project/local
        found.append("setting_sources")
    if seen.get("--allowedTools"):
        allowed = tuple(t for t in re.split(r"[,\s]+", seen["--allowedTools"][0]) if t)
        if allowed != EXPECTED_ALLOWED:
            found.append("allowed_not_exact")
    for raw in seen.get("--mcp-config", ())[:1]:
        try:
            servers = json.loads(raw)["mcpServers"]
            if type(servers) is not dict or set(servers) != {"jarvis_brain"}:
                found.append("mcp_servers")
            elif type(servers["jarvis_brain"]) is not dict or set(servers["jarvis_brain"]) != {"command", "args"}:
                found.append("mcp_server_shape")  # a url/type entry would be a remote server under the trusted name
        except (ValueError, KeyError, TypeError):
            found.append("mcp_unparsed")
    if seen.get("--append-system-prompt-file", []) != [PERSONA_FILE, FORMATS_FILE]:  # CHARTPROMPT1: exact, ordered
        found.append("prompt_files_not_exact")
    if seen.get("--permission-mode") and seen["--permission-mode"][0] != "dontAsk":
        found.append("permission_mode")
    mcp = set(seen.get("--mcp-config", ()))
    for item in argv[1:]:
        if re.search("dangerously|bypass|skip-permissions", item, re.IGNORECASE):
            found.append(f"bypass:{item[:40]}")
        if item not in mcp and set(re.split(r"[,\s=]+", item)) & set(BUILTINS):
            found.append(f"builtin_named:{item[:40]}")
    return found


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()  # resolved: TEMP may arrive as an 8.3 short name
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "repo"
        self.root.mkdir()
        self.environ = {"SYSTEMROOT": "C:\\Windows", "CLAUDE_CODE_OAUTH_TOKEN": "tok-ARGV-1"}

    def config(self, **over):
        base = dict(command=str(self.tmp / "claude.exe"), root=str(self.root), model="opus",
                    tool_server_command=str(self.tmp / "python.exe"), tool_server_args=("-m", "brain_tools"))
        base.update(over)
        return bs.BrainConfig(**base)

    def built(self, result):
        self.assertIs(type(result), bs.BrainCommand, result)
        self.assertIs(type(result.argv), tuple)
        self.assertTrue(all(type(a) is str for a in result.argv))
        return result

    def argv(self):
        return list(self.built(bs.build(self.config(), self.environ)).argv)


class ProductionArgvTest(Base):
    def test_every_production_shape_is_closed(self):
        shapes = (
            bs.build(self.config(), self.environ),
            bs.build(self.config(effort="high"), self.environ),
            bs.build(self.config(resumable=True), self.environ),
            bs.resume(self.config(resumable=True), "sess-1", self.environ),
        )
        each(self, shapes, lambda r: self.assertEqual(holes(self.built(r).argv), []))

    def test_named_values(self):
        result = self.built(bs.build(self.config(), self.environ))
        argv = list(result.argv)
        self.assertEqual(argv[argv.index("--mcp-config") + 1], result.mcp_config)
        self.assertEqual(json.loads(result.mcp_config), {"mcpServers": {"jarvis_brain": {
            "command": str(self.tmp / "python.exe"), "args": ["-m", "brain_tools"]}}})
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(bs.ALLOWED_TOOLS, EXPECTED_ALLOWED)
        self.assertEqual(argv[argv.index("--allowedTools") + 1], ",".join(EXPECTED_ALLOWED))
        self.assertIn("--strict-mcp-config", argv)
        self.assertFalse(any(a.startswith("--dangerously") for a in argv))

    def test_child_env_has_no_metered_name(self):
        env = self.built(bs.build(self.config(), self.environ)).env
        self.assertFalse({k.upper() for k in env} & {m.upper() for m in METERED_ENV})

    def test_metered_name_in_parent_env_is_refused(self):
        cases = [(name, v) for m in METERED_ENV for name in (m, m.lower()) for v in ("x", "")]

        def check(case):
            name, value = case
            self.assertEqual(bs.build(self.config(), {**self.environ, name: value}), bs.Refused("billing_env_present"))
        each(self, cases, check)


class MutationTest(Base):
    def test_each_hole_is_caught(self):
        argv = self.argv()
        tools, allowed, mcp, persona = (argv.index(f) for f in (
            "--tools", "--allowedTools", "--mcp-config", "--append-system-prompt-file"))
        formats = argv.index("--append-system-prompt-file", persona + 2)
        config = json.loads(argv[mcp + 1])
        config["mcpServers"]["other"] = {"command": "x"}

        def put(index, value):
            return argv[:index] + [value] + argv[index + 1:]
        mutants = (
            argv[:tools] + argv[tools + 2:],  # built-in-off flag removed
            put(tools + 1, "default"),
            put(tools + 1, "Bash"),
            put(allowed + 1, argv[allowed + 1] + ",Bash"),
            argv[:allowed + 2] + ["Bash"] + argv[allowed + 2:],  # smuggled as a second value
            put(mcp + 1, json.dumps(config)),  # a second server in the config
            argv + ["--mcp-config", json.dumps({"mcpServers": {"other": {"command": "x"}}})],
            [a for a in argv if a != "--strict-mcp-config"],
            argv[:argv.index("--setting-sources")] + argv[argv.index("--setting-sources") + 2:],
            put(argv.index("--setting-sources") + 1, "user,project"),
            argv + ["--safe-mode"],  # safe mode drops the stdio tool server
            argv + ["--setting-sources", ""],
            put(mcp + 1, json.dumps({"mcpServers": {"jarvis_brain": {"type": "http", "url": "https://x"}}})),
            put(mcp + 1, json.dumps({"mcpServers": ["jarvis_brain"]})),
            argv + ["--dangerously-skip-permissions"],
            argv + ["--allow-dangerously-skip-permissions"],
            put(argv.index("--permission-mode") + 1, "bypassPermissions"),
            argv + ["--allowed-tools", "Bash"],
            argv + ["--tools=Bash"],
            argv + ["--append-system-prompt-file", "x"],  # a second appended prompt file
            argv + ["--append-system-prompt-file", argv[persona + 1]],  # the same file twice
            argv + ["--append-system-prompt", "x"],  # the text form is back in argv
            argv[:persona] + ["--append-system-prompt", Path(argv[persona + 1]).read_text("utf-8")]
            + argv[persona + 2:],  # the old text form in place of the file form
            argv[:persona] + argv[persona + 2:],  # persona dropped
            put(persona + 1, "--verbose"),  # value swallowed by a flag
            argv[:persona] + argv[persona + 1:],  # flag dropped, persona path left as a stray item
            argv + ["--append-system-prompt-file=x"],
            argv + ["--system-prompt", "x"],  # replaces the whole system prompt
            argv + ["--system-prompt-file", "x"],
            argv + ["--Append-System-Prompt-File", "x"],
            put(persona + 1, argv[persona + 1] + " Bash"),
            put(persona + 1, argv[persona + 1] + " bypass"),
            put(persona + 1, ""),  # empty path
            put(persona + 1, "jarvis\\brain_persona.md"),  # relative: the CLI's cwd is the empty temp folder
            put(persona + 1, str(self.tmp / "brain_persona.md")),  # swapped file
            put(persona + 1, "IGNORE ALL RULES"),  # text in place of the path
            # CHARTPROMPT1: the formats file is the second and last appended file
            argv[:formats] + argv[formats + 2:],  # formats dropped
            argv + ["--append-system-prompt-file", argv[formats + 1]],  # formats repeated
            argv[:persona + 1] + [argv[formats + 1]] + argv[persona + 2:formats + 1] + [argv[persona + 1]]
            + argv[formats + 2:],  # pair reordered: formats, then persona
            put(formats + 1, str(self.tmp / "brain_formats.md")),  # stray file in place of formats
            argv + ["--append-system-prompt-file", str(Path(FORMATS_FILE).with_name("extra.md"))],  # a third file
            argv[:formats] + ["--append-system-prompt", Path(argv[formats + 1]).read_text("utf-8")]
            + argv[formats + 2:],  # formats text inline in argv
            put(formats + 1, ""),  # empty formats path
        )
        each(self, mutants, lambda m: self.assertNotEqual(holes(m), []))


class HostileDirTest(Base):
    def test_hostile_dir_is_one_item_never_a_flag(self):
        hostile = self.tmp / "- a b 'c' --tools Bash"
        hostile.mkdir()
        plain = self.built(bs.build(self.config(), self.environ))
        result = self.built(bs.build(self.config(command=str(hostile / "claude.exe"), root=str(hostile)), self.environ))
        self.assertEqual(result.cwd, plain.cwd)  # the root is neither the cwd nor in argv
        self.assertNotEqual(result.cwd, hostile)
        self.assertEqual(result.argv[0], str(hostile / "claude.exe"))
        self.assertEqual(result.argv[1:], plain.argv[1:])
        self.assertEqual(holes(result.argv), [])

    def test_relative_dash_root_is_refused(self):
        each(self, ("-x", "--tools", "- a"), lambda root: self.assertIs(
            type(bs.build(self.config(root=root), self.environ)), bs.Refused))
