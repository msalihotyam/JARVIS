"""BRAINRUN1: brain session command builder. Fake runner only; no process, network or model."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import brain_session as bs
from jarvis.connectors.claude_code import PROHIBITED_BILLING_ENV_VARS
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

TOKEN = "tok-SENTINEL-4242"
PACKET = "PACKET-SENTINEL-brain-question"
REPLY = json.dumps({"type": "result", "is_error": False, "result": "ok", "session_id": "sess-1"})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()  # resolved: TEMP may arrive as an 8.3 short name
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "repo"
        self.root.mkdir()
        temp = self.tmp / "temp"  # the build's own cwd folder lands here, never in the real temp dir
        temp.mkdir()
        patcher = mock.patch.object(bs.tempfile, "tempdir", str(temp))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cwd = temp / bs.CWD_NAME
        self.environ = {"SYSTEMROOT": "C:\\Windows", "CLAUDE_CODE_OAUTH_TOKEN": TOKEN}

    def config(self, **over):
        base = dict(command=str(self.tmp / "claude.exe"), root=str(self.root), model="opus",
                    tool_server_command=str(self.tmp / "python.exe"), tool_server_args=("-m", "brain_tools"))
        base.update(over)
        return bs.BrainConfig(**base)

    def built(self, **over):
        command = bs.build(self.config(**over), self.environ)
        self.assertIs(type(command), bs.BrainCommand, command)
        return command

    def refused(self, result, code=None):
        self.assertIs(type(result), bs.Refused, result)
        self.assertTrue(result.code.isascii() and result.code, result)
        if code:
            self.assertEqual(result.code, code)

    @staticmethod
    def flag(argv, name):
        return argv[argv.index(name) + 1]


class AcceptanceTest(Base):
    def test_build_returns_argv_env_config_and_own_cwd(self):
        command = self.built()
        self.assertEqual(command.cwd, self.cwd)
        self.assertNotEqual(command.cwd, self.root)
        self.assertEqual(os.listdir(command.cwd), [])
        self.assertEqual(command.argv[0], str(self.tmp / "claude.exe"))
        self.assertEqual(self.flag(command.argv, "--mcp-config"), command.mcp_config)
        self.assertIsInstance(command.env, dict)

    def test_no_builtin_tools_only_our_four(self):
        argv = self.built().argv
        self.assertEqual(self.flag(argv, "--tools"), "")
        allowed = self.flag(argv, "--allowedTools").split(",")
        self.assertEqual(allowed, [f"mcp__jarvis_brain__{n}" for n in ("read_file", "list_dir", "search", "propose", "view_attachment", "read_document", "web_search", "ask_command", "write_output")])
        self.assertEqual(argv.count("--allowedTools"), 1)
        self.assertEqual(self.flag(argv, "--permission-mode"), "dontAsk")
        for bad in ("--dangerously-skip-permissions", "--add-dir", "--disallowedTools", "--settings"):
            self.assertNotIn(bad, argv)

    def test_one_strict_tool_server_no_settings(self):
        command = self.built()
        servers = json.loads(command.mcp_config)["mcpServers"]
        self.assertEqual(list(servers), ["jarvis_brain"])
        self.assertEqual(servers["jarvis_brain"], {"command": str(self.tmp / "python.exe"), "args": ["-m", "brain_tools"]})
        for flag in ("--strict-mcp-config", "--setting-sources", "--disable-slash-commands"):
            self.assertEqual(command.argv.count(flag), 1, flag)
        self.assertEqual(self.flag(command.argv, "--setting-sources"), "")
        self.assertNotIn("--safe-mode", command.argv)
        self.assertEqual(command.argv.count("--mcp-config"), 1)
        self.assertEqual(command.env.get("ENABLE_CLAUDEAI_MCP_SERVERS"), "false")

    def test_env_is_allowlist_and_billing_vars_refused_even_empty(self):
        self.environ["SOME_RANDOM_VAR"] = "x"
        self.assertNotIn("SOME_RANDOM_VAR", self.built().env)
        for name in PROHIBITED_BILLING_ENV_VARS:
            for variant in (name, name.lower()):
                with self.subTest(variant=variant):
                    self.refused(bs.build(self.config(), {**self.environ, variant: ""}), "billing_env_present")

    def test_model_comes_from_config(self):
        for model in ("opus", "claude-sonnet-5-5"):
            self.assertEqual(self.flag(self.built(model=model).argv, "--model"), model)
        self.assertEqual(self.flag(self.built(effort="high").argv, "--effort"), "high")
        source = Path(bs.__file__).read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"claude-(opus|sonnet|haiku|fable)|\"(opus|sonnet|haiku)\"", source))
        for bad in ("-p", "", "a b", None, "--model"):
            self.refused(bs.build(self.config(model=bad), self.environ), "model_invalid")

    def test_resume_reuses_same_limits(self):
        fresh = self.built(resumable=True)
        again = bs.resume(self.config(resumable=True), "abc-123_X", self.environ)
        self.assertIs(type(again), bs.BrainCommand, again)
        i = again.argv.index("--resume")
        self.assertEqual(again.argv[i + 1], "abc-123_X")
        self.assertEqual(again.argv[:i] + again.argv[i + 2:], fresh.argv)
        self.assertNotIn("--no-session-persistence", fresh.argv)  # opted in: the first session is resumable
        self.assertNotIn("--no-session-persistence", again.argv)
        self.assertEqual((again.env, again.mcp_config, again.cwd), (fresh.env, fresh.mcp_config, fresh.cwd))
        self.assertIs(type(bs.resume(self.config(resumable=True), "x" * 64, self.environ)), bs.BrainCommand)

    def test_fresh_session_not_persisted_by_default(self):
        argv = self.built().argv
        self.assertEqual(argv.count("--no-session-persistence"), 1)
        self.assertNotIn("--resume", argv)
        self.assertEqual(argv, self.built(resumable=False).argv)
        self.refused(bs.resume(self.config(), "abc-123_X", self.environ), "resume_not_enabled")
        self.refused(bs.resume(self.config(resumable=False), "abc", self.environ), "resume_not_enabled")
        for bad in (1, 0, "yes", "", None, (True,)):
            with self.subTest(resumable=bad):
                self.refused(bs.build(self.config(resumable=bad), self.environ), "resumable_invalid")
                self.refused(bs.resume(self.config(resumable=bad), "abc", self.environ), "resumable_invalid")


class BoundaryTest(Base):
    """Same boundary as safe mode had, by explicit flags, env and cwd (safe mode dropped the stdio server)."""

    def test_full_resumed_argv_one_to_one(self):
        command = bs.resume(self.config(resumable=True, effort="high"), "sess-1", self.environ)
        self.assertIs(type(command), bs.BrainCommand, command)
        self.assertEqual(list(command.argv), [
            str(self.tmp / "claude.exe"), "-p", "--input-format", "stream-json", "--output-format", "stream-json",
            "--verbose", "--tools", "", "--setting-sources", "", "--strict-mcp-config",
            "--mcp-config", command.mcp_config, "--permission-mode", "dontAsk",
            "--allowedTools", ",".join(f"mcp__jarvis_brain__{n}" for n in bs.TOOL_NAMES),
            "--disable-slash-commands", "--no-chrome", "--resume", "sess-1",
            "--max-turns", "8", "--max-budget-usd", "1.0000", "--model", "opus",
            "--append-system-prompt-file", str(bs.PERSONA_PATH),
            "--append-system-prompt-file", str(bs.FORMATS_PATH), "--effort", "high",
        ])

    def test_child_env_forces_no_claude_mds_and_drops_mode_switches(self):
        dropped = ("CLAUDE_CODE_PLUGIN_DIRS", "CLAUDE_CODE_SAFE_MODE", "CLAUDE_CODE_SIMPLE", "CLAUDE_CODE_RESTRICTED")
        cases = [(name, value) for base in dropped for name in (base, base.lower(), base.title())
                 for value in ("1", "", "C:\\plugins")]
        cases += [(name, "0") for name in ("CLAUDE_CODE_DISABLE_CLAUDE_MDS", "claude_code_disable_claude_mds")]

        def check(case):
            name, value = case
            env = bs.build(self.config(), {**self.environ, name: value}).env
            upper = [key.upper() for key in env]
            self.assertFalse(set(upper) & set(dropped), name)
            self.assertEqual(upper.count("CLAUDE_CODE_DISABLE_CLAUDE_MDS"), 1, name)
            self.assertEqual(env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"], "1")
            self.assertEqual(env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")
            self.assertEqual(env.get("CLAUDE_CODE_OAUTH_TOKEN"), TOKEN)  # login still reaches the child
        each(self, cases, check)

    def test_claude_config_in_cwd_refused(self):
        names = ("CLAUDE.md", "claude.md", "Claude.MD", ".claude", ".CLAUDE", "CLAUDE.local.md", ".mcp.json",
                 ".MCP.JSON")
        cases = [(kind, name) for name in names for kind in ("file", "dir")]

        def check(case):
            kind, name = case
            self.cwd.mkdir(exist_ok=True)
            entry = self.cwd / name
            entry.mkdir() if kind == "dir" else entry.write_text("x", encoding="utf-8")
            try:
                self.refused(bs.build(self.config(), self.environ), "cwd_has_claude_config")
                self.refused(bs.resume(self.config(resumable=True), "s", self.environ), "cwd_has_claude_config")
            finally:
                entry.rmdir() if kind == "dir" else entry.unlink()
        each(self, cases, check)
        (self.cwd / "CLAUDE.txt").write_text("x", encoding="utf-8")  # a near name is not config
        (self.cwd / ".claude.json").write_text("x", encoding="utf-8")
        self.assertEqual(self.built().cwd, self.cwd)

    def test_read_root_holding_claude_config_accepted(self):
        # The real repo holds CLAUDE.md and .claude: the read root is never the cwd, so it is not refused.
        for name in ("CLAUDE.md", "CLAUDE.local.md", ".mcp.json"):
            (self.root / name).write_text("x", encoding="utf-8")
        (self.root / ".claude").mkdir()
        fresh = self.built()
        resumed = bs.resume(self.config(resumable=True), "s", self.environ)
        self.assertIs(type(resumed), bs.BrainCommand, resumed)
        for command in (fresh, resumed):
            self.assertEqual(command.cwd, self.cwd)
            self.assertEqual(os.listdir(command.cwd), [])

    def test_cwd_folder_that_is_a_file_or_junction_refused(self):
        self.cwd.write_text("x", encoding="utf-8")
        self.refused(bs.build(self.config(), self.environ), "cwd_unavailable")
        self.cwd.unlink()
        import _winapi
        (self.root / "CLAUDE.md").write_text("x", encoding="utf-8")
        _winapi.CreateJunction(str(self.root), str(self.cwd))  # would run the CLI in the repo
        self.addCleanup(os.rmdir, self.cwd)  # removes the junction only, never the target
        self.refused(bs.build(self.config(), self.environ), "cwd_root_not_canonical")

    def test_refused_config_makes_no_cwd_folder(self):
        self.refused(bs.build(self.config(model=""), self.environ))
        self.refused(bs.build(self.config(root=str(self.tmp / "missing")), self.environ))
        self.assertFalse(self.cwd.exists())

    def test_runtime_adapter_runs_cli_outside_config_holding_root(self):
        from jarvis import brain_runtime
        (self.root / "CLAUDE.md").write_text("x", encoding="utf-8")
        (self.root / ".claude").mkdir()
        canary_home = self.tmp / "canary"
        canary_home.mkdir()
        # service: the service root is the repo; canary: its own service root, same repo read root
        for service_root in (self.root, canary_home):
            with self.subTest(service_root=service_root), \
                    mock.patch.dict(os.environ, {"SYSTEMROOT": "C:\\Windows"}, clear=True), \
                    mock.patch.object(brain_runtime.owned_process, "ownership_is_available", return_value=False), \
                    mock.patch.object(brain_runtime.subprocess, "Popen",
                                      return_value=SimpleNamespace(returncode=1, communicate=lambda **kw: (b"", b""))) as run:
                made = brain_runtime.adapter(self.config(), str(service_root))
                self.assertIsInstance(made, tuple, made)
                runner, argv_for, _env = made
                argv = argv_for(None, None)
                runner(argv, b"hi", 5)
                cwd = Path(run.call_args.kwargs["cwd"])
                self.assertEqual(cwd, self.cwd)
                self.assertNotEqual(cwd, self.root)
                self.assertFalse((cwd / "CLAUDE.md").exists() or (cwd / ".claude").exists())
                mcp = json.loads(self.flag(argv, "--mcp-config"))["mcpServers"][bs.TOOL_SERVER_NAME]
                self.assertEqual(mcp["args"][mcp["args"].index("--root") + 1], str(self.root))


class RefusalTest(Base):
    def test_asks_for_builtin_tools_servers_dirs_or_bypass_refused(self):
        cases = {"builtin_tools": ("Bash",), "extra_tool_servers": ("other",), "add_dirs": ("C:\\",),
                 "extra_flags": ("--dangerously-skip-permissions",)}
        for field, value in cases.items():
            with self.subTest(field=field):
                self.refused(bs.build(self.config(**{field: value}), self.environ))
        self.refused(bs.build(self.config(extra_flags=("--permission-mode", "bypassPermissions")), self.environ))
        self.refused(bs.build("not a config", self.environ), "config_invalid")

    def test_root_must_be_existing_plain_directory_outside_data_and_jarvis(self):
        (self.tmp / "file.txt").write_text("x")
        for sub in ("data", "x/DATA/sub", "home/.jarvis", "home/.Jarvis/inner"):
            (self.tmp / sub).mkdir(parents=True, exist_ok=True)
        roots = [self.tmp / "missing", self.tmp / "file.txt", self.tmp / "data", self.tmp / "x" / "DATA" / "sub",
                 self.tmp / "home" / ".jarvis", self.tmp / "home" / ".Jarvis" / "inner", "repo", 5, None,
                 str(self.root) + "\\.", str(self.root) + "\\", str(self.root) + "\\..\\repo",
                 "\\\\localhost\\C$\\dev", "\\\\host\\share\\repo", "//host/share", "\\\\?\\" + str(self.root)]
        each(self, roots, lambda root: self.refused(bs.build(self.config(root=root), self.environ)))
        each(self, HOSTILE_PATH_PARTS,
             lambda part: self.refused(bs.build(self.config(root=str(self.root) + "\\" + part), self.environ)))

    def test_non_fixed_drive_refused_before_any_stat(self):
        # 0 unknown, 1 no root, 2 removable, 4 remote (mapped share), 5 cdrom, 6 ramdisk; a raising query refuses too.
        answers = [0, 1, 2, 4, 5, 6, OSError("x"), AttributeError("no WinDLL")]
        for answer in answers:
            with self.subTest(answer=answer), \
                    mock.patch.object(bs, "_drive_type", side_effect=[answer]) as drive, \
                    mock.patch.object(bs.os, "lstat") as lstat, \
                    mock.patch.object(bs.Path, "resolve") as resolve:
                self.refused(bs.build(self.config(root="Z:\\repo"), self.environ), "root_not_local")
                drive.assert_called_once_with("Z:\\")
                lstat.assert_not_called()
                resolve.assert_not_called()

    def test_device_name_or_path_subclass_refused_before_any_stat(self):
        class Sub(type(Path())):
            pass

        roots = ("C:\\NUL", "C:\\x\\con.txt", "C:\\COM1", "C:\\x\\Lpt9 ", str(self.root / "aux"), Sub(self.root))
        with mock.patch.object(bs.os, "lstat") as lstat, mock.patch.object(bs, "_drive_type") as kind:
            for root in roots:
                with self.subTest(root=root):
                    self.refused(bs.build(self.config(root=root), self.environ), "root_invalid")
        lstat.assert_not_called()
        kind.assert_not_called()

    def test_link_component_refused_before_resolve(self):
        import _winapi  # CPython's own junction helper: no symlink privilege needed
        (self.root / "sub").mkdir()
        link = self.tmp / "link"
        _winapi.CreateJunction(str(self.root), str(link))
        self.addCleanup(os.rmdir, link)  # removes the junction only, never the target
        for root in (link, link / "sub"):
            with self.subTest(root=root), mock.patch.object(bs.Path, "resolve") as resolve:
                self.refused(bs.build(self.config(root=str(root)), self.environ), "root_not_canonical")
                resolve.assert_not_called()

    def test_session_id_must_be_opaque(self):
        bad = ["a/b", "a\\b", "a b", "x" * 65, "", "-p", "--resume", "abc\n", "a.b", "..", 7, None, *HOSTILE_TEXT]
        each(self, bad, lambda sid: self.refused(bs.resume(self.config(), sid, self.environ), "session_id_invalid"))

    def test_hostile_numbers_refused(self):
        for field in ("max_turns", "max_budget_usd", "timeout_seconds", "max_output_bytes"):
            each(self, (*HOSTILE_NUMBERS, 0, -1), lambda v: self.refused(bs.build(self.config(**{field: v}), self.environ)))
        self.refused(bs.build(self.config(max_budget_usd=0.00001), self.environ), "max_budget_invalid")  # would print 0.0000

    def test_real_repo_shape_root_accepted(self):
        # A repo holds hard-linked files (uv .venv) and nested dirs: the root itself is all that is checked.
        (self.root / "a.txt").write_text("x")
        os.link(self.root / "a.txt", self.root / "b.txt")
        (self.root / "sub" / "data").mkdir(parents=True)
        self.assertEqual(self.built().cwd, self.cwd)

    def test_proxies_and_other_credentials_not_passed(self):
        foreign = ["HTTP_PROXY", "https_proxy", "ALL_PROXY", "no_proxy", "NPM_CONFIG_PROXY", "GITHUB_TOKEN",
                   "OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "CLAUDE_CODE_USE_FOUNDRY", "NODE_OPTIONS",
                   "CLAUDE_ENV_FILE", "GH_TOKEN"]
        self.environ.update({name: "http://u:p@proxy:1" for name in foreign})
        env = {key.upper() for key in self.built().env}
        for name in foreign:
            self.assertNotIn(name.upper(), env)

    @staticmethod
    def mentions(paths):
        # BRAINRUNTIME1C grant: the runtime adapter is the one app user, exempt by its exact path only.
        runtime = Path(bs.__file__).parent / "brain_runtime.py"
        # K51 a: the turn manifest uses only brain_session.Refused; exempt by its exact path only.
        manifest = Path(bs.__file__).parent / "brain_turn_manifest.py"
        return [p for p in paths if p.name != "brain_session.py" and p not in (runtime, manifest)
                and "brain_session" in p.read_text(encoding="utf-8", errors="replace")]

    def test_nothing_in_app_imports_module(self):
        package = Path(bs.__file__).parent
        users = self.mentions(package.rglob("*.py"))
        self.assertEqual(users, [])

    def test_exemption_is_the_runtime_path_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp, "jarvis")
            fake.mkdir()
            paths = [fake / "brain_runtime.py", fake / "other.py"]
            for path in paths:
                path.write_text("from jarvis import brain_session\n", encoding="utf-8")
            self.assertEqual(self.mentions(paths), paths)


class RunTest(Base):
    def fake(self, returncode=0, stdout=REPLY, raises=None):
        calls = []

        def runner(argv, *, cwd, env, input, timeout):
            calls.append(SimpleNamespace(argv=argv, cwd=cwd, env=env, input=input, timeout=timeout))
            if raises:
                raise raises
            return SimpleNamespace(returncode=returncode, stdout=stdout)
        return runner, calls

    def test_packet_by_stdin_never_argv_and_no_token_in_argv(self):
        runner, calls = self.fake()
        command = self.built()
        self.assertEqual(bs.run(command, PACKET, runner), bs.BrainReply("ok", "sess-1"))
        call = calls[0]
        self.assertEqual(json.loads(call.input)["message"]["content"], PACKET)
        self.assertEqual(call.env.get("CLAUDE_CODE_OAUTH_TOKEN"), TOKEN)
        for part in call.argv:
            self.assertNotIn(PACKET, part)
            self.assertNotIn(TOKEN, part)
        self.assertEqual((call.cwd, call.timeout), (str(self.cwd), command.timeout_seconds))

    def test_runner_failures_are_typed_and_carry_no_reply(self):
        command = self.built(max_output_bytes=200)
        cases = [(self.fake(returncode=1), "exit_nonzero"),
                 (self.fake(returncode=None), "exit_nonzero"),
                 (self.fake(raises=subprocess.TimeoutExpired("claude", 1)), "timeout"),
                 (self.fake(raises=RuntimeError("boom")), "runner_error"),
                 (self.fake(stdout=REPLY + "\n" + "x" * 300), "output_too_large"),
                 (self.fake(stdout=b"bytes"), "output_invalid"),
                 (self.fake(stdout="no json"), "reply_malformed"),
                 (self.fake(stdout=REPLY.replace("false", "true")), "reply_error"),
                 (self.fake(stdout=REPLY.replace("sess-1", "../x")), "reply_session_invalid")]
        for (runner, _), code in cases:
            with self.subTest(code=code):
                self.assertEqual(bs.run(command, PACKET, runner), bs.Failure(code))
        odd = json.dumps({"type": "result", "is_error": False, "result": "a b\u0085c", "session_id": "s"}, ensure_ascii=False)
        self.assertEqual(bs.run(command, PACKET, self.fake(stdout=odd)[0]), bs.BrainReply("a b\u0085c", "s"))
        runner, calls = self.fake()
        for packet in ("", None, "x" * (bs.MAX_PACKET_BYTES + 1)):
            self.assertEqual(bs.run(command, packet, runner), bs.Failure("packet_invalid"))
        self.assertEqual(bs.run(bs.Refused("x"), PACKET, runner), bs.Failure("command_invalid"))
        self.assertEqual(calls, [])


class OwnChecksTest(unittest.TestCase):
    """FIX2: brain_session keeps its own drive/device-name checks (test_project_folders_6h a4 audit)."""

    REFUSED = ("NUL", "nul", "Nul", "con.txt", "nul.tar.gz", "lpt9 ", "Lpt9 .log", "com0", "COM9",
               "com\u00b9", "lpt\u00b3.x", "conin$", "CONOUT$", "aux.", "prn")
    ALLOWED = ("", "com10", "nul2", "xnul", "nu l", " nul", "con_", "lpt", "com", "conin", "repo", "aux-x")

    def test_source_does_not_name_project_folders(self):
        text = Path(bs.__file__).read_text(encoding="utf-8")
        self.assertNotIn("project_folders", text)

    def test_reserved_names(self):
        each(self, self.REFUSED, lambda part: self.assertTrue(bs._reserved(part), part))
        each(self, self.ALLOWED, lambda part: self.assertFalse(bs._reserved(part), part))

    def test_same_behaviour_as_project_folders(self):
        from jarvis import project_folders as pf
        self.assertEqual(pf._RESERVED_STEMS, bs._RESERVED_STEMS)
        self.assertEqual(pf._DRIVE_FIXED, bs._DRIVE_FIXED)
        for part in self.REFUSED + self.ALLOWED + HOSTILE_PATH_PARTS:
            with self.subTest(part=part):
                self.assertEqual(pf._reserved(part), bs._reserved(part))

    def test_drive_type_asks_kernel32_for_the_anchor(self):
        import ctypes
        kernel = mock.Mock()
        kernel.GetDriveTypeW.return_value = 3
        with mock.patch.object(ctypes, "WinDLL", create=True, return_value=kernel) as dll:
            self.assertEqual(3, bs._drive_type("C:\\"))
        dll.assert_called_once_with("kernel32")
        self.assertEqual("C:\\", kernel.GetDriveTypeW.call_args.args[0].value)


if __name__ == "__main__":
    unittest.main()
