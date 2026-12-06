"""BRAINRUNTIME1C: brain runtime adapter. Fake subprocess.Popen and fake which; no CLI or network.

BRAINCANCEL1B: one tree test starts a harmless child Python that starts a sleeping grandchild.
"""

import ast
import contextlib
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import brain_fs, brain_port, brain_record, brain_tools
from jarvis import brain_runtime as br
from jarvis import brain_session as bs
from jarvis.connectors.claude_code import PROHIBITED_BILLING_ENV_VARS
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each

SOURCE = Path(br.__file__)
PACKET = "PACKET-SENTINEL-çay \u2028 soru"
STDERR = b"STDERR-SENTINEL"


def result_line(text="cevap", **over):
    payload = {"type": "result", "is_error": False, "result": text, "session_id": "sess-1"}
    payload.update(over)
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class FakeProc:
    """Popen stand-in: the first communicate is the old fake run; taskkill (args None) just ends."""
    pid = 4242

    def __init__(self, test, args, kwargs):
        self.test, self.args, self.kwargs = test, args, kwargs
        self.returncode, self.killed, self.talks = None, 0, 0
        self.reaps, self.exited = [], None  # reap timeouts; exited: the CLI is gone but its pipes are still held

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def poll(self):  # like Popen.poll: a seen exit sets returncode
        if self.returncode is None:
            self.returncode = self.exited
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.killed += 1

    def communicate(self, input=None, timeout=None):
        self.talks += 1
        if self.args is None or self.talks > 1:  # taskkill, or the reap after a kill
            if self.args is not None:
                self.reaps.append(timeout)
            self.returncode = 0 if self.returncode is None else self.returncode
            return b"", b""
        if self.test.during is not None:
            self.test.during()
        done = self.test.fake_run(self.args, **{**self.kwargs, "input": input, "timeout": timeout})
        self.returncode = done.returncode
        if self.test.after is not None:  # communicate has reaped the CLI; the runner has not cleared its slot yet
            self.test.after()
        return done.stdout, done.stderr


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
        self.kills, self.procs, self.during, self.after, self.launch_error = [], [], None, None, None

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

    def fake_popen(self, argv, **kwargs):
        if str(argv[0]).lower().endswith("taskkill.exe"):
            self.kills.append(argv)
            return FakeProc(self, None, kwargs)
        if self.launch_error is not None:  # Popen itself fails: no process exists
            self.calls.append((argv, kwargs))
            raise self.launch_error
        proc = FakeProc(self, argv, kwargs)
        self.procs.append(proc)
        return proc

    def port(self, config=None):
        port = br.build_port(config or self.config(), str(self.home))
        patcher = mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen)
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

    def test_mapped_drive_brain_root_falls_back_without_stat(self):
        no_io = AssertionError("brain_root was touched before the fixed-drive check")
        with mock.patch.object(br.shutil, "which", return_value=self.cli), \
                mock.patch.object(bs, "_drive_type", return_value=4) as drive, \
                mock.patch.object(bs.os, "lstat", side_effect=no_io), \
                mock.patch.object(Path, "is_dir", side_effect=no_io):  # 4 = DRIVE_REMOTE (a mapped letter)
            config = br.production_config({"brain_root": "Z:\\brain"}, "ROOT-SENTINEL")
        self.assertEqual(config.root, "ROOT-SENTINEL")
        drive.assert_called_once_with("Z:\\")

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
    def test_packet_byte_bound(self):
        runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
            self.assertEqual(runner(argv_for(None, None), b"x" * bs.MAX_PACKET_BYTES, 5)[0], 0)
            for stdin in (b"x" * (bs.MAX_PACKET_BYTES + 1), "x", None):
                # BrainPort maps a runner exception to runner_failed
                with self.subTest(stdin=repr(stdin)[:20]), self.assertRaises(ValueError):
                    runner(argv_for(None, None), stdin, 5)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.procs), 1)  # a refused packet starts no process (calls fill only in communicate)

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
        cwd = Path(kwargs["cwd"])
        self.assertEqual(cwd.name, bs.CWD_NAME)  # its own folder, never the read root
        self.assertNotEqual(cwd, self.repo)
        self.assertEqual([n for n in os.listdir(cwd) if n.casefold() in ("claude.md", ".claude")], [])
        self.assertEqual((kwargs["stdin"], kwargs["stdout"], kwargs["stderr"]), (subprocess.PIPE,) * 3)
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
            (("launch", OSError("no such file")), "runner_failed", None),  # raised by Popen
            (OSError("pipe broke"), "runner_failed", None),  # raised by communicate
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
                launch = type(outcome) is tuple and outcome[0] == "launch"
                self.launch_error, self.outcome = (outcome[1], (0, result_line())) if launch else (None, outcome)
                self.procs = []
                failure = br.build_port(config or self.config(), str(self.home))
                with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
                    failure = failure.ask(PACKET)
                self.assertIs(type(failure), brain_port.Failure, failure)
                self.assertEqual(failure.code, code)
                self.assertNotIn("STDERR", repr(failure))
                self.assertEqual(len(self.procs), 0 if launch else 1)
                if isinstance(outcome, OSError):  # a communicate error ends the tree before it propagates
                    self.assertEqual(self.procs[0].killed, 1)

    def test_runner_contract(self):
        runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        argv = argv_for(None, None)
        with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
            self.assertEqual(runner(argv, stdin=b"soru", timeout=5),
                             (0, "cevap".encode(), None, False, result_line()))
            argv = argv_for(None, None)
            self.outcome = (2, result_line())
            self.assertEqual(runner(argv, stdin=b"soru", timeout=5), (1, b"", None, False, None))
            argv = argv_for(None, None)
            self.outcome = subprocess.TimeoutExpired(["claude"], 5)
            with self.assertRaises(TimeoutError):
                runner(argv, stdin=b"soru", timeout=5)
            argv = argv_for(None, None)
            self.launch_error = PermissionError("denied")  # raised by Popen
            with self.assertRaises(PermissionError):
                runner(argv, stdin=b"soru", timeout=5)
            self.assertFalse(runner.cancel())  # a failed launch leaves no process to cancel
            with self.assertRaises(RuntimeError):  # no argv built for this call: nothing runs
                runner(argv, stdin=b"soru", timeout=5)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len(self.procs), 3)  # neither the failed launch nor the unbuilt call has a process

    def test_stdout_none_without_timeout_is_failed_not_timeout(self):
        # communicate may hand back stdout None (a failed reader thread on Windows): a failed result, never a timeout
        runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        self.outcome = (0, None)
        with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
            self.assertEqual(runner(argv_for(None, None), stdin=b"soru", timeout=5), (1, b"", None, False, None))
        self.assertEqual((len(self.procs), self.kills), (1, []))
        port = br.build_port(self.config(), str(self.home))
        with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
            failure = port.ask(PACKET)
        self.assertIs(type(failure), brain_port.Failure, failure)
        self.assertEqual(failure.code, "exit")

    def test_reply_carries_stdout_in_memory_only(self):  # BRAINCLIJSON1 K27 1
        reply = self.port().ask(PACKET)  # port() patches Popen; a nested with-patch would leak its mock
        self.assertIs(type(reply), brain_port.Reply)
        self.assertEqual(reply.cli_json, result_line())
        self.assertNotIn("cli_json", repr(reply))
        self.assertNotIn(result_line().decode(), repr(reply) + str(reply))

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
            self.assertEqual(args[:8], ["-I", "-c", br.SERVE_CODE, "--root", str(self.repo),
                                        "--home", str(self.home), "--record"])
            self.assertNotIn("-m", args)
            record = Path(args[8])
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
        self.assertEqual(self.procs, [])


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
                    "-I", "-c", br.SERVE_CODE, "--root", str(self.repo), "--home", str(self.home),
                    "--record", record)))
                self.assertEqual(argv, expected.argv)
                self.assertEqual(env, expected.env)

    def test_tool_server_never_resolves_from_the_brain_root(self):
        self.assertEqual(Path(br.TRUSTED_ROOT, "jarvis", "brain_runtime.py"), Path(br.__file__).resolve())
        self.assertNotIn("-m", br.SERVE_CODE)
        _runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        args = self.server_args(argv_for(None, None))
        self.assertEqual(args[:3], ["-I", "-c", br.SERVE_CODE])  # -I: no cwd, PYTHON* env or user site
        shadow = str(self.repo)  # the read root; a jarvis/ folder here must never be imported
        self.assertNotIn(shadow, br.SERVE_CODE)
        with mock.patch.object(sys, "path", [shadow, *sys.path]), \
                mock.patch("runpy.run_module") as run_module:
            exec(br.SERVE_CODE, {})  # noqa: S102  # nosec B102 - the launcher text itself, runpy mocked
            self.assertEqual(sys.path[0], br.TRUSTED_ROOT)
        run_module.assert_called_once_with("jarvis.brain_serve", run_name="__main__", alter_sys=True)

    def test_refused_build_raises_and_leaves_no_command(self):
        runner, argv_for, env = br.adapter(self.config(extra_flags=("--dangerously-skip-permissions",)),
                                           str(self.home))
        with self.assertRaises(ValueError) as caught:
            argv_for(None, None)
        self.assertIn("extra_flags_refused", str(caught.exception))
        self.assertEqual(env, {})
        with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen), self.assertRaises(RuntimeError):
            runner(("claude",), stdin=b"x", timeout=1)
        self.assertEqual(self.calls, [])
        self.assertEqual((self.procs, self.kills), ([], []))

    def test_argv_mismatch_runs_nothing(self):
        runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        argv = argv_for(None, None)
        with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen), self.assertRaises(RuntimeError):
            runner(argv[:-1], stdin=b"x", timeout=1)
        self.assertEqual(self.calls, [])
        self.assertEqual((self.procs, self.kills), ([], []))

    def test_records_file_is_refused_to_the_brain(self):
        record = self.home / "talk" / "state" / "brain_records" / "x.jsonl"
        record.parent.mkdir(parents=True)
        record.write_text("{}\n", encoding="utf-8")
        refused = brain_fs.resolve(self.home, "talk/state/brain_records/x.jsonl")
        self.assertIs(type(refused), brain_fs.Refusal, refused)


class BuildPortTest(Base):
    def test_building_starts_nothing(self):
        boom = AssertionError("must not be called")
        with mock.patch.object(br.subprocess, "Popen", side_effect=boom), \
                mock.patch.object(br.shutil, "which", side_effect=boom):
            port = br.build_port(self.config(), str(self.home))
        self.assertIs(type(port), brain_port.BrainPort)
        self.assertEqual(os.listdir(self.home), [])
        self.assertEqual(port._limit, 600)
        self.assertEqual(port._context_limit, 150000)

    def test_bad_config_is_a_typed_refusal(self):
        unavailable = bs.Refused("unavailable")
        self.assertIs(br.build_port(unavailable, str(self.home)), unavailable)
        self.assertIs(br.adapter(unavailable, str(self.home)), unavailable)
        for config in (None, (), {}, SimpleNamespace(timeout_seconds=5), self.config()._asdict()):
            with self.subTest(config=repr(config)[:40]):
                self.assertEqual(br.build_port(config, str(self.home)), bs.Refused("config_invalid"))
                self.assertEqual(br.adapter(config, str(self.home)), bs.Refused("config_invalid"))
        self.assertFalse(self.records().exists())

    def test_bad_service_root_is_a_typed_refusal(self):
        class SubPath(type(Path())):
            pass

        bad = [None, "", "relative", "C:", "C:relative", str(self.home) + "\x00x", bytes(str(self.home), "utf-8"),
               5, [str(self.home)], SubPath(self.home)]
        for root in bad:
            with self.subTest(root=repr(root)[:40]):
                self.assertEqual(br.build_port(self.config(), root), bs.Refused("service_root_invalid"))
                self.assertEqual(br.adapter(self.config(), root), bs.Refused("service_root_invalid"))
        self.assertIs(type(br.build_port(self.config(), self.home)), brain_port.BrainPort)  # exact Path is fine

    def test_hostile_service_root_never_raises(self):
        for root in [*HOSTILE_TEXT, *HOSTILE_PATH_PARTS]:
            with self.subTest(root=repr(root)[:40]):
                made = br.build_port(self.config(), root)
                self.assertIn(type(made), (bs.Refused, brain_port.BrainPort))

    def test_attachments_default_to_none_and_pass_through(self):  # BRAINVIEWSRV1: production callers pass none
        self.assertIsNone(inspect.signature(br.build_port).parameters["attachments"].default)
        source = SimpleNamespace(for_entry=lambda entry: [])
        with mock.patch.object(br, "adapter", wraps=br.adapter) as adapter:
            br.build_port(self.config(), str(self.home))
            br.build_port(self.config(), str(self.home), attachments=source)
        self.assertEqual([c.args[2] for c in adapter.call_args_list], [None, source])
        _runner, argv_for, _env = br.adapter(self.config(), str(self.home))  # fresh root: no attachment folder
        for entry in ("", "entry-1"):
            with self.subTest(entry=entry):
                argv = argv_for(None, None, entry)
                self.assertNotIn("--turn", argv)
                self.assertNotIn("--att-root", argv)

    def test_keywords_pass_through(self):
        clock = lambda: 7.0  # noqa: E731
        port = br.build_port(self.config(), str(self.home), clock=clock, limit_seconds=12, context_limit=99)
        self.assertEqual((port._clock, port._limit, port._context_limit), (clock, 12, 99))


class NeedsYouTest(Base):
    """NEEDSYOU1: needs_you comes from this call's record file, read after the call; nothing else changes."""

    def setUp(self):
        super().setUp()
        self.write = None  # f(path) run inside the fake CLI call: what the tool server left behind

    def fake_run(self, argv, **kwargs):
        if self.write is not None:
            self.write(Path(self.server_args(argv)[8]))
        return super().fake_run(argv, **kwargs)

    def ask(self, write):
        self.write = write
        port = self.port()
        reply = port.ask(PACKET)
        self.assertIs(type(reply), brain_port.Reply, reply)
        self.assertEqual(reply.text, "cevap")
        return reply, port._runner.counts["record_unread"]

    @staticmethod
    def writer(calls):
        def write(path):
            w = brain_record.Writer(str(path), clock=lambda: 1.5)
            w.start()
            for tool, outcome in calls:
                w(tool, outcome, "", "")
            w.close()
        return write

    @staticmethod
    def raw(*lines):
        def write(path):
            path.write_bytes(b"".join(line if line.endswith(b"\n") else line + b"\n"
                                      for line in (brain_record.START, *lines)))
        return write

    def test_propose_is_the_tool_server_name(self):
        self.assertIn(br.PROPOSE, brain_tools.TOOL_NAMES)
        self.assertIn(br.PROPOSE, bs.TOOL_NAMES)

    def test_needs_you_only_for_an_ok_propose(self):
        reads = [("read_file", "ok")] * 1000
        cases = [([], False), ([("propose", "refused")], False), ([("propose", "error")], False),
                 ([("propose", "ok")], True), (reads[:500] + [("propose", "ok")] + reads[500:], True),
                 ([("read_file", "ok"), ("search", "ok"), ("list_dir", "ok")], False)]
        for calls, expected in cases:
            with self.subTest(calls=calls[:2], n=len(calls)):
                reply, unread = self.ask(self.writer(calls))
                self.assertIs(reply.needs_you, expected)
                self.assertEqual(unread, 0)
                record, = [Path(self.server_args(argv)[8]) for argv, _ in self.calls[-1:]]
                self.assertTrue(record.is_file())  # the record is kept

    def test_corrupt_lines_are_skipped(self):
        ok = brain_record.encode(1, 1.5, "propose", "ok", "", "")
        for text in HOSTILE_TEXT[:5]:
            bad = json.dumps({"tool": "propose", "outcome": "ok", "x": text}).encode("ascii")
            for lines, expected in (([ok, bad, b"\xff not json"], True), ([bad, b"{}"], False)):
                with self.subTest(text=repr(text)[:30], expected=expected):
                    count = 1 if expected else 0
                    reply, unread = self.ask(self.raw(*lines, brain_record.end_line(count, 0)))
                    self.assertIs(reply.needs_you, expected)
                    self.assertEqual(unread, 0)

    def test_missing_or_unreadable_record_is_false_and_counted(self):
        ok = brain_record.encode(1, 1.5, "propose", "ok", "", "")
        cases = [None,  # no record file at all
                 self.raw(ok),  # never sealed
                 self.raw(ok, b"garbage", brain_record.end_line(2, 0)),  # a lost line
                 self.raw(ok, brain_record.end_line(1, 1)),  # a write failure
                 lambda path: path.write_bytes(ok),  # no start line
                 lambda path: path.mkdir()]  # not a file
        for n, write in enumerate(cases, 1):
            with self.subTest(case=n):
                reply, unread = self.ask(write)
                self.assertIs(reply.needs_you, False)
                self.assertEqual(unread, 1)

    def test_failed_call_reads_no_record(self):
        self.outcome = (2, result_line())
        self.write = self.writer([("propose", "ok")])
        port = self.port()
        with mock.patch.object(br.brain_record, "read") as read:
            reply = port.ask(PACKET)
        self.assertIs(type(reply), brain_port.Failure)
        self.assertEqual(reply.code, "exit")
        read.assert_not_called()
        self.assertEqual(port._runner.counts["record_unread"], 0)

    def test_counter_is_per_adapter(self):
        first, _, _ = br.adapter(self.config(), str(self.home))
        second, _, _ = br.adapter(self.config(), str(self.home))
        first.counts["record_unread"] += 1
        self.assertEqual(second.counts, {"record_unread": 0})


# The harmless child: starts a sleeping grandchild, writes "child grandchild" pids, then sleeps.
CHILD = """import os, subprocess, sys, time
g = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
with open(sys.argv[1] + '.part', 'w') as f:
    f.write('%d %d' % (os.getpid(), g.pid))
os.replace(sys.argv[1] + '.part', sys.argv[1])
time.sleep(60)
"""


def gone(pid):
    """Windows: True once pid has exited (waits up to 5 s on a SYNCHRONIZE handle)."""
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = kernel32.CloseHandle.argtypes = None
    handle = kernel32.OpenProcess(0x100000, False, pid)
    if not handle:
        return True
    try:
        return kernel32.WaitForSingleObject(ctypes.c_void_p(handle), 5000) == 0
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


class CancelTest(Base):
    """BRAINCANCEL1B: runner.cancel() ends the call's process tree; the call returns CANCELLED, never stdout."""

    def adapter(self):
        runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        return runner, argv_for

    def run_once(self, runner, argv_for):
        with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
            return runner(argv_for(None, None), stdin=b"soru", timeout=5)

    def test_cancel_mid_call_is_cancelled_not_the_stdout(self):
        runner, argv_for = self.adapter()
        seen = []
        self.during = lambda: seen.append(runner.cancel())
        result = self.run_once(runner, argv_for)  # the fake still hands back a full result line
        self.assertIs(result, br.CANCELLED)
        self.assertIsInstance(result, br.Cancelled)
        self.assertNotIsInstance(result, tuple)
        self.assertNotIn("cevap", repr(result))
        self.assertEqual(seen, [True])
        self.assertEqual(self.procs[0].killed, 1)
        self.assertEqual(len(self.kills), int(sys.platform == "win32"))
        self.assertEqual(runner.counts, {"record_unread": 0})  # no record read for a cancelled call

    def test_cancelled_turn_is_never_a_reply(self):
        port = self.port()
        self.during = lambda: port._runner.cancel()
        failure = port.ask(PACKET)
        self.assertIs(type(failure), brain_port.Failure, failure)
        self.assertEqual(failure.code, "runner_failed")  # not "timeout", not "exit"
        self.assertNotIn("cevap", repr(failure))

    def test_cancel_after_finish_is_a_no_op(self):
        runner, argv_for = self.adapter()
        self.assertFalse(runner.cancel())  # nothing running yet
        self.assertEqual(self.run_once(runner, argv_for)[:2], (0, "cevap".encode()))
        self.assertFalse(runner.cancel())
        self.assertEqual(self.kills, [])
        self.assertEqual(self.procs[0].killed, 0)
        self.assertEqual(self.run_once(runner, argv_for)[0], 0)

    def test_cancel_after_exit_before_the_slot_clears_is_a_no_op(self):
        runner, argv_for = self.adapter()
        seen = []
        self.after = lambda: seen.append(runner.cancel())  # the race window: reaped, slot still published
        self.assertEqual(self.run_once(runner, argv_for), (0, "cevap".encode(), None, False, result_line()))
        self.assertEqual(seen, [False])
        self.assertEqual(self.procs[0].killed, 0)
        self.assertEqual(self.kills, [])

    def test_cancel_while_an_exited_cli_still_holds_its_pipes_is_honoured(self):
        runner, argv_for = self.adapter()
        seen = []

        def during():  # the CLI exited, a grandchild still holds stdout: communicate has not returned
            self.procs[0].exited = 0
            seen.append(runner.cancel())
        self.during = during
        self.assertIs(self.run_once(runner, argv_for), br.CANCELLED)
        self.assertEqual(seen, [True])
        self.assertEqual(self.procs[0].killed, 1)

    @unittest.skipUnless(sys.platform == "win32", "taskkill is the Windows tree kill")
    def test_tree_kill_runs_the_absolute_system32_taskkill(self):
        runner, argv_for = self.adapter()
        self.during = runner.cancel
        self.assertIs(self.run_once(runner, argv_for), br.CANCELLED)
        self.assertEqual(len(self.kills), 1)
        exe = self.kills[0][0]
        self.assertTrue(Path(exe).is_absolute(), exe)
        expected = Path(os.environ["SYSTEMROOT"], "System32", "taskkill.exe")
        self.assertEqual(os.path.normcase(exe), os.path.normcase(str(expected)))
        self.assertEqual(self.kills[0][1:], ["/F", "/T", "/PID", str(FakeProc.pid)])

    def test_cancel_twice_gives_one_result(self):
        runner, argv_for = self.adapter()
        seen = []
        self.during = lambda: seen.extend([runner.cancel(), runner.cancel()])
        self.assertIs(self.run_once(runner, argv_for), br.CANCELLED)
        self.assertEqual(seen, [True, False])
        self.assertEqual(self.procs[0].killed, 1)
        self.assertEqual(len(self.kills), int(sys.platform == "win32"))
        self.during = None
        self.assertFalse(runner.cancel())
        self.assertEqual(self.run_once(runner, argv_for)[0], 0)  # a cancel never sticks to the next call

    def test_timeout_still_raises_and_ends_the_tree(self):
        runner, argv_for = self.adapter()
        self.outcome = subprocess.TimeoutExpired(["claude"], 5)
        with self.assertRaises(TimeoutError):
            self.run_once(runner, argv_for)
        self.assertEqual(self.procs[0].killed, 1)
        self.assertEqual(len(self.kills), int(sys.platform == "win32"))
        self.assertEqual(self.procs[0].reaps, [br.KILL_SECONDS])  # one bounded reap after the kill

    def test_cancel_ends_the_child_and_its_grandchild(self):
        real = subprocess.Popen
        out = []

        def popen(argv, **kwargs):
            if str(argv[0]).lower().endswith("taskkill.exe"):
                return real(argv, **kwargs)
            return real([sys.executable, "-I", "-c", CHILD, str(pids)], cwd=kwargs["cwd"], env=kwargs["env"],
                        stdin=kwargs["stdin"], stdout=kwargs["stdout"], stderr=kwargs["stderr"])
        runner, argv_for = self.adapter()
        argv = argv_for(None, None)
        with tempfile.TemporaryDirectory() as scratch, mock.patch.object(br.subprocess, "Popen", side_effect=popen):
            pids = Path(scratch, "pids")
            worker = threading.Thread(target=lambda: out.append(runner(argv, stdin=b"soru", timeout=60)))
            worker.start()
            try:
                for _ in range(600):
                    if pids.is_file() or not worker.is_alive():
                        break
                    threading.Event().wait(0.05)
                self.assertTrue(pids.is_file(), out)
                child, grandchild = map(int, pids.read_text(encoding="ascii").split())
                self.assertTrue(runner.cancel())
                worker.join(30)
                self.assertFalse(worker.is_alive())
            finally:
                runner.cancel()
                worker.join(30)
        self.assertEqual(out, [br.CANCELLED])
        if sys.platform == "win32":  # POSIX ends the direct child only (shortcut in _end_tree)
            self.assertTrue(gone(child))
            self.assertTrue(gone(grandchild))


def short_alias(target):
    """target's real 8.3 ("~") name on a Windows volume that keeps them, else None."""
    if sys.platform != "win32":
        return None
    import ctypes
    buf = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetShortPathNameW(str(target), buf, len(buf))
    return buf.value if 0 < size < len(buf) and "~" in buf.value else None


@contextlib.contextmanager
def fake_long_names(longs):
    """GetLongPathNameW as a dict lookup on any OS (platform seen as win32); yields the texts looked up."""
    asked = []

    def lookup(text, buf, size):
        asked.append(text)
        buf.value = longs.get(text, "")
        return len(buf.value)
    with mock.patch.object(br, "sys", SimpleNamespace(platform="win32", executable=sys.executable)), \
            mock.patch("ctypes.windll", SimpleNamespace(kernel32=SimpleNamespace(GetLongPathNameW=lookup)),
                       create=True):
        yield asked


class LongRootTest(Base):
    """BRAINHOMELONG1: the tool server gets the resolved (long-name) service root for --home and --record."""

    def check_long_root(self, alias):
        self.assertIn("~", alias)
        _runner, argv_for, _env = br.adapter(self.config(), alias)
        args = self.server_args(argv_for(None, None))
        self.assertEqual(args[5:7], ["--home", str(self.home)])
        self.assertEqual(args[7], "--record")
        self.assertEqual(Path(args[8]).parent, self.records())
        self.assertNotIn("~", args[6] + args[8])
        self.assertTrue(self.records().is_dir())

    def test_tilde_root_resolves_for_home_and_record(self):
        real = short_alias(self.home)
        if real is not None:  # a Windows volume with 8.3 names: the real lookup, no fakes
            self.check_long_root(real)
        # Every OS, and Windows without 8.3 names: the same expansion through a faked lookup, so the test never
        # passes on an unexpanded root (no skip: the runner allows none here).
        alias = str(self.home.parent / "SERVIC~1")
        with fake_long_names({alias: str(self.home)}) as asked:
            self.check_long_root(alias)
        self.assertEqual(asked, [alias])


class StaticTest(unittest.TestCase):
    def test_only_write_is_the_records_folder(self):
        writes = {"mkdir", "makedirs", "write", "write_text", "write_bytes", "touch", "rename", "replace",
                  "symlink_to", "copy", "copy2", "copyfile", "copytree", "move", "open", "mkstemp", "mkdtemp",
                  "NamedTemporaryFile"}
        calls = [ast.unparse(n.func) for n in ast.walk(ast.parse(SOURCE.read_text(encoding="utf-8")))
                 if isinstance(n, ast.Call)
                 and (getattr(n.func, "attr", None) or getattr(n.func, "id", None)) in writes]
        self.assertEqual(calls, ["records.mkdir"])

    def test_plain_and_unc_roots_pass_unchanged(self):
        # No lookup: a UNC or device root in any slash spelling (even with "~") and a root without "~" reach
        # --home exactly as given; the lookup is faked so this holds, and is checked, on every OS.
        roots = (r"\\host\share~1\svc", "//host/a~b/svc", "\\/host\\share\\WORK~1", "/\\host\\share\\WORK~1",
                 "\\\\?\\UNC\\host\\share\\WORK~1", "\\\\?\\C:\\WORK~1", "\\\\.\\C:\\WORK~1", "//?/C:/WORK~1",
                 r"C:\no-tilde\svc", r"Z:\mapped\svc")
        for root in roots:
            with self.subTest(root=root), fake_long_names({root: r"C:\expanded"}) as asked:
                self.assertEqual(br._long_name(root), root)
                self.assertEqual(asked, [])
        with fake_long_names({r"C:\WORK~1": r"C:\expanded"}) as asked:  # the fake itself is reached
            self.assertEqual(br._long_name(r"C:\WORK~1"), r"C:\expanded")
        self.assertEqual(asked, [r"C:\WORK~1"])
        self.assertEqual(br._long_name(r"C:\missing~1\nope"), r"C:\missing~1\nope")  # lookup fails: kept

    def test_reads_only_the_record_never_the_proposal_box(self):
        text = SOURCE.read_text(encoding="utf-8")
        for name in ("inbox", "talk_box_store", "talk_inbox", "talk_home"):
            self.assertNotIn(name, text)
        reads = {"open", "read", "read_text", "read_bytes", "iterdir", "glob", "rglob", "listdir", "scandir",
                 "walk", "stat", "exists", "is_file", "unlink", "remove", "rmdir", "rmtree"}
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name in reads:
                self.assertEqual(ast.unparse(func), "brain_record.read")  # the one file read here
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

    def test_no_new_dependency(self):
        # Acceptance 3: the cancel path (threading, ctypes, taskkill.exe) adds no package, no new jarvis module
        # and no outside executable; lazy imports inside functions count too (ast.walk sees them).
        # The program set is pinned too: the CLI lookup, the built argv and taskkill from System32 only.
        # K51 a approved exactly one more module: jarvis.brain_turn_manifest (BRAINVIEWSRV1).
        self.assertEqual(_dependencies(SOURCE.read_text(encoding="utf-8")),
                         {"jarvis.brain_port", "jarvis.brain_record", "jarvis.brain_session", "jarvis.brain_serve",
                          "jarvis.brain_turn_manifest",
                          "exe:taskkill.exe", "dll:kernel32", "which:CLI", "run:list(command.argv)", "run:taskkill"})

    def test_dependency_scan_catches_every_spelling(self):
        cases = {
            "import psutil": "psutil",
            "def f():\n    import psutil.os": "psutil",
            "from psutil import Process": "psutil",
            "import json, win32api as w": "win32api",
            "from . import helper": "relative",
            "from .x import y": "relative",
            "from jarvis import brain_tools": "jarvis.brain_tools",
            "from jarvis.face import view": "jarvis.face",
            "import jarvis.desktop": "jarvis.desktop",
            "__import__('psutil')": "dynamic:__import__",
            "import importlib\nimportlib.import_module('psutil')": "dynamic:import_module",
            "x = 'PSKILL.EXE'": "exe:pskill.exe",
            "x = ['wmic.exe ', 'process']": "exe:wmic.exe",
            "x = 'powershell'": "exe:powershell",
            "x = 'pwsh.exe'": "exe:pwsh.exe",
            "x = 'TASKKILL.EXE /F'": "exe:taskkill.exe",
            "os.system('pskill 1')": "run:'pskill 1'",
            "subprocess.run(['taskkill', '/F'])": "run:'taskkill'",
            "subprocess.run([sys.executable, '-c', 'import psutil'])": "run:sys.executable",
            "subprocess.run([shutil.which('wsl'), 'kill'])": "which:'wsl'",
            "ctypes.windll.ntdll.NtTerminateProcess(h, 1)": "dll:ntdll",
            "ctypes.WinDLL('psapi.dll')": "dynamic:WinDLL",
            "ctypes.cdll.LoadLibrary('psapi')": "dynamic:LoadLibrary",
            "SERVE_MODULE = 'jarvis.desktop'": "jarvis.desktop",
            "imp = importlib.import_module\nimp('psutil')": "dynamic:import_module",
            "import builtins": "dynamic:builtins",
            "exec('import psutil')": "dynamic:exec",
            "from runpy import run_module": "dynamic:runpy",
            "import importlib.util": "dynamic:importlib",
            "pkgutil.resolve_name('psutil:Process')": "dynamic:resolve_name",
            "sys.modules['psutil']": "dynamic:modules",
            "os.startfile('x')": "dynamic:startfile",
            "try:\n    import psutil\nexcept ImportError:\n    psutil = None": "psutil",
            "if TYPE_CHECKING:\n    import psutil": "psutil",
            # BRAINCANCEL1B-PSFIX2 F3: a launch spelled with keywords is pinned too
            "subprocess.Popen(args=['pskill', '1'])": "run:'pskill'",
            "subprocess.run(args='wsl kill', shell=True)": "run:'wsl kill'",
            "subprocess.check_output(args=(exe, '-c'))": "run:exe",
            "subprocess.Popen(['x'], executable='psexec')": "run:'psexec'",
            "subprocess.Popen(executable=helper, args=['x'])": "run:helper",
            "shutil.which(cmd='wsl')": "which:'wsl'",
            "os.system(command='pskill 1')": "run:'pskill 1'",
            "os.execv(path=tool, argv=['t'])": "run:tool",
            "subprocess.run(**opts)": "run:opts",
            "subprocess.run(*parts)": "run:*parts",
        }
        for code, found in cases.items():
            with self.subTest(code=code):
                self.assertIn(found, _dependencies(code))
        self.assertEqual(_dependencies("import json, subprocess\nfrom pathlib import Path\nx = 'claude'\ny = 'see .exe'"),
                         set())

    def test_forbidden_names_absent(self):
        text = SOURCE.read_text(encoding="utf-8")
        for name in ("brain_tools", "brain_fs", "talk_home", "local_service", "jarvis.face", "def heartbeat",
                     "project_folders"):
            self.assertNotIn(name, text)


_DYNAMIC = {"__import__", "import_module", "exec", "eval", "startfile", "CDLL", "WinDLL", "OleDLL", "PyDLL",
            "LoadLibrary", "resolve_name", "spec_from_file_location", "run_module", "run_path", "modules"}
_LAUNCH = {"Popen", "run", "call", "check_call", "check_output", "getoutput", "getstatusoutput", "which", "system",
           "popen", "spawnv", "spawnl", "execv", "execl"}
_PROGRAM_KEYWORDS = {"args", "executable", "cmd", "command", "file", "path"}  # Popen/run, which, os.system/execv
_IMPORT_MACHINERY = {"importlib", "runpy", "pkgutil", "builtins", "zipimport"}
_DLL_ROOTS = ("windll", "oledll", "cdll", "pydll")
_PROGRAMS = {"powershell", "pwsh", "wmic", "cmd", "pskill", "taskkill", "schtasks", "wsl"}


def _dependencies(text):
    """Every non-stdlib import, dynamic import, DLL, started program and named executable in a module's source.

    shortcut: static only, so computed names (getattr(builtins, '__imp' + 'ort__')) pass; a review still reads the diff.
    """
    found = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.ImportFrom) and (node.level or not node.module):
            found.add("relative")
            continue
        if isinstance(node, ast.Import):
            modules = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [f"{node.module}.{a.name}" if node.module == "jarvis" else node.module for a in node.names]
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in _LAUNCH:  # pin what every process start / tool lookup names, positional or keyword
                named = [k.value for k in node.keywords if k.arg in _PROGRAM_KEYWORDS or k.arg is None]  # None: **
                for arg in node.args[:1] + named:
                    arg = arg.elts[0] if isinstance(arg, (ast.List, ast.Tuple)) and arg.elts else arg
                    found.add(f"{'which' if name == 'which' else 'run'}:{ast.unparse(arg)}")
            continue
        elif isinstance(node, (ast.Name, ast.Attribute)):  # also catches an alias: imp = importlib.import_module
            name = getattr(node, "attr", None) or getattr(node, "id", None)
            if name in _DYNAMIC:
                found.add(f"dynamic:{name}")
            elif isinstance(node, ast.Attribute) and ast.unparse(node.value).endswith(_DLL_ROOTS):
                found.add(f"dll:{name.lower()}")  # ctypes.windll.<dll>: a DLL is a dependency too
            continue
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            words = node.value.strip().lower().split()
            word = words[0] if words else ""  # a command line counts by its program: 'pskill 1'
            if word.endswith(".exe") or word in _PROGRAMS:
                found.add(f"exe:{word}")
            modules = [node.value] if all(p.isidentifier() for p in node.value.split(".")) else []
            modules = [m for m in modules if m.startswith("jarvis.")]  # a module named by string (runpy)
        else:
            continue
        for module in modules:
            parts = module.split(".")
            if parts[0] == "jarvis":
                found.add(".".join(parts[:2]))
            elif parts[0] in _IMPORT_MACHINERY:
                found.add(f"dynamic:{parts[0]}")
            elif parts[0] not in sys.stdlib_module_names:
                found.add(parts[0])
    return found


if __name__ == "__main__":
    unittest.main()
