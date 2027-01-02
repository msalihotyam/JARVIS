"""BRAINRUNTIME1C: brain runtime adapter. Fake subprocess.Popen and fake which; no CLI or network.

BRAINCANCEL1B: one tree test starts a harmless child Python that starts a sleeping grandchild.
"""

import ast
import contextlib
import ctypes
import datetime
import inspect
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import brain_choice, brain_fs, brain_port, brain_record, brain_standby, brain_tools
from jarvis import brain_runtime as br
from jarvis import brain_session as bs
from jarvis.connectors.claude_code import PROHIBITED_BILLING_ENV_VARS
from jarvis.trusted_exec import NO_CONSOLE_WINDOW
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each

SOURCE = Path(br.__file__)
PACKET = "PACKET-SENTINEL-çay \u2028 soru"
STDERR = b"STDERR-SENTINEL"
FIXED_NOW = datetime.datetime(2026, 12, 16, 17, 20, 59, tzinfo=datetime.timezone(datetime.timedelta(hours=3)))
TIME_LINE = "[Yerel saat: 16.12.2026 17:20 Çarşamba UTC+03:00]\n"
REAL_NOW = br._now  # before Base pins it


def result_line(text="cevap", **over):
    payload = {"type": "result", "is_error": False, "result": text, "session_id": "sess-1"}
    payload.update(over)
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


REAL_RESUME = br._resume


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
            partial = getattr(self.test, "partial", b"")  # what the CLI had printed when its tree was ended
            if self.args is not None and isinstance(partial, BaseException):
                raise partial
            return partial if self.args is not None else b"", b""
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
        self.outcome, self.partial = (0, result_line()), b""
        self.kills, self.procs, self.during, self.after, self.launch_error = [], [], None, None, None
        # POLISHC5: a FakeProc has no thread to resume; a real process still goes through the real _resume.
        self.resumes, self.resume_ok, self.kernel = [], True, None
        resume = mock.patch.object(br, "_resume", side_effect=self.fake_resume)
        resume.start()
        self.addCleanup(resume.stop)
        now = mock.patch.object(br, "_now", return_value=FIXED_NOW)  # CLOCK1: the wall clock is pinned
        now.start()
        self.addCleanup(now.stop)

    def fake_resume(self, proc):
        if not isinstance(proc, FakeProc):
            return REAL_RESUME(proc)
        self.resumes.append(proc)
        if self.kernel is not None:  # POLISHC5FIX: one ordered log, so a resume before the job step shows
            self.kernel.log.append(("resume", proc._handle))
        return self.resume_ok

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
        for flag in ("--session-id", "--resume"):  # E1WIRE2RLFIX: the CLI answers under the id it was started with
            if flag in argv:
                out = out.replace(b'"sess-1"', json.dumps(argv[argv.index(flag) + 1]).encode("utf-8"))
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
                                                resumable=False, max_budget_usd=2.0))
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


class BudgetTest(Base):
    def test_runtime_budget_is_two_usd(self):
        # BRAINBUDGET1: the argv brain_runtime actually runs carries the 2 USD cap; turns stay 8.
        self.assertEqual(br.MAX_BUDGET_USD, 2.0)
        self.port().ask(PACKET)
        (argv, _), = self.calls
        self.assertEqual(argv[argv.index("--max-budget-usd") + 1], "2.0000")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "8")

    def test_session_default_budget_unchanged(self):
        default = bs.BrainConfig(command=self.cli, root=str(self.repo), model=br.MODEL,
                                 tool_server_command=sys.executable)
        self.assertEqual((default.max_budget_usd, default.max_turns), (1.0, 8))
        argv = bs.build(default).argv
        self.assertEqual(argv[argv.index("--max-budget-usd") + 1], "1.0000")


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
        self.assertEqual(sent, {"type": "user", "message": {"role": "user", "content": TIME_LINE + PACKET}})
        self.assertTrue(kwargs["input"].endswith(b"\n"))
        self.assertNotIn(PACKET, " ".join(argv))
        # One scrubbed mapping: the run gets it, BrainPort checks the same names.
        env = kwargs["env"]
        self.assertEqual(env, port._env)
        self.assertEqual(env, bs.build(self.config()).env)
        for name in env:
            self.assertFalse(name.upper().startswith("ANTHROPIC_"), name)
            self.assertNotIn(name.upper(), brain_port.METERED_ENV)

    def test_profile_copy_keeps_runner_env(self):
        # DORASCREEN2: the port gets only the USERPROFILE key for its Dora screen; the run env is the build env.
        built = bs.build(self.config()).env
        port = self.port()
        self.assertEqual(port._env, {k: v for k, v in built.items() if k == "USERPROFILE"})
        port.ask(PACKET)
        (argv, kwargs), = self.calls
        self.assertEqual(repr(sorted(kwargs["env"].items())).encode("utf-8"), repr(sorted(built.items())).encode("utf-8"))

    def test_profile_copy_needs_exact_key(self):
        # DORASCREEN2R2FIX: the build env is set here (not the pinned environ); only a plain-str USERPROFILE key is copied.
        class Key(str):
            pass

        real, prof, config = bs.build, "C:\\Users\\x", self.config()

        def port_with(key):
            def build(cfg, *args):
                command = real(cfg, *args)
                if cfg is not config:  # the adapter builds from a copy; its runner env stays real
                    return command
                return command._replace(env={**{k: v for k, v in command.env.items() if k != "USERPROFILE"}, key: prof})
            with mock.patch.object(bs, "build", side_effect=build):
                return self.port(config)

        self.assertEqual(port_with("USERPROFILE")._env.get("USERPROFILE"), prof)
        port = port_with(Key("USERPROFILE"))
        self.assertNotIn("USERPROFILE", port._env)
        self.assertIsNone(port._profile)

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


class ClockLineTests(Base):
    """CLOCK1: one local time line ahead of each turn's packet; the clock is injected (Base pins FIXED_NOW)."""

    def at(self, *when, hours=3, minutes=0):
        tz = datetime.timezone(datetime.timedelta(hours=hours, minutes=minutes))
        return datetime.datetime(*when, tzinfo=tz)

    def send(self, packet=b"soru"):
        """The content and argv of one run through the adapter's runner."""
        runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
            self.assertEqual(runner(argv_for(None, None), packet, 5)[0], 0)
        argv, kwargs = self.calls[-1]
        self.assertTrue(kwargs["input"].endswith(b"\n"))
        argv = [re.sub(r"[0-9a-f]{32}\.jsonl", "<record>.jsonl", a) for a in argv]  # each run's own record file
        return json.loads(kwargs["input"].decode("utf-8"))["message"]["content"], argv

    def test_time_line_is_first_and_exact(self):
        self.send()
        self.assertEqual(self.calls[-1][1]["input"], (
            '{"type": "user", "message": {"role": "user", "content": '
            '"[Yerel saat: 16.12.2026 17:20 Çarşamba UTC+03:00]\\nsoru"}}\n').encode("utf-8"))

    def test_exact_line_at_another_offset(self):
        cases = ((self.at(2026, 1, 5, 8, 7, hours=-5, minutes=-30), "[Yerel saat: 05.01.2026 08:07 Pazartesi UTC-05:30]\n"),
                 (self.at(2027, 2, 28, 0, 0, hours=0), "[Yerel saat: 28.02.2027 00:00 Pazar UTC+00:00]\n"),
                 (self.at(2026, 6, 19, 23, 59, hours=5, minutes=45), "[Yerel saat: 19.06.2026 23:59 Cuma UTC+05:45]\n"))
        for when, expected in cases:
            with self.subTest(when=when), mock.patch.object(br, "_now", return_value=when):
                self.assertEqual(br._time_line(), expected)

    def test_each_turkish_day_name(self):
        names = ("Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar")
        for offset, name in enumerate(names):  # 14.12.2026 is a Monday
            with self.subTest(name=name), mock.patch.object(br, "_now", return_value=self.at(2026, 12, 14 + offset, 9, 5)):
                self.assertEqual(br._time_line(), f"[Yerel saat: {14 + offset}.12.2026 09:05 {name} UTC+03:00]\n")

    def test_real_clock_gives_a_line(self):  # form only, never the value: a clock without an offset gives no line
        with mock.patch.object(br, "_now", REAL_NOW):
            self.assertIsNotNone(REAL_NOW().utcoffset())
            self.assertRegex(br._time_line(), r"\A\[Yerel saat: [^\]\n]+ UTC[+-][0-9]{2}:[0-9]{2}\]\n\Z")

    def test_time_line_is_at_most_20_tokens_long(self):  # the slice's measure: 60 characters
        pattern = (r"\[Yerel saat: [0-9]{2}\.[0-9]{2}\.[0-9]{4} [0-9]{2}:[0-9]{2} "
                   r"(Pazartesi|Salı|Çarşamba|Perşembe|Cuma|Cumartesi|Pazar) UTC[+-][0-9]{2}:[0-9]{2}\]\n")
        for day in range(7):
            for hours in (-12, -9, 0, 3, 14):
                with self.subTest(day=day, hours=hours), mock.patch.object(
                        br, "_now", return_value=self.at(2026, 12, 14 + day, 23, 59, hours=hours)):
                    line = self.send()[0].removesuffix("soru")
                    self.assertIsNotNone(re.fullmatch(pattern, line), line)
                    self.assertLessEqual(len(line), 60)

    def test_broken_clock_sends_the_packet_without_a_line(self):
        broken = [{"side_effect": e} for e in (OSError("clock"), OverflowError(), ValueError(), RuntimeError())]
        broken += [{"return_value": v} for v in (datetime.datetime(2026, 12, 16, 17, 20), None, "16.12.2026",
                                                 datetime.date(2026, 12, 16))]
        for clock in broken:
            with self.subTest(clock=clock), mock.patch.object(br, "_now", **clock):
                self.send()
                self.assertEqual(self.calls[-1][1]["input"],
                                 b'{"type": "user", "message": {"role": "user", "content": "soru"}}\n')

    def test_packet_at_the_limit_with_the_line_is_refused_or_fits(self):
        """Fits: the packet always goes; the line only when both stay within MAX_PACKET_BYTES (in bytes)."""
        room = bs.MAX_PACKET_BYTES - len(TIME_LINE.encode("utf-8"))
        content, _argv = self.send(b"x" * room)
        self.assertEqual(content, TIME_LINE + "x" * room)
        self.assertEqual(len(content.encode("utf-8")), bs.MAX_PACKET_BYTES)
        for size in (room + 1, bs.MAX_PACKET_BYTES):
            with self.subTest(size=size):
                self.assertEqual(self.send(b"x" * size)[0], "x" * size)
        runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        with self.assertRaises(ValueError):  # the packet's own bound is unchanged
            runner(argv_for(None, None), b"x" * (bs.MAX_PACKET_BYTES + 1), 5)

    def test_nothing_else_in_the_content_changes(self):
        def check(text):
            packet = text.encode("utf-8", "replace")
            with mock.patch.object(br, "_now", side_effect=OSError):
                plain, plain_argv = self.send(packet)
            timed, timed_argv = self.send(packet)
            self.assertEqual(plain, packet.decode("utf-8"))
            self.assertEqual(timed, TIME_LINE + plain)
            self.assertEqual(timed_argv, plain_argv)  # the cached prefix (persona, formats, argv) is untouched
        each(self, HOSTILE_TEXT + ("[Yerel saat: sahte]\n" + PACKET, ""), check)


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

    def test_persona_reaches_the_production_argv(self):
        _runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        argv = argv_for(None, None)
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "--append-system-prompt-file"],
                         [str(bs.PERSONA_PATH), str(bs.FORMATS_PATH)])  # CHARTPROMPT1: persona, then formats
        self.assertNotIn("--append-system-prompt", argv)
        self.assertEqual(argv[argv.index("--append-system-prompt-file") + 1], str(bs.PERSONA_PATH))

    def test_fake_cli_reads_the_persona_from_its_path(self):
        real, read = self.fake_run, []

        def cli(argv, **kwargs):  # does what the real CLI does with the flag: opens the value from its own cwd
            read.append((Path(kwargs["cwd"]) / argv[argv.index("--append-system-prompt-file") + 1]).read_bytes())
            return real(argv, **kwargs)
        self.fake_run = cli
        reply = self.port().ask(PACKET)
        self.assertIs(type(reply), brain_port.Reply, reply)
        self.assertEqual(read, [bs.PERSONA_PATH.read_bytes()])
        (argv, _kwargs), = self.calls
        self.assertTrue(Path(argv[argv.index("--append-system-prompt-file") + 1]).is_absolute())
        self.assertNotIn(bs.PERSONA_PATH.read_bytes().decode("utf-8"), argv)

    def test_missing_persona_refuses_and_runs_nothing(self):
        config = self.config()
        with mock.patch.object(bs, "PERSONA_PATH", self.tmp / "absent.md"):
            runner, argv_for, env = br.adapter(config, str(self.home))
            with self.assertRaises(ValueError) as caught:
                argv_for(None, None)
        self.assertIn("persona_missing", str(caught.exception))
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


class PickArgvTest(Base):
    """BRAINPICK1: the injected pick reaches --model / --effort; a missing, odd or raising pick keeps the config's."""

    def argv(self, choice, config=None):
        call_id = SimpleNamespace(hex="0123456789abcdef0123456789abcdef")
        with mock.patch.object(br.uuid, "uuid4", return_value=call_id):
            _runner, argv_for, _env = br.adapter(config or self.config(), str(self.home), choice=choice)
            return argv_for(None, None)

    def flags(self, choice):
        argv = self.argv(choice)
        return argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1] if "--effort" in argv else None

    def test_alias_reaches_argv(self):
        self.assertEqual(self.flags(None), (br.MODEL, br.EFFORT))
        for pick in [(family, effort) for family in brain_choice.brain_override.FAMILIES
                     for effort in ("low", "max", None)]:
            with self.subTest(pick=pick):
                self.assertEqual(self.flags(lambda pick=pick: pick), pick)
        default = self.argv(None)
        picked = self.argv(lambda: ("opus", "max"))
        self.assertEqual(len(picked), len(default))  # only the two values differ, every other flag stays
        self.assertEqual([a for a, b in zip(default, picked) if a != b], [br.MODEL, br.EFFORT])

        def boom():
            raise RuntimeError("boom")

        def check(choice):
            self.assertEqual(self.argv(choice), default)
        each(self, [lambda: None, boom, lambda: "opus", lambda: ("opus",), lambda: ("opus", "max", "x"),
                    lambda: (5, "max"), lambda: ("opus", 5), lambda: ["opus", "max"]], check)

    def test_the_saved_file_reaches_argv_and_a_bad_one_keeps_the_default(self):
        root = Path(self.home, "svc")
        default = self.argv(None)
        pick = lambda: brain_choice.load(root)  # noqa: E731 - what service_host injects
        self.assertEqual(self.argv(pick), default)  # no file: byte-identical to today's argv
        brain_choice.save(root, "sonnet", "low")
        self.assertEqual(self.flags(pick), ("sonnet", "low"))
        brain_choice.path(root).write_bytes(b'{"family": "gpt", "effort": "high"}')
        self.assertEqual(self.argv(pick), default)

    def test_build_port_forwards_the_pick(self):
        pick = lambda: ("haiku", None)  # noqa: E731
        with mock.patch.object(br, "adapter", wraps=br.adapter) as spy:
            self.assertIs(type(br.build_port(self.config(), str(self.home), choice=pick)), brain_port.BrainPort)
        self.assertIs(spy.call_args.args[4], pick)


class CallId:
    """E1WIRE2RLFIX: uuid4 as the runtime uses it: .hex names the call's record, str() is a warm session's id."""
    hex = "0123456789abcdef0123456789abcdef"

    def __str__(self):
        return OWN


OWN = "01234567-89ab-cdef-0123-456789abcdef"


def init_line(model="claude-opus-5-6", **over):
    """The CLI's first stdout event: it names the model the run started with."""
    return json.dumps({"type": "system", "subtype": "init", "session_id": "sess-1", "model": model, **over}).encode("utf-8")


def said_line(model="claude-opus-5-6", **over):
    """One assistant event of the turn itself; parent_tool_use_id names a subagent's event."""
    return json.dumps({"type": "assistant", "parent_tool_use_id": None, "session_id": "sess-1",
                       "message": {"role": "assistant", "model": model, "content": []}, **over}).encode("utf-8")


class WriterTest(Base):
    """TGMODELLINE2: a reply carries the model id and the effort of the very run that wrote it."""

    def run_of(self, *lines, code=0, config=None):
        self.outcome = (code, b"\n".join(lines))
        return self.port(config).ask(PACKET)

    def test_a_reply_carries_the_model_and_the_effort_of_its_run(self):
        got = self.run_of(init_line(), said_line(), result_line())
        self.assertEqual(got.writer, ("claude-opus-5-6", "high"))
        got = self.run_of(init_line("claude-sonnet-5-6"), result_line(), config=self.config(effort="low"))
        self.assertEqual(got.writer, ("claude-sonnet-5-6", "low"))  # no assistant event: the init event's word
        self.assertEqual(self.run_of(init_line(), result_line(), config=self.config(effort=None)).writer,
                         ("claude-opus-5-6", ""))

    def test_the_last_event_of_the_turn_itself_names_the_model(self):
        got = self.run_of(init_line("claude-fable-5-2"), said_line("claude-fable-5-2"), said_line("claude-opus-5-6"),
                          said_line("claude-haiku-5-5", parent_tool_use_id="toolu_1"), result_line())
        self.assertEqual(got.writer, ("claude-opus-5-6", "high"))  # the CLI changed the model; a helper's is not it

    def test_neg_an_output_without_a_sure_model_has_no_writer(self):
        double = b'{"type":"system","subtype":"init","model":"claude-opus-5-6","model":"claude-haiku-5-5"}'
        ok, done = said_line(), {"type": "result", "subtype": "init", "model": "claude-opus-5-6"}

        def check(lines):
            self.assertEqual(br._writer((0, "x", None, False, b"\n".join(lines)), "high"), ())
        each(self, [[], [b""], [b"not json"], [b"[1]", b"5", b"null"], [init_line(None)], [init_line("")],
                    [init_line(5)], [init_line(["claude-opus-5-6"])], [said_line(5)], [said_line("")],
                    [init_line(), said_line(message="x"), said_line({"a": 1})],
                    [init_line(subtype="other")], [init_line(type="user")], [json.dumps(done).encode()],
                    [said_line(parent_tool_use_id="toolu_1")], [ok, double], [double, ok], [ok, b'"\xff"'],
                    [ok, deep_json(100_000).encode()]], check)

    def test_a_line_that_is_no_event_does_not_hide_the_model(self):
        for noise in (b"", b"not json", b"[1]", b"5", b"null", b'{"type": 5}', b"\r"):
            with self.subTest(noise=noise):
                self.assertEqual(br._writer((0, "x", None, False, b"\n".join((noise, said_line(), noise))), "low"),
                                 ("claude-opus-5-6", "low"))

    def test_neg_a_run_that_gave_no_answer_has_no_writer(self):
        out = said_line()
        for result in (None, "x", (), (0, "x", None, False), (1, "x", None, False, out), (0, "x", None, False, None),
                       (0, "x", None, False, out.decode()), [0, "x", None, False, out]):
            with self.subTest(result=repr(result)[:60]):
                self.assertEqual(br._writer(result, "high"), ())

    def test_neg_a_run_that_fails_takes_the_mark_of_the_run_before_it_away(self):
        runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        self.assertEqual(runner.writer, ())
        self.outcome = (0, b"\n".join((said_line(), result_line())))
        with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
            runner(argv_for(None, None), b"x", 5)
            self.assertEqual(runner.writer, ("claude-opus-5-6", "high"))
            with self.assertRaises(RuntimeError):
                runner(("x",), b"x", 5)  # no command was built: no run at all
        self.assertEqual(runner.writer, ())

    def test_neg_the_port_takes_only_an_exact_pair_of_words_from_its_runner(self):
        class Word(str):
            pass

        class Broken:
            @property
            def writer(self):
                raise OSError("boom")

        good = ("claude-opus-5-6", "high")
        self.assertEqual(brain_port._writer_of(SimpleNamespace(writer=good)), good)
        for bad in (None, (), good[:1], good + ("x",), list(good), ("claude-opus-5-6", None), (5, "high"),
                    (Word("claude-opus-5-6"), "high"), "ab"):
            with self.subTest(bad=repr(bad)):
                self.assertEqual(brain_port._writer_of(SimpleNamespace(writer=bad)), ())
        self.assertEqual((brain_port._writer_of(Broken()), brain_port._writer_of(lambda *_a: None)), ((), ()))


class WarmTest(Base):
    """E1RUNTIME1: warm off is today's argv, byte for byte; warm on resumes BrainPort's id."""

    def made(self, config=None, **over):
        patcher = mock.patch.object(br.uuid, "uuid4", return_value=CallId())
        patcher.start()
        self.addCleanup(patcher.stop)
        runner, argv_for, _env = br.adapter(config or self.config(), str(self.home), **over)
        return runner, argv_for

    def argv(self, session_id=None, **over):
        return self.made(**over)[1](session_id, None)

    def warm_port(self, **over):
        patcher = mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        return br.build_port(self.config(), str(self.home), **over)

    def started(self):
        """E1WIRE2RLFIX: the --session-id value of each CLI call so far, None for a call without one."""
        return [argv[argv.index("--session-id") + 1] if "--session-id" in argv else None for argv, _kw in self.calls]

    def resumed(self):
        """The --resume value of each CLI call so far, None for a call without one."""
        return [argv[argv.index("--resume") + 1] if "--resume" in argv else None for argv, _kw in self.calls]

    def usage(self):
        path = self.home / "talk" / "state" / "brain_usage.jsonl"
        return [json.loads(line)["warm"] for line in path.read_text(encoding="utf-8").splitlines()]

    def not_warm(self):
        def boom():
            raise RuntimeError("boom")
        return [None, lambda: False, lambda: None, lambda: 1, lambda: "on", lambda: [True], boom, True, "on"]

    def test_an_answer_of_the_warm_session_carries_its_model(self):
        """TGMODELLINE2: the first and the resumed turn of the one warm session, each with its own run's word."""
        port = self.warm_port(warm=lambda: True)
        got = []
        for model in ("claude-opus-5-6", "claude-sonnet-5-6"):
            self.outcome = (0, b"\n".join((init_line(model), said_line(model), result_line())))
            got.append(port.ask(PACKET).writer)
        self.assertEqual([x is None for x in self.resumed()], [True, False])  # the second one is the same session
        self.assertEqual(got, [("claude-opus-5-6", "high"), ("claude-sonnet-5-6", "high")])

    def test_neg_warm_off_argv_is_unchanged(self):
        default = br.adapter  # the call as every caller makes it today: no warm
        with mock.patch.object(br.uuid, "uuid4", return_value=SimpleNamespace(hex="0123456789abcdef0123456789abcdef")):
            today = default(self.config(), str(self.home))[1](None, None)
        self.assertIn("--no-session-persistence", today)
        self.assertNotIn("--resume", today)

        def check(warm):
            for held in (None, "sess-1", "bad id"):
                self.assertEqual(self.argv(held, warm=warm), today)
        each(self, self.not_warm(), check)

    def test_neg_warm_off_never_resumes(self):
        def check(warm):
            self.calls.clear()
            runner, argv_for = self.made(warm=warm)
            with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
                done = runner(argv_for("sess-1", None), PACKET.encode("utf-8"), 5)
            self.assertIsNone(done[2])  # no id for BrainPort to keep
            self.assertIs(argv_for.resumes, False)
            self.assertEqual(self.resumed(), [None])
            self.assertIn("--no-session-persistence", self.calls[0][0])
        each(self, self.not_warm(), check)

    def test_neg_warm_off_keeps_nothing_even_with_a_resumable_config(self):
        argv = self.argv("sess-1", config=self.config(resumable=True))
        self.assertIn("--no-session-persistence", argv)
        self.assertNotIn("--resume", argv)

    def test_neg_bad_session_id_starts_no_process(self):
        runner, argv_for = self.made(warm=lambda: True)

        def check(bad):
            argv_for("sess-1", None)  # a good argv first: nothing of it may be left for the runner
            with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
                with self.assertRaisesRegex(ValueError, "session_id_invalid"):
                    argv_for(bad, None)
                self.assertIs(argv_for.resumes, False)
                with self.assertRaises(RuntimeError):
                    runner(("x",), PACKET.encode("utf-8"), 5)
            self.assertEqual(self.calls, [])
        each(self, ["", " ", "-x", "--resume", "a b", "a\n", "x" * 65, "ş", 5, True, b"sess-1", ["sess-1"]], check)

    def test_neg_resumed_turn_keeps_tool_and_deny_args(self):
        today = list(self.argv())
        self.assertIn("--allowedTools", today)
        warm = list(self.argv("sess-1", warm=lambda: True))
        at = warm.index("--resume")
        del warm[at:at + 2]
        today.remove("--no-session-persistence")
        self.assertEqual(warm, today)  # tools, permission mode, deny settings, tool server: the same, in order
        fresh = list(self.argv(warm=lambda: True))
        at = fresh.index("--session-id")
        self.assertEqual(fresh[at:at + 2], ["--session-id", OWN])
        del fresh[at:at + 2]
        self.assertEqual(fresh, today)  # E1WIRE2RLFIX: a new warm session differs by its own id alone

    def test_neg_warm_is_read_once_per_argv(self):
        warm = mock.Mock(side_effect=[True, False])
        self.assertIn("--resume", self.argv("sess-1", warm=warm))
        self.assertEqual(warm.call_count, 1)

    def test_the_record_lies_in_the_folder_of_the_brains_own_cwd(self):
        """E1WIRE2RL F8: the one file of this session, below the CLI's own folder of the env a run gets."""
        config = self.config()
        cwd = bs.build(config).cwd
        folder = "".join(c if c.isascii() and c.isalnum() else "-" for c in str(cwd))
        for name, value, base in (("USERPROFILE", self.tmp / "u", self.tmp / "u" / ".claude"),
                                  ("CLAUDE_CONFIG_DIR", self.tmp / "c", self.tmp / "c")):
            with self.subTest(name), mock.patch.object(bs, "build", side_effect=lambda _config, n=name, v=value:
                                                       SimpleNamespace(env={n: str(v)}, cwd=cwd)):
                self.assertEqual(br.record_path(config, "s-1"), base / "projects" / folder / "s-1.jsonl")

    def test_neg_no_known_place_gives_no_record_path(self):
        def place(session_id="s-1", env=None, cwd="C:\\t"):
            command = SimpleNamespace(env={"USERPROFILE": str(self.tmp)} if env is None else env, cwd=cwd)
            with mock.patch.object(bs, "build", return_value=command):
                return br.record_path(self.config(), session_id)
        self.assertIsNotNone(place())
        for bad in ("", " ", "-x", "..", "../a", "a/b", "a\\b", "a.b", "a:b", "*", "a\n", "ş", "x" * 65, 5, True, None,
                    b"s-1", ["s-1"]):
            with self.subTest(bad=bad):
                self.assertIsNone(place(bad))
        for env in ({}, {"CLAUDE_CONFIG_DIR": "relative"}, {"USERPROFILE": "relative"}):
            with self.subTest(env=env):
                self.assertIsNone(place(env=env))
        self.assertIsNotNone(place(cwd="C" * 200))
        self.assertIsNone(place(cwd="C" * 201))
        with mock.patch.object(bs, "build", return_value=SimpleNamespace(
                code="refused", env={"USERPROFILE": str(self.tmp)}, cwd="C:\\t")):
            self.assertIsNone(br.record_path(self.config(), "s-1"))

    def test_neg_only_other_ids_the_cli_named_itself_are_told(self):
        """E1WIRE2RLFIX: the held id was owed before the start; the output can only add ids, each as ended."""
        def told(held, raw, limit=10_000):
            ids = []
            alone = br._tell_ids(lambda one, ended: ids.append((one, ended)), held, raw, limit)
            self.assertIs(alone, not ids)
            return [one for one, ended in ids if ended is True]

        def event(kind, session_id):
            return json.dumps({"type": kind, "session_id": session_id}).encode("utf-8") + b"\n"
        both = event("system", "s-1") + event("result", "s-2")
        self.assertEqual(told("s-0", both), ["s-1", "s-2"])
        self.assertEqual(told("s-1", both + both), ["s-2"])
        self.assertEqual(told("s-1", event("system", "s-1") + event("result", "s-1")), [])
        self.assertEqual(told(None, both, len(event("system", "s-1"))), ["s-1"])  # nothing past the cap is read
        self.assertEqual(told(None, event("assistant", "s-3") + event("user", "s-4") + b'["system"]\n5\n'), [])
        for bad in (b"\xff\n", b"{\n", b"[" * 5000 + b"\n", b'{"type":"system","type":"system","session_id":"s-9"}\n'):
            self.assertEqual(told(None, bad + both), ["s-1", "s-2"])
        for bad in ("", "../a", "a\n", "x" * 65, 5, None, ["s-1"], {"a": 1}):
            with self.subTest(bad=bad):
                self.assertEqual(told("s-0", event("result", bad)), [])
        ids = []

        def boom(one, ended):
            ids.append(one)
            raise RuntimeError("boom")
        self.assertIs(br._tell_ids(boom, None, both, 10_000), False)
        self.assertEqual(ids, ["s-1", "s-2"])  # one that fails holds back neither the next id nor the answer
        self.assertIs(br._tell_ids(None, "s-0", both, 10_000), False)  # nobody listens

    def listened(self, answer=True, **over):
        """E1WIRE2RLFIX: (told, runner, argv_for); told lists (id, ended, CLI calls so far) of every wrote call."""
        told = []

        def wrote(one, ended):
            told.append((one, ended, len(self.calls)))
            if isinstance(answer, BaseException):
                raise answer
            return True if ended else answer
        runner, argv_for = self.made(warm=lambda: True, wrote=wrote, **over)
        return told, runner, argv_for

    def test_neg_each_end_of_a_warm_run_tells_its_id_and_a_cold_one_none(self):
        """E1WIRE2RL F8 / E1WIRE2RLFIX F1: the id is owed before the CLI starts and told again when it ended,
        whatever the end was; a cold run tells nothing."""
        cases = (("answer", (0, result_line())), ("exit 1", (1, result_line())), ("no answer", (0, b"{}\n")),
                 ("killed", RuntimeError("gone")))
        for name, outcome in cases:
            for held in (None, "s-held"):
                with self.subTest(name, held=held):
                    self.calls.clear()
                    self.outcome = outcome
                    told, runner, argv_for = self.listened()
                    argv = argv_for(held, None)
                    one = held or OWN
                    self.assertEqual(told, [(one, False, 0)])  # on the list before any process exists
                    with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
                        try:
                            runner(argv, PACKET.encode("utf-8"), 5)
                        except RuntimeError:
                            pass
                    self.assertEqual(told[-1], (one, True, 1))
                    self.assertEqual([x[:2] for x in told], [(one, False), (one, True)])
            with self.subTest(name, warm=False):
                ids, self.outcome = [], outcome
                runner, argv_for = self.made(warm=lambda: False, wrote=lambda *a: ids.append(a))
                with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
                    try:
                        runner(argv_for("s-held", None), PACKET.encode("utf-8"), 5)
                    except RuntimeError:
                        pass
                self.assertEqual(ids, [])

    def test_neg_an_id_that_is_not_on_disk_starts_no_warm_session(self):
        """E1WIRE2RLFIX F1: only an exact True of the store lets a session be kept; else the turn runs cold."""
        today = list(self.argv())
        for answer in (False, None, 1, "yes", RuntimeError("disk")):
            for held in (None, "s-held"):
                with self.subTest(answer=answer, held=held):
                    self.calls.clear()
                    self.outcome = (0, result_line())
                    told, runner, argv_for = self.listened(answer)
                    argv = argv_for(held, None)
                    self.assertEqual(list(argv), today)  # no --session-id, no --resume, nothing kept by the CLI
                    self.assertIs(argv_for.resumes, False)
                    with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
                        done = runner(argv, PACKET.encode("utf-8"), 5)
                    self.assertIsNone(done[2])
                    self.assertEqual([x[:2] for x in told], [(held or OWN, False)])  # the turn is still answered

    def test_neg_another_id_in_the_output_is_owed_too_and_ends_warm(self):
        """E1WIRE2RLFIX F1: the output only confirms the id; a second one is told as ended and nothing is kept."""
        for kind, extra in (("same", b""), ("other", json.dumps({"type": "system", "session_id": "s-other"}).encode()
                                             + b"\n")):
            with self.subTest(kind):
                self.calls.clear()
                self.outcome = (0, extra + result_line())
                told, runner, argv_for = self.listened()
                with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
                    done = runner(argv_for(None, None), PACKET.encode("utf-8"), 5)
                self.assertEqual(done[2], OWN if kind == "same" else None)
                self.assertEqual(("s-other", True, 1) in told, kind == "other")
                self.assertEqual(told[-1][:2], (OWN, True))

    def test_neg_a_command_that_never_ran_is_told_as_ended(self):
        """E1WIRE2RLFIX F1: an argv built but never handed to the runner holds no running session."""
        told, _runner, argv_for = self.listened()
        argv_for("s-one", None)
        argv_for("s-two", None)
        self.assertEqual([x[:2] for x in told], [("s-one", False), ("s-one", True), ("s-two", False)])

    def test_neg_an_odd_id_from_the_cli_is_not_resumed(self):
        def check(odd):
            self.calls.clear()
            self.outcome = (0, result_line(session_id=odd))
            port = self.warm_port(warm=lambda: True)
            for _ in range(2):
                self.assertIs(type(port.ask(PACKET)), brain_port.Reply)
            self.assertEqual(self.resumed(), [None, None])
        each(self, [None, 5, True, "", "--resume", "a b", ["sess-1"]], check)

    def test_warm_on_resumes_given_id(self):
        runner, argv_for = self.made(warm=lambda: True)
        first = argv_for(None, None)
        self.assertNotIn("--resume", first)
        self.assertEqual(first[first.index("--session-id") + 1], OWN)  # E1WIRE2RLFIX: JARVIS names the session
        self.assertNotIn("--no-session-persistence", first)  # kept, so that the next turn can resume it
        self.assertIs(argv_for.resumes, False)
        argv = argv_for("sess-1", None)
        self.assertEqual(argv[argv.index("--resume") + 1], "sess-1")
        self.assertNotIn("--no-session-persistence", argv)
        self.assertNotIn("--session-id", argv)  # a resumed session keeps the id it has
        self.assertIs(argv_for.resumes, True)

    def test_warm_session_through_the_port(self):
        state = {"warm": True}
        port = self.warm_port(warm=lambda: state["warm"])

        def ask():
            self.assertIs(type(port.ask(PACKET)), brain_port.Reply)
        ask()
        ask()
        state["warm"] = False
        ask()
        state["warm"] = True
        ask()  # warm off dropped the id: a new session starts
        first, _second, cold, again = self.started()
        self.assertEqual(self.resumed(), [None, first, None, None])
        self.assertEqual((_second, cold), (None, None))
        self.assertNotIn(again, (None, first))  # a new id of its own, never the closed one

    def test_a_failed_resume_runs_fresh_once(self):
        port = self.warm_port(warm=lambda: True)
        port.ask(PACKET)
        self.outcome = (1, b"")
        self.assertEqual(port.ask(PACKET).code, "exit")
        self.assertEqual(self.resumed(), [None, self.started()[0], None])
        self.assertEqual(self.usage(), [False, True, False])

    def test_warm_turn_is_recorded_warm(self):
        state = {"warm": True}
        port = self.warm_port(warm=lambda: state["warm"])
        port.ask(PACKET)  # opens the session: nothing was resumed, so it is a cold turn
        port.ask(PACKET)
        state["warm"] = False
        port.ask(PACKET)
        self.assertEqual(self.usage(), [False, True, False])

    def picking_port(self, **over):
        """(port, now, reads): a warm port whose pick is now[0]; reads holds the pick of every read of it."""
        now, reads = [("opus", "high")], []

        def choice():
            reads.append(now[0])
            return now[0]
        return self.warm_port(warm=lambda: True, choice=choice, **over), now, reads

    def models(self):
        """(--model, --effort or None) of each CLI call so far."""
        return [(argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1] if "--effort" in argv else None)
                for argv, _kw in self.calls]

    def test_neg_a_choice_during_an_ask_waits_for_the_next_turn(self):
        """BRAINPICK4: the resume fails while another pick is saved; the second run keeps the pick of its ask."""
        port, now, reads = self.picking_port()
        self.assertIsNotNone(port.ask(PACKET))

        def during():  # a run's own answer comes after this hook
            if len(self.calls) == 1:
                now[0], self.outcome = ("haiku", None), (1, b"")
            else:
                self.outcome = (0, result_line())
        self.during = during
        self.assertIsNotNone(port.ask(PACKET))
        self.assertEqual(self.resumed(), [None, self.started()[0], None])  # the second ask ran twice
        self.assertEqual(self.models(), [("opus", "high")] * 3)
        self.assertEqual(reads, [("opus", "high")] * 2)  # one read per ask
        self.during = None
        self.assertIsNotNone(port.ask(PACKET))
        self.assertEqual(self.models()[3:], [("haiku", None)])
        self.assertEqual(len(reads), 3)

    def test_neg_a_second_run_that_cannot_start_holds_no_pick(self):
        """BRAINPICK4: argv_for raises on the second run (its mark is taken first); the next ask reads the new pick."""
        now = [("opus", "high")]
        _runner, argv_for = self.made(choice=lambda: now[0])

        def model(*args):
            argv = argv_for(*args)
            return argv[argv.index("--model") + 1]
        self.assertEqual(model(None, None), "opus")
        now[0] = ("haiku", None)
        argv_for.again = True
        with mock.patch.object(br.uuid, "uuid4", side_effect=OSError("no id")):
            with self.assertRaises(OSError):
                argv_for(None, None)
        self.assertEqual(model(None, None), "haiku")

    def test_neg_a_builder_that_takes_no_mark_still_gets_its_retry(self):
        class Builder:
            __slots__ = ()
            resumes = True

            def __call__(self, session, tools):
                return ("brain", session or "new", tools)
        now, calls = [100.0], []
        steps = [(0, b"hello", "s-1", False), (1, b"", None, False), (0, b"next", "s-2", False)]

        def runner(argv, **_kw):
            calls.append(argv[1])
            now[0] += 1.0
            return steps.pop(0)
        port = brain_port.BrainPort(runner, Builder(), "tools", {}, lambda: now[0], 30.0, 1000)
        self.assertEqual("hello", port.ask("bir").text)
        self.assertEqual("next", port.ask("iki").text)
        self.assertEqual(["new", "s-1", "new"], calls)

    def test_neg_only_true_holds_the_pick(self):
        now = [("opus", "high")]
        _runner, argv_for = self.made(choice=lambda: now[0])

        def check(mark):
            now[0] = ("opus", "high")
            argv_for(None, None)  # each mark starts from a held pick that is not the new one
            now[0] = ("haiku", None)
            argv_for.again = mark
            argv = argv_for(None, None)
            self.assertEqual(argv[argv.index("--model") + 1], "haiku")
        each(self, [False, None, 1, "yes", [True]], check)

    def test_build_port_forwards_warm(self):
        warm = lambda: True  # noqa: E731
        with mock.patch.object(br, "adapter", wraps=br.adapter) as spy:
            br.build_port(self.config(), str(self.home), warm=warm)
        self.assertIs(spy.call_args.args[5], warm)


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

    def test_security_stop_survives_a_failed_or_timed_out_cli(self):
        # HONEYTOK1RFIX F2: a bait hit, then a non-zero exit or a timeout, is still the counted stop
        def write(path):
            w = brain_record.Writer(str(path), clock=lambda: 1.5)
            w.start()
            w("read_file", "refused", "security_stop", "")
            w.close()
        for outcome in ((1, result_line()), (2, b""), subprocess.TimeoutExpired(["claude"], 5)):
            with self.subTest(outcome=repr(outcome)[:40]):
                self.write, self.outcome = write, outcome
                port = self.port()
                got = port.ask(PACKET)
                self.assertIs(type(got), brain_port.Failure, got)
                self.assertEqual(got.code, "security_stop")
                self.assertEqual(port._stop.__self__.stops, 1)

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
                 self.raw(ok)]  # never sealed
        for n, write in enumerate(cases, 1):
            with self.subTest(case=n):
                reply, unread = self.ask(write)
                self.assertIs(reply.needs_you, False)
                self.assertEqual(unread, 1)

    def test_a_record_that_may_have_lost_the_stop_row_is_a_stop_and_counted(self):
        ok = brain_record.encode(1, 1.5, "propose", "ok", "", "")
        cases = [self.raw(ok, b"garbage", brain_record.end_line(2, 0)),  # a lost line
                 self.raw(ok, brain_record.end_line(1, 1)),  # a write failure
                 lambda path: path.write_bytes(ok),  # no start line
                 lambda path: path.mkdir()]  # not a file
        for n, write in enumerate(cases, 1):
            with self.subTest(case=n):
                self.write, port = write, self.port()
                got = port.ask(PACKET)
                self.assertEqual((type(got), getattr(got, "code", got)), (brain_port.Failure, "security_stop"))
                self.assertEqual((port._runner.counts["record_unread"], port._stop.__self__.stops), (1, 1))

    def test_failed_call_reads_no_record(self):
        self.outcome = (2, result_line())
        self.write = self.writer([("propose", "ok")])
        port = self.port()
        with mock.patch.object(br.brain_record, "read") as read:
            reply = port.ask(PACKET)
        self.assertIs(type(reply), brain_port.Failure)
        self.assertEqual(reply.code, "exit")
        read.assert_called_once()  # HONEYTOK1RFIX F2: only the stop check reads it; needs_you never does
        self.assertEqual(port._runner.counts["record_unread"], 0)

    def test_counter_is_per_adapter(self):
        first, _, _ = br.adapter(self.config(), str(self.home))
        second, _, _ = br.adapter(self.config(), str(self.home))
        first.counts["record_unread"] += 1
        self.assertEqual(second.counts, {"record_unread": 0})


class OutputStateTest(Base):
    """XLSXSTATE1: the reason of an "ok" write_output line reaches the reply as that file's state."""

    def setUp(self):
        super().setUp()
        self.write = None

    def fake_run(self, argv, **kwargs):
        if self.write is not None:
            self.write(Path(self.server_args(argv)[8]))
        return super().fake_run(argv, **kwargs)

    def ask(self, write):
        self.write = write
        reply = self.port().ask(PACKET)
        self.assertIs(type(reply), brain_port.Reply, reply)
        self.assertEqual(reply.text, "cevap")
        return reply.outputs, reply.output_states

    @staticmethod
    def wrote(*calls):
        def write(path):
            w = brain_record.Writer(str(path), clock=lambda: 1.5)
            w.start()
            for tool, outcome, reason, target in calls:
                w(tool, outcome, reason, target)
            w.close()
        return write

    def test_refused_write_has_no_state(self):
        self.assertEqual(self.ask(self.wrote(("write_output", "refused", "verified", "a.xlsx"),
                                             ("write_output", "error", "unverified", "b.xlsx"))), ((), ()))
        self.assertEqual(self.ask(self.wrote(("write_output", "refused", "verified", "a.xlsx"),
                                             ("read_file", "ok", "verified", "c.xlsx"),
                                             ("write_output", "ok", "unverified", "b.xlsx"))),
                         (("b.xlsx",), ("unverified",)))

    def test_old_record_state_is_unknown(self):
        self.assertEqual(self.ask(self.wrote(("write_output", "ok", "", "a.xlsx"))), (("a.xlsx",), ("unknown",)))
        old = {"v": 1, "seq": 1, "t": 1.5, "tool": "write_output", "outcome": "ok", "reason": "", "target": "a.xlsx"}
        lines = (brain_record.START_V1, json.dumps(old, separators=(",", ":")).encode("ascii"),
                 brain_record.end_line(1, 0, version=1))
        got = self.ask(lambda path: path.write_bytes(b"".join(line.rstrip(b"\n") + b"\n" for line in lines)))
        self.assertEqual(got, (("a.xlsx",), ("unknown",)))

    def test_unrecognised_reason_is_unknown(self):
        def check(reason):
            self.assertEqual(self.ask(self.wrote(("write_output", "ok", reason, "a.xlsx"))), (("a.xlsx",), ("unknown",)))

        each(self, (*HOSTILE_TEXT, "Verified", "VERIFIED", "verified.", "not_verified", "unknown", "ok", None, 1), check)

    def test_verified_and_unverified_reach_the_reply(self):
        got = self.ask(self.wrote(("write_output", "ok", "verified", "a.xlsx"), ("propose", "ok", "verified", "p"),
                                  ("write_output", "ok", "verified", "../x.md"),
                                  ("write_output", "ok", "unverified", "b.xlsx"), ("write_output", "ok", "", "c.md")))
        self.assertEqual(got, (("a.xlsx", "b.xlsx", "c.md"), ("verified", "unverified", "unknown")))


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
        self.assertEqual(failure.code, "cancelled")  # TURNCANCEL2: not "runner_failed", "timeout" or "exit"
        self.assertNotIn("cevap", repr(failure))

    def test_turncancel2_t1_cancel_mid_run_is_cancelled_and_not_counted(self):
        port = self.port()
        self.during = lambda: port._runner.cancel()
        failure = port.ask(PACKET)
        self.assertEqual((failure.code, failure.text), ("cancelled", "Bu tur iptal edildi."))
        self.assertEqual((failure.counters.turns, failure.counters.failures), (1, 0))
        self.assertEqual(len(self.procs), 1)  # no fresh retry after a cancel

    def test_turncancel2_t2_own_failure_without_cancel_is_unchanged(self):
        port = self.port()
        self.outcome = OSError("pipe broke")  # the runner itself fails
        self.assertEqual(port.ask(PACKET).code, "runner_failed")
        self.outcome = (2, result_line())  # nonzero exit, no cancel
        failure = port.ask(PACKET)
        self.assertEqual(failure.code, "exit")
        self.assertEqual(failure.counters.failures, 2)

    def test_turncancel2_t3_cancel_after_finish_keeps_the_reply(self):
        port = self.port()
        seen = []
        self.after = lambda: seen.append(port._runner.cancel())
        reply = port.ask(PACKET)
        self.assertIs(type(reply), brain_port.Reply, reply)
        self.assertEqual(reply.text, "cevap")
        self.assertEqual(seen, [False])
        self.assertFalse(port._runner.cancel())  # nothing running any more

    def test_turncancel2_t4_cancel_never_leaks_to_the_next_turn(self):
        port = self.port()
        self.during = lambda: port._runner.cancel()
        self.assertEqual(port.ask(PACKET).code, "cancelled")
        self.during = None
        reply = port.ask(PACKET)
        self.assertIs(type(reply), brain_port.Reply, reply)
        self.assertEqual((reply.text, reply.counters.turns, reply.counters.failures), ("cevap", 2, 0))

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
                        stdin=kwargs["stdin"], stdout=kwargs["stdout"], stderr=kwargs["stderr"],
                        creationflags=kwargs.get("creationflags", 0))  # POLISHC5: started suspended as live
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


# BRAINJOB1: a fake CLI that starts a detached grandchild (no pipes held), writes "cli grandchild" pids, then
# answers and exits; once the CLI is gone, taskkill /T can no longer reach that grandchild, only the job can.
DETACHING_CLI = """import os, subprocess, sys
g = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=0x00000008 | 0x00000200)
with open(sys.argv[1] + '.part', 'w') as f:
    f.write('%d %d' % (os.getpid(), g.pid))
os.replace(sys.argv[1] + '.part', sys.argv[1])
sys.stdin.read()
sys.stdout.write(sys.argv[2] + '\\n')
"""


def alive(pid):
    """Windows: True while pid is still running (no wait)."""
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 0x102  # WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


class _FakeBasic(ctypes.Structure):
    _fields_ = [("LimitFlags", ctypes.c_uint32)]


class _FakeLimits(ctypes.Structure):  # stands in where owned_process has no limit structure (not Windows)
    _fields_ = [("BasicLimitInformation", _FakeBasic)]


class FakeKernel:
    """kernel32 stand-in: records create / set (with the limit flags) / close; assign is recorded by assign()."""

    def __init__(self, job=77, set_ok=True, assign_ok=True, boom=None):
        self.job, self.set_ok, self.assign_ok, self.boom, self.log = job, set_ok, assign_ok, boom, []

    def CreateJobObjectW(self, attributes, name):
        self.log.append(("create", attributes, name))
        if self.boom is not None:
            raise self.boom
        return self.job

    def SetInformationJobObject(self, job, kind, limits, size):
        self.log.append(("set", job.value, kind, limits._obj.BasicLimitInformation.LimitFlags))
        return self.set_ok

    def CloseHandle(self, job):
        self.log.append(("close", job.value))
        return True

    def assign(self, job, process):
        self.log.append(("assign", job, process))
        return self.assign_ok


class JobTest(Base):
    """BRAINJOB1: each call's CLI runs inside a kill-on-close job, closed once when the call ends; no job, no change."""

    PROCESS = 555

    def adapter(self):
        runner, argv_for, _env = br.adapter(self.config(), str(self.home))
        return runner, argv_for

    def run_once(self, runner, argv_for, kernel, available=True):
        def popen(argv, **kwargs):
            proc = self.fake_popen(argv, **kwargs)
            if proc.args is not None:
                proc._handle = self.PROCESS
            return proc
        limits = getattr(br.owned_process, "_JOBOBJECT_EXTENDED_LIMIT_INFORMATION", _FakeLimits)
        with mock.patch.object(br.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(br.owned_process, "_kernel32", kernel, create=True), \
                mock.patch.object(br.owned_process, "_JOBOBJECT_EXTENDED_LIMIT_INFORMATION", limits, create=True), \
                mock.patch.object(br.owned_process, "_assign_to_job", kernel.assign), \
                mock.patch.object(br.owned_process, "ownership_is_available", return_value=available), \
                mock.patch.object(self, "kernel", kernel):
            self.argv = argv_for(None, None)
            return runner(self.argv, stdin=b"soru", timeout=5)

    def joined(self):  # the job steps, then the one resume: assign always precedes resume
        return [("create", None, None), ("set", 77, 9, 0x2000), ("assign", 77, self.PROCESS), self.RESUMED]

    RESUMED = ("resume", PROCESS)

    def test_call_runs_inside_a_kill_on_close_job_closed_once(self):  # acceptance 1, 2
        runner, argv_for = self.adapter()
        kernel = FakeKernel()
        self.assertEqual(self.run_once(runner, argv_for, kernel), (0, b"cevap", None, False, result_line()))
        self.assertEqual(kernel.log, self.joined() + [("close", 77)])
        self.assertEqual((br.owned_process._JOB_KILL_ON_CLOSE, br.owned_process._JOB_EXTENDED_LIMIT), (0x2000, 9))

    def test_job_is_closed_once_on_every_ending(self):  # acceptance 2: timeout, cancel, exception, failed exit
        endings = {
            "timeout": (subprocess.TimeoutExpired(["claude"], 5), TimeoutError, None),
            "exception": (OSError("pipe"), OSError, None),
            "exit 1": ((1, result_line()), None, br._FAILED),
            "cancel": ((0, result_line()), None, br.CANCELLED),
        }
        for name, (outcome, raises, result) in endings.items():
            with self.subTest(ending=name):
                runner, argv_for = self.adapter()
                kernel, self.outcome = FakeKernel(), outcome
                self.during = runner.cancel if name == "cancel" else None
                if raises is not None:
                    with self.assertRaises(raises):
                        self.run_once(runner, argv_for, kernel)
                else:
                    self.assertEqual(self.run_once(runner, argv_for, kernel), result)
                self.assertEqual(kernel.log, self.joined() + [("close", 77)])

    def test_no_process_means_no_job(self):
        runner, argv_for = self.adapter()
        kernel, self.launch_error = FakeKernel(), OSError("no such CLI")
        with self.assertRaises(OSError):
            self.run_once(runner, argv_for, kernel)
        self.assertEqual(kernel.log, [])

    def test_job_failure_still_runs_the_call(self):  # acceptance 3
        cases = {
            **{f"create returns {bad!r}": (FakeKernel(job=bad), [("create", None, None), self.RESUMED])
               for bad in (0, None, False)},
            "create raises": (FakeKernel(boom=OSError("denied")), [("create", None, None), self.RESUMED]),
            "limit fails": (FakeKernel(set_ok=False),
                            [("create", None, None), ("set", 77, 9, 0x2000), ("close", 77), self.RESUMED]),
            "assign fails": (FakeKernel(assign_ok=False), self.joined()[:-1] + [("close", 77), self.RESUMED]),
            "not Windows": (FakeKernel(), []),
        }
        for name, (kernel, log) in cases.items():
            with self.subTest(case=name):
                self.kills, self.procs, self.calls = [], [], []
                runner, argv_for = self.adapter()
                got = self.run_once(runner, argv_for, kernel, available=name != "not Windows")
                self.assertEqual(got, (0, b"cevap", None, False, result_line()))
                self.assertEqual(kernel.log, log)
                self.assertEqual(self.kills, [])

    def test_job_failure_keeps_the_taskkill_tree_end(self):  # acceptance 3: _end_tree unchanged
        for kernel in (FakeKernel(job=0), FakeKernel(assign_ok=False), FakeKernel()):
            with self.subTest(log=kernel.log):
                self.kills, self.procs = [], []
                runner, argv_for = self.adapter()
                self.outcome = subprocess.TimeoutExpired(["claude"], 5)
                with self.assertRaises(TimeoutError):
                    self.run_once(runner, argv_for, kernel)
                self.assertEqual(self.procs[0].killed, 1)
                self.assertEqual(self.procs[0].reaps, [br.KILL_SECONDS])
                self.assertEqual(len(self.kills), int(sys.platform == "win32"))
                if self.kills:
                    self.assertEqual(self.kills[0][1:], ["/F", "/T", "/PID", str(FakeProc.pid)])

    def test_cli_argv_and_env_are_as_before(self):  # GİRDİ SÖZLEŞMESİ: no new arg; POLISHC5 adds creationflags only
        seen = []
        for available in (False, True):  # no job, then a job: the CLI launch is the same
            runner, argv_for = self.adapter()
            kernel = FakeKernel()
            self.run_once(runner, argv_for, kernel, available=available)
            self.assertEqual(self.procs[-1].args, list(self.argv))
            seen.append((self.procs[-1].args, self.procs[-1].kwargs, bool(kernel.log)))
        (argv0, kwargs0, job0), (argv1, kwargs1, job1) = seen
        self.assertEqual((len(argv0), kwargs0, job0, job1),
                         (len(argv1), {**kwargs1, "creationflags": NO_CONSOLE_WINDOW}, False, True))
        changed = [(a, b) for a, b in zip(argv0, argv1) if a != b]  # only the per-call record file name differs
        self.assertEqual(len(changed), 1)
        self.assertTrue(all(".jsonl" in a and ".jsonl" in b for a, b in changed), changed)
        self.assertEqual(set(kwargs1), {"cwd", "env", "stdin", "stdout", "stderr", "shell", "creationflags"})
        self.assertEqual(kwargs1["creationflags"], br.owned_process._CREATE_SUSPENDED | NO_CONSOLE_WINDOW)  # NOWINDOW1

    def test_brain_launch_passes_no_console_window_with_and_without_job(self):  # NOWINDOW1 W1
        self.assertEqual(br.NO_CONSOLE_WINDOW, NO_CONSOLE_WINDOW)
        for available, expected in ((False, NO_CONSOLE_WINDOW),
                                    (True, br.owned_process._CREATE_SUSPENDED | NO_CONSOLE_WINDOW)):
            with self.subTest(available=available):
                runner, argv_for = self.adapter()
                self.run_once(runner, argv_for, FakeKernel(), available=available)
                flags = self.procs[-1].kwargs["creationflags"]
                self.assertEqual(flags, expected)
                self.assertEqual(flags & NO_CONSOLE_WINDOW, NO_CONSOLE_WINDOW)
                for forbidden in (0x00000010, 0x00000008, 0x00000200):  # new console, detached, new group
                    self.assertEqual(flags & forbidden, 0)

    def test_hostile_kernel_answers_never_break_the_call(self):  # outer boundary: whatever kernel32 hands back
        def check(value):
            self.kills, self.procs = [], []
            runner, argv_for = self.adapter()
            kernel = FakeKernel(job=value)
            self.assertEqual(self.run_once(runner, argv_for, kernel), (0, b"cevap", None, False, result_line()))
            self.assertLessEqual(sum(entry[0] == "close" for entry in kernel.log), 1)
        each(self, (*HOSTILE_TEXT, b"\x00", -1, 2 ** 70, 1.5, object(), [77]), check)

    def test_helpers_never_raise(self):
        broken = SimpleNamespace(_handle=self.PROCESS)
        kernel = FakeKernel(boom=RuntimeError("x"))
        with mock.patch.object(br.owned_process, "_kernel32", kernel, create=True), \
                mock.patch.object(br.owned_process, "ownership_is_available", return_value=True):
            self.assertIsNone(br._job_for(broken))
            self.assertIsNone(br._job_for(SimpleNamespace()))  # no process handle: no job
            kernel.CloseHandle = mock.Mock(side_effect=OSError("closed"))
            self.assertIsNone(br._close_job(77))
            self.assertIsNone(br._close_job(None))
        kernel.CloseHandle.assert_called_once()

    def test_detached_grandchild_dies_when_the_job_closes(self):  # acceptance 4 (Windows); elsewhere: no job
        if sys.platform != "win32":  # no skip: off Windows there is no job and nothing is created
            self.assertIsNone(br._job_for(SimpleNamespace(_handle=1)))
            return
        real, real_close, seen = subprocess.Popen, br._close_job, []

        def popen(argv, **kwargs):
            if str(argv[0]).lower().endswith("taskkill.exe"):
                self.kills.append(argv)
                return real(argv, **kwargs)
            return real([sys.executable, "-I", "-c", DETACHING_CLI, str(pids), result_line().decode()],
                        cwd=kwargs["cwd"], env=kwargs["env"], stdin=kwargs["stdin"], stdout=kwargs["stdout"],
                        stderr=kwargs["stderr"], creationflags=kwargs.get("creationflags", 0))

        def close(job):
            seen.append((job is not None, alive(grandchild())))  # the CLI is done; the grandchild still runs
            real_close(job)
        runner, argv_for = self.adapter()
        with tempfile.TemporaryDirectory() as scratch, mock.patch.object(br.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(br, "_close_job", side_effect=close):
            pids = Path(scratch, "pids")
            grandchild = lambda: int(pids.read_text(encoding="ascii").split()[1])  # noqa: E731
            try:
                self.assertEqual(runner(argv_for(None, None), stdin=b"soru", timeout=60)[:2], (0, b"cevap"))
                self.assertEqual(seen, [(True, True)])
                self.assertTrue(gone(grandchild()))
            finally:  # POLISHC5 F2: the cleanup runs after the test, once Popen is no longer patched
                if pids.is_file() and alive(grandchild()):
                    self.addCleanup(end_pid, grandchild())
        self.assertEqual(self.kills, [])  # the job ended it, not the taskkill tree end

    def test_grandchild_started_at_once_dies_on_a_hard_kill(self):  # POLISHC5 acceptance 1 (Windows)
        if sys.platform != "win32":  # no skip: off Windows there is no job and nothing is created
            self.assertIsNone(br._job_for(SimpleNamespace(_handle=1)))
            return
        real, real_job_for, jobs, closes, out = subprocess.Popen, br._job_for, [], [], []

        def popen(argv, **kwargs):  # CHILD starts its grandchild as its first statement, then sleeps
            return real([sys.executable, "-I", "-c", CHILD, str(pids)], cwd=kwargs["cwd"], env=kwargs["env"],
                        stdin=kwargs["stdin"], stdout=kwargs["stdout"], stderr=kwargs["stderr"],
                        creationflags=kwargs.get("creationflags", 0))

        def job_for(proc):
            jobs.append(real_job_for(proc))
            return jobs[-1]
        in_job, counts, k32 = [], [], br.owned_process._kernel32
        real_resume_thread = k32.ResumeThread

        def resume(proc):  # POLISHC5FIX: the real process must already be in the job when it is resumed
            inside = ctypes.c_int(0)
            asked = bool(jobs and jobs[-1]) and k32.IsProcessInJob(int(proc._handle), int(jobs[-1]),
                                                                   ctypes.byref(inside))
            in_job.append(bool(asked) and bool(inside.value))
            # previous suspend count 1: still suspended here, so no resume path skipped this one
            with mock.patch.object(k32, "ResumeThread", lambda t: counts.append(real_resume_thread(t)) or counts[-1]):
                return REAL_RESUME(proc)
        runner, argv_for = self.adapter()
        with tempfile.TemporaryDirectory() as scratch, mock.patch.object(br.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(br, "_job_for", side_effect=job_for), mock.patch.object(br, "_resume", side_effect=resume), \
                mock.patch.object(br, "_close_job", side_effect=closes.append):  # a hard kill: the runner never closes
            pids = Path(scratch, "pids")
            worker = threading.Thread(target=lambda: out.append(runner(argv_for(None, None), b"soru", 60)))
            worker.start()
            try:
                for _ in range(600):  # bounded poll: 30 s
                    if pids.is_file() or not worker.is_alive():
                        break
                    threading.Event().wait(0.05)
                self.assertTrue(pids.is_file(), out)
                cli, grandchild = map(int, pids.read_text(encoding="ascii").split())
                self.assertTrue(alive(grandchild))
                self.assertEqual(len(jobs), 1)
                self.assertTrue(jobs[0])
                REAL_CLOSE_JOB(jobs[0])  # the service dies: the OS closes its job handle
                self.assertTrue(gone(cli))
                self.assertTrue(gone(grandchild))
                worker.join(30)
                self.assertFalse(worker.is_alive())
            finally:
                if pids.is_file():
                    for pid in map(int, pids.read_text(encoding="ascii").split()):
                        if alive(pid):
                            self.addCleanup(end_pid, pid)
        self.assertEqual(closes, jobs)  # the runner's own close was the patched no-op, once
        self.assertEqual((in_job, counts, len(out)), ([True], [1], 1))  # resumed once, after the assign; runner returned
        self.assertEqual(self.kills, [])

    def test_assign_failure_still_resumes_once(self):  # POLISHC5 acceptance 2
        runner, argv_for = self.adapter()
        kernel = FakeKernel(assign_ok=False)
        self.assertEqual(self.run_once(runner, argv_for, kernel), (0, b"cevap", None, False, result_line()))
        self.assertEqual(kernel.log, self.joined()[:-1] + [("close", 77), self.RESUMED])  # the failed assign first
        self.assertEqual(self.resumes, self.procs)
        self.assertEqual(len(self.resumes), 1)
        self.kills, self.procs, self.resumes = [], [], []
        self.outcome = subprocess.TimeoutExpired(["claude"], 5)
        with self.assertRaises(TimeoutError):
            self.run_once(runner, argv_for, FakeKernel(assign_ok=False))
        self.assertEqual((len(self.resumes), self.procs[0].killed), (1, 1))  # ended through _end_tree as today
        self.assertEqual(len(self.kills), int(sys.platform == "win32"))

    def test_resume_failure_kills_and_fails_closed(self):  # POLISHC5 acceptance 3
        runner, argv_for = self.adapter()
        kernel, self.resume_ok = FakeKernel(), False
        with self.assertRaises(RuntimeError):
            self.run_once(runner, argv_for, kernel)
        proc = self.procs[0]
        self.assertEqual((self.resumes, proc.killed, proc.reaps), ([proc], 1, []))
        self.assertEqual([kwargs["input"] for _argv, kwargs in self.calls], [None])  # the packet never went in
        self.assertEqual(self.calls[0][1]["timeout"], br.KILL_SECONDS)  # one bounded reap
        self.assertEqual(kernel.log, self.joined() + [("close", 77)])  # the job closed once
        self.assertFalse(runner.cancel())  # never registered as the live call
        self.resumes, self.procs = [], []
        with mock.patch.object(br.owned_process, "ownership_is_available", return_value=True):
            failure = self.port().ask(PACKET)
        self.assertIs(type(failure), brain_port.Failure, failure)
        self.assertEqual(failure.code, "runner_failed")
        self.assertEqual(self.procs[0].killed, 1)

    def test_kill_oserror_still_closes_job(self):  # PPBRAIN1: a kill that raises must not keep the job open
        runner, argv_for = self.adapter()
        kernel, self.resume_ok = FakeKernel(), False
        self.during = lambda: kernel.log.append(("reap",))  # PK3BRAINRT1 F3: the close and the reap in one log
        with mock.patch.object(FakeProc, "kill", side_effect=OSError("access denied")) as kill, \
                self.assertRaisesRegex(RuntimeError, "could not be resumed"):
            self.run_once(runner, argv_for, kernel)
        kill.assert_called_once_with()
        # closed once, which ends the suspended CLI, and only then reaped
        self.assertEqual(kernel.log, self.joined() + [("close", 77), ("reap",)])
        self.assertEqual([kwargs["input"] for _argv, kwargs in self.calls], [None])  # the packet never went in
        self.assertEqual(self.calls[0][1]["timeout"], br.KILL_SECONDS)  # still one bounded reap
        self.assertFalse(runner.cancel())

    NO_JOB = {"create fails": {"job": 0}, "limit fails": {"set_ok": False}, "assign fails": {"assign_ok": False}}

    def unresumed(self, kernel, kills, raises):
        """One call whose resume fails while proc.kill() does kills in turn; the steps after the failed resume:
        close, tree (_end_tree) and reap, in order."""
        self.kills, self.procs, self.calls, self.resume_ok = [], [], [], False
        runner, argv_for = self.adapter()
        self.during = lambda: kernel.log.append(("reap",))
        real = br._end_tree

        def end_tree(proc):
            kernel.log.append(("tree", proc.pid))
            real(proc)
        with mock.patch.object(FakeProc, "kill", side_effect=kills), \
                mock.patch.object(br, "_end_tree", side_effect=end_tree), self.assertRaises(raises):
            self.run_once(runner, argv_for, kernel)
        self.assertEqual([(kw["input"], kw["timeout"]) for _argv, kw in self.calls], [(None, br.KILL_SECONDS)])
        self.assertFalse(runner.cancel())  # never registered as the live call
        return kernel.log[kernel.log.index(self.RESUMED) + 1:]

    def test_neg_no_job_and_a_failing_kill_ends_the_tree_before_the_reap(self):  # PK3BRAINRT1 F1
        for name, over in self.NO_JOB.items():
            with self.subTest(case=name):
                steps = self.unresumed(FakeKernel(**over), OSError("access denied"), RuntimeError)
                self.assertEqual(steps, [("tree", FakeProc.pid), ("reap",)])
                self.assertEqual([argv[1:] for argv in self.kills],  # the real _end_tree ran
                                 [["/F", "/T", "/PID", str(FakeProc.pid)]] * int(sys.platform == "win32"))

    def test_neg_tree_end_only_without_a_job_and_after_a_failed_kill(self):  # PK3BRAINRT1 F1: nothing wider
        self.assertEqual(self.unresumed(FakeKernel(), OSError("access denied"), RuntimeError),
                         [("close", 77), ("reap",)])  # the closed job ended it
        self.assertEqual(self.unresumed(FakeKernel(job=0), [None], RuntimeError), [("reap",)])  # the kill ended it
        self.assertEqual(self.kills, [])

    def test_neg_keyboard_interrupt_in_kill_still_closes_and_reaps(self):  # PK3BRAINRT1 F2
        for stop in (KeyboardInterrupt, SystemExit):
            with self.subTest(stop=stop):  # the interrupt still goes up, after the cleanup
                self.assertEqual(self.unresumed(FakeKernel(), [stop()], stop), [("close", 77), ("reap",)])
                self.assertEqual(self.unresumed(FakeKernel(job=0), [stop(), None], stop),
                                 [("tree", FakeProc.pid), ("reap",)])

    def test_neg_keyboard_interrupt_in_the_tree_end_still_reaps(self):  # PK3BRAINRT1 F2: _end_tree kills again
        self.assertEqual(self.unresumed(FakeKernel(job=0), [OSError("access denied"), KeyboardInterrupt()],
                                        KeyboardInterrupt), [("tree", FakeProc.pid), ("reap",)])

    def test_shared_kernel32_argtypes_unchanged(self):  # PPBRAIN1: owned_process' handle keeps its own prototypes
        if sys.platform != "win32":  # no skip: off Windows there is no kernel32 and nothing is resumed
            self.assertIs(REAL_RESUME(SimpleNamespace(pid=1)), False)
            return
        names = ("CreateToolhelp32Snapshot", "Thread32First", "Thread32Next", "OpenThread", "ResumeThread", "CloseHandle")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # fresh: no earlier test has typed its functions
        # another user's own prototype: on purpose not the one _resume needs, or a shared write would leave no trace
        kernel.OpenThread.argtypes = (ctypes.c_uint64, ctypes.c_uint64, ctypes.c_uint64)
        kernel.OpenThread.restype = ctypes.c_uint64

        def prototypes():
            return {name: (getattr(kernel, name).argtypes, getattr(kernel, name).restype) for name in names}
        before = prototypes()
        proc = subprocess.Popen([sys.executable, "-I", "-c", "pass"], stdin=subprocess.DEVNULL,
                                creationflags=br.owned_process._CREATE_SUSPENDED | NO_CONSOLE_WINDOW)
        try:
            with mock.patch.object(br.owned_process, "_kernel32", kernel):
                self.assertIs(REAL_RESUME(proc), True)
            self.assertEqual(proc.wait(60), 0)  # it really ran: every private prototype was right
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(60)
        self.assertEqual(prototypes(), before)

    def test_resume_never_raises(self):
        def check(pid):
            self.assertIs(REAL_RESUME(SimpleNamespace(pid=pid)), False)  # no such single suspended thread
        each(self, (*HOSTILE_TEXT, None, -1, 0, 2 ** 70, 1.5, object()), check)
        self.assertIs(REAL_RESUME(SimpleNamespace()), False)
        with mock.patch.object(br.owned_process, "_kernel32", FakeKernel(), create=True):
            self.assertIs(REAL_RESUME(SimpleNamespace(pid=1)), False)


REAL_CLOSE_JOB = br._close_job


def end_pid(pid):
    """Test cleanup: ends a process a failed test left behind (Popen is no longer patched here)."""
    subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)


class DuplicateKeyTest(Base):
    """PPBRAIN1: a CLI line that names a key twice is refused by both stdout readers, never half believed."""
    DOUBLED = (
        b'{"type":"result","is_error":true,"is_error":false,"result":"cevap"}',
        b'{"type":"result","is_error":false,"result":"bir","result":"iki"}',
        b'{"type":"result","is_error":false,"result":"cevap","result":"cevap"}',  # the same value twice
        b'{"type":"system","\\u0074ype":"result","is_error":false,"result":"cevap"}',  # an escaped spelling
        b'{"type":"result","is_error":false,"result":"cevap","usage":{"input_tokens":1,"input_tokens":2}}',  # nested
        b'{"type":"result","is_error":false,"result":"cevap","x":[{"a":1,"a":1}]}',  # nested in a list
    )

    def test_duplicate_key_refused_first_reader(self):
        for line in self.DOUBLED:
            for before in (b"", result_line("eski") + b"\n"):  # no fall back to an earlier good result
                with self.subTest(line=line, before=before):
                    out = before + line + b"\n"
                    self.assertIsNone(br._last_result(out, 10 ** 6))
                    self.assertIsNone(br._result(out, 10 ** 6))
                    self.outcome, self.procs = (0, out), []
                    failure = self.port().ask(PACKET)
                    self.assertEqual((type(failure), getattr(failure, "code", None)), (brain_port.Failure, "exit"))
                    self.assertEqual(len(self.procs), 1)
        # as before: a line that is no JSON is still passed over, and one name in two objects is no double
        good = result_line("cevap", usage={"type": 1}, x=[{"a": 1}, {"a": 1}])
        self.assertEqual(br._result(good + b"\nnot json\n", 10 ** 6), b"cevap")

    def refused(self, line):
        """No answer from stdout that ends in this line, alone or after an earlier good result."""
        for before in (b"", result_line("eski") + b"\n"):
            for after in (b"", b"\n", b"\nnot json\n", b'\n{"type":"system"}\n'):
                out = before + line + after
                self.assertTrue(br._last_result(out, 10 ** 6) is None, (line[:80], before[:80], after))
                self.assertTrue(br._result(out, 10 ** 6) is None, (line[:80], before[:80], after))
        self.outcome, self.procs = (0, result_line("eski") + b"\n" + line + b"\n"), []
        failure = self.port().ask(PACKET)
        self.assertEqual((type(failure), getattr(failure, "code", None)), (brain_port.Failure, "exit"), line[:80])
        self.assertEqual(len(self.procs), 1)

    def test_too_deep_line_ends_the_search(self):  # PPBRAIN1FIX F1: RecursionError comes before the object hook
        lists, objects = b"[" * 100000 + b"]" * 100000, b'{"a":' * 100000 + b"1" + b"}" * 100000
        with self.assertRaises(RecursionError):
            json.loads(lists)
        each(self, (
            b'{"type":"result","is_error":true,"is_error":false,"result":"cevap","x":' + lists + b"}",  # doubled
            b'{"type":"result","is_error":true,"result":"cevap","x":' + lists + b"}",
            b'{"type":"result","is_error":true,"result":"cevap","x":' + objects + b"}",
            lists, b"[" * 100000,  # no object at all; and never closed
        ), self.refused)

    def test_huge_number_line_ends_the_search(self):  # PPBRAIN1FIX F2: a plain ValueError, no JSONDecodeError
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(4300)  # PK3BRAINRT1 F4: this machine's limit must not decide the result
        digits = b"9" * 5000
        with self.assertRaises(ValueError) as caught:
            json.loads(digits)
        self.assertNotIsInstance(caught.exception, json.JSONDecodeError)
        each(self, (
            b'{"type":"result","is_error":true,"is_error":false,"result":"cevap","x":' + digits + b"}",  # doubled
            b'{"type":"result","is_error":true,"result":"cevap","num_turns":' + digits + b"}",
            b'{"type":"result","is_error":true,"result":"cevap","usage":{"input_tokens":-' + digits + b"}}",
            digits,
        ), self.refused)

    def test_huge_number_test_sets_the_digit_limit_and_puts_it_back(self):  # PK3BRAINRT1 F4
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        for limit in (0, 6000):  # no limit; one above the test's number
            with self.subTest(limit=limit):
                sys.set_int_max_str_digits(limit)
                result = unittest.TestResult()
                type(self)("test_huge_number_line_ends_the_search").run(result)
                self.assertEqual((result.testsRun, result.failures, result.errors), (1, [], []))
                self.assertEqual(sys.get_int_max_str_digits(), limit)

    def test_wrong_type_line_ends_the_search(self):  # series decision: JSON, but no event with a type name
        each(self, (b"null", b"true", b"7", b"NaN", b'"result"', b"[]", b'[{"type":"result"}]', b"{}",
                    b'{"is_error":true,"result":"cevap"}', b'{"type":null}', b'{"type":["result"]}', b'{"type":1}'),
             self.refused)

    def test_only_a_line_that_is_no_json_is_passed_over(self):
        good = result_line("cevap")
        each(self, (b"", b"\r", b"   ", b"not json", b"{oops", good[:-1], b"\xef\xbb\xbf" + good,  # cut; BOM
                    b'{"type":"assistant"}', b'{"type":"Result"}'),  # and an event of another type
             lambda line: self.assertEqual(br._result(good + b"\n" + line + b"\n", 10 ** 6), b"cevap"))
        for bad in (b"[" * 100000, b"9" * 5000, b"null"):  # before the last result it is never reached
            self.assertEqual(br._result(bad + b"\n" + good, 10 ** 6), b"cevap", bad[:80])

    def test_a_last_line_cut_by_the_limit_gives_no_answer(self):
        out = result_line("eski") + b"\n" + result_line("cevap")
        self.assertEqual(br._result(out, len(out)), b"cevap")
        for limit in (len(out) - 1, len(result_line("eski")) + 1, len(result_line("eski"))):
            self.assertIsNone(br._result(out, limit), limit)

    def test_duplicate_key_refused_second_reader(self):
        server = '{"name":"%s","status":"connected"}' % bs.TOOL_SERVER_NAME
        init = ('{"type":"system","subtype":"init","mcp_servers":[%s]}' % server).encode()
        first = b'{"type":"assistant"}'

        def timings(*lines):
            arrivals = [float(n) for n in range(1, len(lines) + 1)]
            return br._timings(b"\n".join(lines), arrivals, 0.0, 0.5, 9.0, 10 ** 6)
        doubled = (
            init.replace(b'"subtype":"init"', b'"subtype":"x","subtype":"init"'),
            init.replace(b'"status":"connected"', b'"status":"failed","status":"connected"'),  # nested
            b'{"type":"assistant","type":"assistant"}',
        )
        for line in doubled:
            for lines, want in (((line,), (-1, -1, -1)), ((line, init, first), (2000, 2000, 3000)),
                                ((init, line, first), (1000, 1000, 3000)), ((first, line, init), (3000, 3000, 1000))):
                with self.subTest(lines=lines):  # the doubled line is no event: its own time is never reported
                    self.assertEqual(timings(*lines), (500, *want, 9000))
        self.assertEqual(timings(b"not json", init, first), (500, 2000, 2000, 3000, 9000))  # as before


class LimitTest(Base):
    """BRAINMAXTURN1: a CLI turn or budget limit fails as its own code, one process, never re-run."""
    write = None  # as NeedsYouTest: f(path) run inside the fake CLI call

    def fake_run(self, argv, **kwargs):
        if self.write is not None:
            self.write(Path(self.server_args(argv)[8]))
        return super().fake_run(argv, **kwargs)

    def limit(self, subtype):
        return 1, result_line(is_error=True, subtype=subtype, num_turns=9)

    def test_neg_a_resumed_limit_never_starts_a_fresh_session(self):
        port = self.port()
        self.assertEqual(port.ask(PACKET).text, "cevap")  # leaves its session to resume
        self.outcome = self.limit("error_max_turns")
        got = port.ask(PACKET)
        self.assertEqual((type(got), got.code), (brain_port.Failure, "limit_turns"))
        self.assertEqual(len(self.procs), 2)  # the resume only; no fresh retry of the same limit

    def test_cli_limits_fail_as_their_own_code(self):
        for subtype, code in (("error_max_turns", "limit_turns"), ("error_max_budget_usd", "limit_budget")):
            with self.subTest(subtype=subtype):
                self.outcome, self.procs = self.limit(subtype), []
                got = self.port().ask(PACKET)
                self.assertIs(type(got), brain_port.Failure, got)
                self.assertEqual(got.code, code)
                self.assertEqual(len(self.procs), 1)

    def test_a_crash_or_other_error_is_still_exit(self):
        for outcome in ((1, result_line(is_error=True, subtype="error_during_execution")), (1, result_line()), (2, b"")):
            with self.subTest(outcome=repr(outcome)[:40]):
                self.outcome = outcome
                self.assertEqual(self.port().ask(PACKET).code, "exit")

    def test_neg_security_stop_unchanged(self):
        def write(path):
            w = brain_record.Writer(str(path), clock=lambda: 1.5)
            w.start()
            w("read_file", "refused", "security_stop", "")
            w.close()
        self.write, self.outcome = write, self.limit("error_max_turns")
        port = self.port()
        got = port.ask(PACKET)
        self.assertEqual((type(got), got.code), (brain_port.Failure, "security_stop"))
        self.assertEqual(port._stop.__self__.stops, 1)

    def test_neg_a_bad_limit_code_is_internal(self):
        port = self.port()
        for code in ("exit", "timeout", ("limit_turns",), None):
            with self.subTest(code=code), mock.patch.object(port, "_runner", side_effect=brain_port.LimitStop(code)):
                self.assertEqual(port.ask(PACKET).code, "internal")

    def test_max_turns_failure_word_plain(self):
        from jarvis.face import local_service as ls
        self.assertEqual(ls.fail_word("limit_turns"), "çok adım sürdü, sonuç çıkmadı")
        self.assertEqual(ls.fail_word("limit_budget"), "tur bütçesi doldu")
        for code in sorted(brain_port.LIMIT_CODES):
            with self.subTest(code=code):
                word = ls.fail_word(code)
                self.assertTrue(0 < len(word) <= 40)  # the phone's short-word cap
                self.assertNotIn(ls.RETRY_HINT, ls.fail_text(code))  # a re-run hits the same limit
                self.assertNotIn(code, ls.QUALITY_CODES)


class StopFirstTest(Base):
    """BRAINSTOPLATE1: a security stop wins over every other end of the turn, is counted once, and the standby
    never gets the packet. A real pair of real ports over the fake CLI, on a fake clock."""
    OK_ROW = ("read_file", "ok", "", "")
    STOP_ROW = ("read_file", "refused", "security_stop", "")
    TIMEOUT = subprocess.TimeoutExpired(["claude"], 30)

    def setUp(self):
        super().setUp()
        self.now, self.overrun, self.write = 100.0, False, None

    def fake_run(self, argv, **kwargs):
        if self.write is not None:
            self.write(Path(self.server_args(argv)[8]))
        if self.overrun:  # the CLI runs through all the time it was given
            self.now += kwargs["timeout"] + 1
        return super().fake_run(argv, **kwargs)

    def brain(self):
        patcher = mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        return brain_standby.pair(lambda bait: br.build_port(
            self.config(), str(self.home), clock=lambda: self.now, limit_seconds=30, bait=bait))

    def check(self, brain, code, stops, processes):
        before = len(self.procs)
        got = brain.ask(PACKET)
        self.assertEqual((type(got), getattr(got, "code", got)), (brain_port.Failure, code))
        self.assertEqual(brain.primary._stop.__self__.stops, stops)
        self.assertEqual(len(self.procs) - before, processes)  # 2: the standby got the packet too

    @staticmethod
    def rows(*rows, seal=True):
        def write(path):
            w = brain_record.Writer(str(path), clock=lambda: 1.5)
            w.start()
            for row in rows:
                w(*row)
            w.close(seal=seal)
        return write

    def test_stop_row_then_a_real_timeout_is_one_counted_stop(self):
        self.overrun, self.outcome = True, self.TIMEOUT
        for seal in (True, False):  # False: the tool server was killed with the CLI, so no end line
            with self.subTest(seal=seal):
                self.write = self.rows(self.OK_ROW, self.STOP_ROW, seal=seal)
                self.check(self.brain(), "security_stop", 1, 1)

    def test_stop_row_beats_every_other_end_past_the_deadline(self):
        self.overrun = True
        ends = {"budget": (1, result_line(is_error=True, subtype="error_max_budget_usd", num_turns=9)),
                "max turns": (1, result_line(is_error=True, subtype="error_max_turns", num_turns=9)),
                "exit 1": (1, result_line()), "cut off": (0, result_line()[:20]), "whole answer": (0, result_line())}
        for name, outcome in ends.items():
            for seal in (True, False):
                with self.subTest(end=name, seal=seal):
                    self.outcome, self.write = outcome, self.rows(self.STOP_ROW, seal=seal)
                    self.check(self.brain(), "security_stop", 1, 1)

    def test_stop_row_beats_a_cancel_and_a_broken_pipe(self):
        for seal in (True, False):
            self.write = self.rows(self.STOP_ROW, seal=seal)
            with self.subTest(end="cancel", seal=seal):
                brain = self.brain()
                self.during = brain.primary._runner.cancel
                self.check(brain, "security_stop", 1, 1)
            with self.subTest(end="broken pipe", seal=seal):
                self.during, self.outcome = None, OSError("pipe broke")
                self.check(self.brain(), "security_stop", 1, 1)
            self.outcome = (0, result_line())

    def raw_ends(self, extra):
        """Every end of a call that reached the CLI, with extra in the CLI's raw output: name -> (setup, code as
        today, processes as today). A setup gets the brain, so it can cancel it."""
        def end(outcome, partial=b"", cancel=False):
            def setup(brain):
                self.outcome, self.partial = outcome, partial
                self.during = brain.primary._runner.cancel if cancel else None
            return setup

        def limit(subtype):
            return 1, extra + result_line(is_error=True, subtype=subtype, num_turns=9)

        return {"exit 1": (end((1, extra + result_line())), "exit", 2),
                "budget": (end(limit("error_max_budget_usd")), "limit_budget", 1),
                "max turns": (end(limit("error_max_turns")), "limit_turns", 1),
                "cut off": (end((0, extra + result_line()[:20])), "exit", 2),
                "time limit": (end(self.TIMEOUT, extra + result_line()[:20]), "timeout", 2),
                "time limit, whole answer": (end(self.TIMEOUT, extra + result_line()), "timeout", 2),
                "cancelled": (end((1, extra), cancel=True), "cancelled", 1),
                "broken pipe": (end(OSError("pipe broke"), extra), "runner_failed", 2)}

    def test_the_bait_only_in_the_raw_output_of_any_end_is_one_counted_stop(self):
        for name in self.raw_ends(b""):
            for write in (None, self.rows(self.OK_ROW), self.rows(self.OK_ROW, seal=False), self.rows(self.STOP_ROW)):
                with self.subTest(end=name):
                    self.write, brain = write, self.brain()
                    token = brain.primary._stop.__self__._token
                    note = json.dumps({"type": "user", "note": f"x {token} y"}).encode("ascii") + b"\n"
                    self.raw_ends(note)[name][0](brain)
                    self.check(brain, "security_stop", 1, 1)

    def test_neg_the_same_ends_without_the_bait_are_as_before(self):
        note = json.dumps({"type": "user", "note": "x"}).encode("ascii") + b"\n"
        for name, (setup, code, processes) in self.raw_ends(note).items():
            for write in (None, self.rows(self.OK_ROW), self.rows(self.OK_ROW, seal=False)):
                with self.subTest(end=name):
                    self.write, brain = write, self.brain()
                    setup(brain)
                    self.check(brain, code, 0, processes)

    def test_the_bait_in_the_raw_output_of_a_good_end_still_counts_once(self):
        brain = self.brain()
        note = json.dumps({"type": "user", "note": brain.primary._stop.__self__._token}).encode("ascii") + b"\n"
        self.outcome = (0, note + result_line())
        self.check(brain, "security_stop", 1, 1)

    def test_a_bait_check_that_fails_is_a_stop(self):
        for check in (mock.Mock(side_effect=RuntimeError), mock.Mock(return_value=None)):
            with self.subTest(check=check):
                self.outcome, brain = (1, result_line()), self.brain()
                brain.primary._runner.hit = check
                self.check(brain, "security_stop", 1, 1)
                check.assert_called_once()

    def test_what_the_tap_read_is_judged_when_the_reap_fails(self):
        for bait, want in ((True, ("security_stop", 1, 1)), (False, ("timeout", 0, 2))):
            with self.subTest(bait=bait):
                brain = self.brain()
                note = brain.primary._stop.__self__._token if bait else "x"

                def read(note=note):  # what communicate's reader thread does before the time is up
                    proc = self.procs[-1]
                    proc.stdout = br._Tap(io.BytesIO(note.encode("ascii") + b"\n"), [])
                    proc.stdout.read()

                self.during, self.outcome, self.partial = read, self.TIMEOUT, OSError("pipe still held")
                self.check(brain, *want)

    def test_a_last_line_without_its_newline_is_judged_when_the_pipe_stays_open(self):
        class Held(io.RawIOBase):
            """A pipe with data and no end: the second read would wait for ever, here it raises."""

            def __init__(self, data):
                self.data = data

            def readable(self):
                return True

            def readinto(self, into):
                if not self.data:
                    raise OSError("pipe still held")
                data, self.data = self.data, b""
                into[:len(data)] = data
                return len(data)

        for bait, want in ((True, ("security_stop", 1, 1)), (False, ("timeout", 0, 2))):
            with self.subTest(bait=bait):
                brain = self.brain()
                note = (brain.primary._stop.__self__._token if bait else "x").encode("ascii")

                def read(note=note):
                    proc = self.procs[-1]
                    proc.stdout = br._Tap(io.BufferedReader(Held(note)), [])
                    self.assertRaises(OSError, proc.stdout.read)

                self.during, self.outcome, self.partial = read, self.TIMEOUT, OSError("pipe still held")
                self.check(brain, *want)

    def test_a_disk_that_refuses_the_stop_row_is_a_stop(self):
        real = brain_record.Writer._write

        def write(writer, data):
            if writer.calls >= 2:  # from the stop row on, the end line included
                raise OSError("disk full")
            real(writer, data)

        self.overrun, self.outcome = True, self.TIMEOUT
        for seal in (True, False):
            with self.subTest(seal=seal), mock.patch.object(brain_record.Writer, "_write", write):
                self.write = self.rows(self.OK_ROW, self.STOP_ROW, seal=seal)
                self.check(self.brain(), "security_stop", 1, 1)

    def test_neg_no_stop_row_keeps_every_other_end(self):
        clean = (None, self.rows(self.OK_ROW), self.rows(self.OK_ROW, self.OK_ROW, seal=False), self.rows(seal=False))
        for n, write in enumerate(clean):  # None: no record file at all
            self.write = write
            with self.subTest(end="timeout", record=n):
                self.overrun, self.outcome = True, self.TIMEOUT
                self.check(self.brain(), "timeout", 0, 2)
            self.overrun = False
            with self.subTest(end="broken pipe", record=n):
                self.outcome = OSError("pipe broke")
                self.check(self.brain(), "runner_failed", 0, 2)
            with self.subTest(end="cancel", record=n):
                self.outcome, brain = (0, result_line()), self.brain()
                self.during = brain.primary._runner.cancel
                self.check(brain, "cancelled", 0, 1)
                self.during = None

    def test_neg_a_stop_row_of_an_earlier_turn_does_not_stop_this_one(self):
        brain = self.brain()
        self.write = self.rows(self.STOP_ROW)
        self.check(brain, "security_stop", 1, 1)
        self.write = self.rows(self.OK_ROW)
        self.assertEqual(getattr(brain.ask(PACKET), "text", None), "cevap")
        self.overrun, self.outcome = True, self.TIMEOUT
        self.check(brain, "timeout", 1, 2)

    def test_a_stop_returned_at_once_is_as_before(self):
        self.write = self.rows(self.STOP_ROW)
        self.check(self.brain(), "security_stop", 1, 1)

    def test_a_record_that_may_miss_a_row_is_a_stop(self):
        row, third = (brain_record.encode(n, 1.5, "read_file", "ok", "", "") for n in (1, 3))
        start = brain_record.START
        doubtful = {"torn row": lambda path: path.write_bytes(start + b"\n" + row + row[:20]),
                    "torn start": lambda path: path.write_bytes(start),
                    "no start": lambda path: path.write_bytes(row),
                    "malformed row": NeedsYouTest.raw(row, b"garbage"),
                    "failed write": NeedsYouTest.raw(row, third),
                    "failed write, sealed": NeedsYouTest.raw(row, brain_record.end_line(1, 1)),
                    "lost line": NeedsYouTest.raw(row, brain_record.end_line(2, 0)),
                    "not a file": lambda path: path.mkdir()}
        for overrun, outcome in ((True, self.TIMEOUT), (False, (0, result_line()))):
            self.overrun, self.outcome = overrun, outcome
            for name, self.write in doubtful.items():
                with self.subTest(record=name, overrun=overrun):
                    self.check(self.brain(), "security_stop", 1, 1)
            self.write = self.rows(self.OK_ROW)
            with self.subTest(record="too large", overrun=overrun), \
                    mock.patch.object(brain_record, "MAX_FILE_BYTES", 10):
                self.check(self.brain(), "security_stop", 1, 1)
            with self.subTest(record="reader broke", overrun=overrun), \
                    mock.patch.object(brain_record, "read", side_effect=RuntimeError):
                self.check(self.brain(), "security_stop", 1, 1)

    def test_turns_with_a_complete_record_never_count_as_a_stop(self):
        refused = ("read_file", "refused", "not_found", "")
        brain = self.brain()
        for n, rows in enumerate(((), (self.OK_ROW,), (refused,), (self.OK_ROW, refused), (self.OK_ROW,) * 20)):
            with self.subTest(turn=n):
                self.write, before = self.rows(*rows), len(self.procs)
                self.assertEqual(getattr(brain.ask(PACKET), "text", None), "cevap")
                self.assertEqual((brain.primary._stop.__self__.stops, len(self.procs) - before), (0, 1))

    def test_three_doubtful_records_in_a_row_act_exactly_as_three_real_stops(self):
        row = brain_record.encode(1, 1.5, "read_file", "ok", "", "")
        real = [self.rows(self.STOP_ROW)] * 3
        doubtful = [NeedsYouTest.raw(row, b"garbage"), NeedsYouTest.raw(row, brain_record.end_line(2, 0)),
                    lambda path: path.write_bytes(row)]
        seen = []
        for writes in (real, doubtful):
            brain, texts = self.brain(), []
            for n, self.write in enumerate(writes, 1):
                before = len(self.procs)
                got = brain.ask(PACKET)
                self.assertEqual((type(got), getattr(got, "code", got)), (brain_port.Failure, "security_stop"))
                self.assertEqual((brain.primary._stop.__self__.stops, len(self.procs) - before), (n, 1))
                texts.append(got.text)
            self.write, before = self.rows(self.OK_ROW), len(self.procs)
            after = brain.ask(PACKET)  # whatever three stops do to the next turn, both kinds do the same
            seen.append((texts, type(after), getattr(after, "code", None), after.text, len(self.procs) - before))
        self.assertEqual(seen[0], seen[1])


class GuardTest(unittest.TestCase):
    """ÖN K91: the brain_runtime.static and brain_fs.users guards are unchanged by BRAINJOB1."""

    def test_static_guard_gains_only_the_owned_process_module(self):
        before = {"jarvis.brain_honey", "jarvis.brain_port", "jarvis.brain_record", "jarvis.brain_session", "jarvis.brain_serve",
                  "jarvis.brain_turn_manifest", "jarvis.brain_usage",
                  "exe:taskkill.exe", "dll:kernel32", "which:CLI", "run:list(command.argv)", "run:taskkill"}
        self.assertEqual(_dependencies(SOURCE.read_text(encoding="utf-8")) - {"jarvis.owned_process"}, before)
        for name in ("test_only_write_is_the_records_folder", "test_reads_only_the_record_never_the_proposal_box",
                     "test_no_shell_network_or_private_import", "test_forbidden_names_absent"):
            result = unittest.TestResult()
            StaticTest(name).run(result)
            self.assertTrue(result.wasSuccessful(), (name, result.failures, result.errors))

    def test_users_guard_is_unchanged(self):
        from tests import test_brain_fs as users_guard
        self.assertEqual(users_guard.BRAIN_FS_USERS, frozenset({"brain_tools.py", "brain_turn_manifest.py"}))
        self.assertEqual(users_guard._unallowed_users(SOURCE.parent), [])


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
        # BRAINJOB1 reuses jarvis.owned_process for the kill-on-close job (spec acceptance 1).
        self.assertEqual(_dependencies(SOURCE.read_text(encoding="utf-8")),
                         {"jarvis.brain_honey", "jarvis.brain_port", "jarvis.brain_record", "jarvis.brain_session", "jarvis.brain_serve",
                          "jarvis.brain_turn_manifest", "jarvis.brain_usage", "jarvis.owned_process",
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
