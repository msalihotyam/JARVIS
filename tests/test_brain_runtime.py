"""BRAINRUNTIME1C: brain runtime adapter. Fake subprocess.run and fake which only; no process, CLI or network."""

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import brain_fs, brain_port, brain_session as bs
from jarvis import brain_runtime as br
from jarvis.connectors.claude_code import PROHIBITED_BILLING_ENV_VARS
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each

SOURCE = Path(br.__file__)
PACKET = "PACKET-SENTINEL-çay \u2028 soru"
STDERR = b"STDERR-SENTINEL"


def result_line(text="cevap", **over):
    payload = {"type": "result", "is_error": False, "result": text, "session_id": "sess-1"}
    payload.update(over)
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()  # resolved: TEMP may arrive as an 8.3 short name
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "service"
        self.home.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.cli = str(self.tmp / "bin" / "claude.exe")
        # Pinned environ: a metered name on this machine must not decide the result.
        environ = mock.patch.dict(os.environ, {"SYSTEMROOT": os.environ.get("SYSTEMROOT", "C:\\Windows"),
                                               "CLAUDE_CODE_OAUTH_TOKEN": "tok-SENTINEL"}, clear=True)
        environ.start()
        self.addCleanup(environ.stop)
        self.calls = []
        self.outcome = (0, result_line())

    def config(self, **over):
        with mock.patch.object(br.shutil, "which", return_value=self.cli):
            config = br.production_config({"brain_root": str(self.repo)}, str(self.tmp / "fallback"))
        self.assertIs(type(config), bs.BrainConfig, config)
        return config._replace(**over)

    def fake_run(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        code, out = self.outcome
        return SimpleNamespace(returncode=code, stdout=out, stderr=STDERR)

    def port(self, config=None):
        port = br.build_port(config or self.config(), str(self.home))
        patcher = mock.patch.object(br.subprocess, "run", side_effect=self.fake_run)
        patcher.start()
        self.addCleanup(patcher.stop)
        return port

    def records(self):
        return self.home / "talk" / "state" / "brain_records"

    def server_args(self, argv):
        mcp = json.loads(argv[argv.index("--mcp-config") + 1])
        return mcp["mcpServers"][bs.TOOL_SERVER_NAME]["args"]


class ConfigTest(Base):
    def test_constants(self):
        self.assertEqual((br.MODEL, br.EFFORT, br.CLI), ("claude-fable-5-2", "high", "claude"))
        self.assertEqual(br.RECORDS, ("talk", "state", "brain_records"))
        self.assertEqual(br.CONTEXT_LIMIT_CHARS, 150000)

    def test_production_config(self):
        with mock.patch.object(br.shutil, "which", return_value=self.cli) as which:
            config = br.production_config({"brain_root": str(self.repo)}, str(self.tmp))
        which.assert_called_once_with("claude")
        self.assertEqual(config, bs.BrainConfig(command=self.cli, root=str(self.repo), model="claude-fable-5-2",
                                                tool_server_command=sys.executable, effort="high",
                                                resumable=False))
        self.assertIs(type(bs.build(config)), bs.BrainCommand)

    def test_brain_root_falls_back_to_root(self):
        afile = self.tmp / "afile"
        afile.write_text("x", encoding="utf-8")
        bad = [{}, {"brain_root": str(self.tmp / "missing")}, {"brain_root": str(afile)},
               {"brain_root": "repo"}, {"brain_root": ""}, {"brain_root": 5}, None, ["brain_root"],
               {"brain_root": "\\\\?\\" + str(self.repo)}, {"brain_root": "//localhost/C$"},
               *({"brain_root": text} for text in HOSTILE_TEXT), *({"brain_root": p} for p in HOSTILE_PATH_PARTS)]

        def check(settings):
            with mock.patch.object(br.shutil, "which", return_value=self.cli):
                self.assertEqual(br.production_config(settings, "ROOT-SENTINEL").root, "ROOT-SENTINEL")
        each(self, bad, check)

    def test_no_cli_is_unavailable(self):
        for found in (None, "", self.tmp / "claude.exe", OSError("boom")):
            kind = {"side_effect": found} if isinstance(found, Exception) else {"return_value": found}
            with self.subTest(found=found), mock.patch.object(br.shutil, "which", **kind):
                self.assertEqual(br.production_config({}, str(self.tmp)), bs.Refused("unavailable"))

    def test_batch_shim_is_unavailable(self):
        for shim in ("claude.cmd", "claude.CMD", "claude.Bat", "claude.bat"):
            with self.subTest(shim=shim), mock.patch.object(br.shutil, "which", return_value=str(self.tmp / shim)):
                self.assertEqual(br.production_config({}, str(self.tmp)), bs.Refused("unavailable"))


class AskTest(Base):
    def test_valid_result_is_the_reply(self):
        self.outcome = (0, b'{"type":"system"}\n' + result_line("merhaba \u2028 d\u00fcnya") + b"\n")
        reply = self.port().ask(PACKET)
        self.assertIs(type(reply), brain_port.Reply, reply)
        self.assertEqual(reply.text, "merhaba \u2028 d\u00fcnya")
        self.assertFalse(reply.needs_you)

    def test_run_call_shape(self):
        port = self.port()
        port.ask(PACKET)
        (argv, kwargs), = self.calls
        self.assertIs(type(argv), list)
        self.assertEqual(kwargs["cwd"], str(self.repo))
        self.assertIs(kwargs["capture_output"], True)
        self.assertIs(kwargs["shell"], False)
        self.assertTrue(590 < kwargs["timeout"] <= 600, kwargs["timeout"])  # what is left of the 600 s limit
        sent = json.loads(kwargs["input"].decode("utf-8"))
        self.assertEqual(sent, {"type": "user", "message": {"role": "user", "content": PACKET}})
        self.assertTrue(kwargs["input"].endswith(b"\n"))
        self.assertNotIn(PACKET, " ".join(argv))
        # One scrubbed mapping: the run gets it, BrainPort checks the same names.
        env = kwargs["env"]
        self.assertEqual(env, port._env)
        self.assertEqual(env, bs.build(self.config()).env)
        for name in env:
            self.assertFalse(name.upper().startswith("ANTHROPIC_"), name)
            self.assertNotIn(name.upper(), brain_port.METERED_ENV)

    def test_failures_are_typed(self):
        small = self.config(max_output_bytes=64)
        cases = [
            ((3, result_line()), "exit", None),
            (subprocess.TimeoutExpired(["claude"], 1), "timeout", None),
            (OSError("no such file"), "runner_failed", None),
            ((0, result_line(is_error=True)), "exit", None),
            ((0, result_line(is_error=None)), "exit", None),
            ((0, result_line(result=None)), "exit", None),
            ((0, b'{"type":"assistant"}\nnot json\n'), "exit", None),
            ((0, b""), "exit", None),
            ((0, b"\xff\xfe" + result_line()), "exit", None),
            ((0, b'{"type":"result","is_error":false,"result":"\\ud800"}'), "exit", None),
            ((0, deep_json().encode("utf-8")), "exit", None),
            ((0, result_line("x", pad="p" * 100)), "exit", small),
            ((0, result_line(" ")), "empty", None),
        ]
        for outcome, code, config in cases:
            with self.subTest(code=code, outcome=repr(outcome)[:60]):
                self.outcome = outcome
                failure = br.build_port(config or self.config(), str(self.home))
                with mock.patch.object(br.subprocess, "run", side_effect=self.fake_run):
                    failure = failure.ask(PACKET)
                self.assertIs(type(failure), brain_port.Failure, failure)
                self.assertEqual(failure.code, code)
                self.assertNotIn("STDERR", repr(failure))

    def test_runner_contract(self):
        runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        argv = argv_for(None, None)
        with mock.patch.object(br.subprocess, "run", side_effect=self.fake_run):
            self.assertEqual(runner(argv, stdin=b"soru", timeout=5), (0, "cevap".encode(), None, False))
            argv = argv_for(None, None)
            self.outcome = (2, result_line())
            self.assertEqual(runner(argv, stdin=b"soru", timeout=5), (1, b"", None, False))
            argv = argv_for(None, None)
            self.outcome = subprocess.TimeoutExpired(["claude"], 5)
            with self.assertRaises(TimeoutError):
                runner(argv, stdin=b"soru", timeout=5)
            argv = argv_for(None, None)
            self.outcome = PermissionError("denied")
            with self.assertRaises(PermissionError):
                runner(argv, stdin=b"soru", timeout=5)
            with self.assertRaises(RuntimeError):  # no argv built for this call: nothing runs
                runner(argv, stdin=b"soru", timeout=5)
        self.assertEqual(len(self.calls), 4)

    def test_two_asks_are_fresh_with_own_records(self):
        port = self.port()
        self.assertIs(type(port.ask(PACKET)), brain_port.Reply)
        self.assertIs(type(port.ask(PACKET)), brain_port.Reply)
        argvs = [argv for argv, _ in self.calls]
        self.assertEqual(len(argvs), 2)
        records = []
        for argv in argvs:
            self.assertNotIn("--resume", argv)
            self.assertIn("--no-session-persistence", argv)
            args = self.server_args(argv)
            self.assertEqual(args[:7], ["-m", "jarvis.brain_serve", "--root", str(self.repo),
                                        "--home", str(self.home), "--record"])
            record = Path(args[7])
            self.assertEqual(record.parent, self.records())
            self.assertRegex(record.name, r"^[0-9a-f]{32}\.jsonl$")
            records.append(record)
        self.assertNotEqual(records[0], records[1])
        self.assertTrue(self.records().is_dir())
        self.assertEqual(list(self.records().iterdir()), [])  # only the folder is made here

    def test_metered_env_refuses_before_anything_runs(self):
        for name in PROHIBITED_BILLING_ENV_VARS:
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: "sk-SENTINEL"}):
                failure = self.port().ask(PACKET)
                self.assertIs(type(failure), brain_port.Failure, failure)
                self.assertEqual(failure.code, "internal")
        self.assertEqual(self.calls, [])


class ArgvTest(Base):
    def test_argv_matches_build_for_the_same_config(self):
        configs = [self.config(), self.config(max_turns=3, max_budget_usd=0.5),
                   self.config(effort=None, model="opus", timeout_seconds=30)]
        call_id = SimpleNamespace(hex="0123456789abcdef0123456789abcdef")
        for config in configs:
            with self.subTest(config=config), mock.patch.object(br.uuid, "uuid4", return_value=call_id):
                _runner, argv_for, env = br.adapter(config, str(self.home))
                argv = argv_for("ignored-session", "ignored-server")
                record = str(self.records() / (call_id.hex + ".jsonl"))
                expected = bs.build(config._replace(tool_server_args=(
                    "-m", "jarvis.brain_serve", "--root", str(self.repo), "--home", str(self.home),
                    "--record", record)))
                self.assertEqual(argv, expected.argv)
                self.assertEqual(env, expected.env)

    def test_refused_build_raises_and_leaves_no_command(self):
        runner, argv_for, env = br.adapter(self.config(extra_flags=("--dangerously-skip-permissions",)),
                                           str(self.home))
        with self.assertRaises(ValueError) as caught:
            argv_for(None, None)
        self.assertIn("extra_flags_refused", str(caught.exception))
        self.assertEqual(env, {})
        with mock.patch.object(br.subprocess, "run", side_effect=self.fake_run), self.assertRaises(RuntimeError):
            runner(("claude",), stdin=b"x", timeout=1)
        self.assertEqual(self.calls, [])

    def test_argv_mismatch_runs_nothing(self):
        runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        argv = argv_for(None, None)
        with mock.patch.object(br.subprocess, "run", side_effect=self.fake_run), self.assertRaises(RuntimeError):
            runner(argv[:-1], stdin=b"x", timeout=1)
        self.assertEqual(self.calls, [])

    def test_records_file_is_refused_to_the_brain(self):
        record = self.home / "talk" / "state" / "brain_records" / "x.jsonl"
        record.parent.mkdir(parents=True)
        record.write_text("{}\n", encoding="utf-8")
        refused = brain_fs.resolve(self.home, "talk/state/brain_records/x.jsonl")
        self.assertIs(type(refused), brain_fs.Refusal, refused)


class BuildPortTest(Base):
    def test_building_starts_nothing(self):
        boom = AssertionError("must not be called")
        with mock.patch.object(br.subprocess, "run", side_effect=boom), \
                mock.patch.object(br.shutil, "which", side_effect=boom):
            port = br.build_port(self.config(), str(self.home))
        self.assertIs(type(port), brain_port.BrainPort)
        self.assertEqual(os.listdir(self.home), [])
        self.assertEqual(port._limit, 600)
        self.assertEqual(port._context_limit, 150000)

    def test_keywords_pass_through(self):
        clock = lambda: 7.0  # noqa: E731
        port = br.build_port(self.config(), str(self.home), clock=clock, limit_seconds=12, context_limit=99)
        self.assertEqual((port._clock, port._limit, port._context_limit), (clock, 12, 99))


class StaticTest(unittest.TestCase):
    def test_no_shell_network_or_private_import(self):
        text = SOURCE.read_text(encoding="utf-8")
        self.assertNotIn("shell=True", text)
        self.assertNotIn("os.system", text)
        banned = {"socket", "http", "urllib", "requests", "httpx", "aiohttp", "ssl", "asyncio", "ftplib",
                  "smtplib", "webbrowser", "os"}
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""] + [a.name for a in node.names]
            else:
                continue
            for name in names:
                self.assertNotIn(name.split(".")[0], banned, name)
                self.assertFalse(name.startswith("_") and name != "__future__", name)
        self.assertNotRegex(text, r"brain_session\._")

    def test_forbidden_names_absent(self):
        text = SOURCE.read_text(encoding="utf-8")
        for name in ("brain_tools", "brain_fs", "talk_home", "local_service", "jarvis.face", "def heartbeat",
                     "project_folders"):
            self.assertNotIn(name, text)


if __name__ == "__main__":
    unittest.main()
