"""Brain runtime (BRAINRUNTIME1C): the production brain config and the BrainPort adapter.

``production_config`` picks the CLI, model and brain root; ``build_port`` wires the
brain session command builder into the runner + argv builder pair BrainPort expects.
Building starts nothing: no process, no file, no directory, no CLI lookup. Only an
ask() runs the CLI, once per call, with a fresh session and its own record file
under ``<service root>/talk/state/brain_records``. Stderr is never read back. The bounded stdout is
handed back in memory only (BrainPort Reply.cli_json); it is never written or logged.
A bad config or service root is a brain_session.Refused, never an exception.
"""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - the runner is the one place that starts the brain CLI
import sys
import time
import uuid
from pathlib import Path

from jarvis import brain_port, brain_record, brain_session

MODEL = "claude-fable-5-2"
EFFORT = "high"
CLI = "claude"
RECORDS = ("talk", "state", "brain_records")  # under the service root
CONTEXT_LIMIT_CHARS = 150_000
# A batch shim re-parses its arguments through cmd.exe: the JSON tool config in argv is not safe there.
SHIM_SUFFIXES = (".cmd", ".bat")
SERVE_MODULE = "jarvis.brain_serve"
# The tool server inherits the CLI cwd (the brain root). "-m" would put that cwd first on sys.path, so a
# jarvis/ folder there could replace the server: "-I" keeps cwd, PYTHON* env and user site off sys.path,
# and the launcher imports the server from this install's package root only.
TRUSTED_ROOT = str(Path(__file__).resolve().parent.parent)
SERVE_CODE = (f"import runpy,sys;sys.path.insert(0,{TRUSTED_ROOT!r});"
              f"runpy.run_module({SERVE_MODULE!r},run_name='__main__',alter_sys=True)")
_FAILED = (1, b"", None, False, None)
PROPOSE = "propose"  # a name in brain_session.TOOL_NAMES (tested); its "ok" record means a proposal was stored


def production_config(settings, root):
    """The production BrainConfig, or brain_session.Refused("unavailable") when no usable CLI is found."""
    try:
        command = shutil.which(CLI)
    except Exception:  # noqa: BLE001 - a broken lookup is an unavailable CLI, never an escape
        command = None
    if type(command) is not str or not command:
        return brain_session.Refused("unavailable")
    if command.lower().endswith(SHIM_SUFFIXES):
        return brain_session.Refused("unavailable")  # shim: same code, brain_session.Refused carries no reason
    config = brain_session.BrainConfig(
        command=command, root=root, model=MODEL,
        tool_server_command=sys.executable, effort=EFFORT, resumable=False,
    )
    return _with_brain_root(config, settings)


def _with_brain_root(config, settings):
    """config with settings["brain_root"] when brain_session.build accepts it, else config unchanged."""
    try:
        value = settings.get("brain_root") if isinstance(settings, dict) else None
    except Exception:  # noqa: BLE001 - a broken settings mapping keeps the default root
        value = None
    if type(value) is not str or not value:
        return config
    # build's own root check refuses a mapped, removable or UNC drive before any stat on it; build never raises.
    candidate = config._replace(root=value)
    return candidate if type(brain_session.build(candidate, {})) is brain_session.BrainCommand else config


def _refusal(config, service_root):
    """A brain_session.Refused for a config or service root adapter cannot use, else None."""
    if type(config) is brain_session.Refused:
        return config  # production_config's own refusal ("unavailable") passes through unchanged
    if type(config) is not brain_session.BrainConfig:
        return brain_session.Refused("config_invalid")
    if type(service_root) not in (str, type(Path())):  # exact types: a subclass's __fspath__ would run caller code
        return brain_session.Refused("service_root_invalid")
    text = str(service_root)
    if not text or "\x00" in text or not Path(text).is_absolute():
        return brain_session.Refused("service_root_invalid")
    return None


def _long_name(text):
    """text with its 8.3 short ("~") parts expanded, links and drives kept as written; else text unchanged.
    Only a drive-letter Windows path holding "~" is looked up: UNC and device roots are never looked up."""
    # Any mix of slashes spells a UNC or device prefix (\\, //, \/, /\); all of them stay unlooked-up.
    if "~" not in text or sys.platform != "win32" or text.startswith(("\\\\", "//", "\\/", "/\\")):
        return text
    # shortcut: a mapped/subst drive or a link to a share is still looked up; check GetDriveTypeW if one is seen.
    # shortcut: a root that does not exist yet keeps its short name; expand an existing parent if one is seen.
    try:
        import ctypes  # Windows-only short-name expansion; unlike resolve() it never follows a junction
        buf = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetLongPathNameW(text, buf, len(buf))
        return buf.value if 0 < size < len(buf) else text
    except Exception:  # noqa: BLE001 - a failed lookup keeps the root as given; the tool server still checks it
        return text


def adapter(config, service_root):
    """(runner, argv_for, env) for BrainPort, or a brain_session.Refused. env is the one scrubbed mapping both
    sides share."""
    refused = _refusal(config, service_root)
    if refused is not None:
        return refused
    service_root = _long_name(str(service_root))
    records = Path(service_root, *RECORDS)
    env = {}
    built = []  # the BrainCommand argv_for made for the runner's next call; BrainPort's lock keeps calls in turn

    def argv_for(session_id, tool_server, entry=""):
        del session_id, tool_server  # never resumed; the tool server is fixed by the config
        # entry: the turn's view entry id, kept for this call's runner only (BRAINVIEWSRV1 writes the manifest)
        built.clear()
        record = records / (uuid.uuid4().hex + ".jsonl")
        records.mkdir(parents=True, exist_ok=True)  # the only write this module makes
        args = ("-I", "-c", SERVE_CODE, "--root", str(config.root), "--home", str(service_root),
                "--record", str(record))
        command = brain_session.build(config._replace(tool_server_args=args))
        if type(command) is not brain_session.BrainCommand:
            raise ValueError("brain command refused: " + str(getattr(command, "code", "unknown")))
        built.append((command, record, entry))
        env.clear()
        env.update(command.env)
        return command.argv

    def runner(argv, stdin, timeout):
        command, record, _entry = built.pop() if built else (None, None, "")  # _entry: stored, not used yet
        if command is None or tuple(argv) != command.argv:
            raise RuntimeError("no brain command was built for this argv")
        # Same packet bound as the session's run step (brain_session.py:265); BrainPort maps this to runner_failed.
        if type(stdin) is not bytes or len(stdin) > brain_session.MAX_PACKET_BYTES:
            raise ValueError("brain packet is not bytes or exceeds MAX_PACKET_BYTES")
        # Same wire line as the session's own run step (brain_session.py:267).
        line = json.dumps({"type": "user", "message": {"role": "user", "content": stdin.decode("utf-8")}},
                          ensure_ascii=False) + "\n"
        # shortcut: capture_output buffers stdout and stderr unbounded; max_output_bytes is checked only after
        # exit. Read stdout with a cap and send stderr to DEVNULL when a chatty CLI makes memory matter.
        # shortcut: on Windows a timeout kills only the direct child, then run() drains the pipes with no
        # deadline, so the MCP tool server holding them can keep ask() past its limit. Kill the process tree
        # (job object) with a bounded pipe wait when a hung tool server is seen.
        try:
            done = subprocess.run(  # nosec B603 - list argv from brain_session.build, no shell
                list(command.argv), cwd=str(command.cwd), env=command.env, input=line.encode("utf-8"),
                capture_output=True, timeout=timeout, shell=False, check=False,
            )
        except subprocess.TimeoutExpired:  # run() has already killed the child
            raise TimeoutError("brain call ran past its time limit") from None
        if type(done.returncode) is not int or done.returncode != 0 or type(done.stdout) is not bytes:
            return _FAILED
        text = _result(done.stdout, command.max_output_bytes)
        # The 5th item is the whole stdout, already bounded by _result: the canary reads a few fields from it.
        return _FAILED if text is None else (0, text, None, _needs_you(record, runner.counts), done.stdout)

    runner.counts = {"record_unread": 0}  # calls whose record was missing or not whole: needs_you False
    return runner, argv_for, env


def _needs_you(record, counts):
    """True when this call's record holds an "ok" propose line. Reads only the record; it is kept, not deleted."""
    records = brain_record.read(record)  # never raises
    if type(records) is not brain_record.Records:
        counts["record_unread"] += 1
        return False
    return any(r["tool"] == PROPOSE and r["outcome"] == "ok" for r in records)


def _result(out, limit):
    """The result text as UTF-8 bytes, or None. Mirrors the session's reply parser (brain_session.py:286-300)."""
    if len(out) > limit:
        return None
    try:
        text = out.decode("utf-8")
    except UnicodeDecodeError:
        return None
    for line in reversed(text.split("\n")):  # not splitlines: U+2028 may sit unescaped inside a JSON string
        try:
            payload = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(payload, dict) or payload.get("type") != "result":
            continue
        result = payload.get("result")
        if payload.get("is_error") is not False or type(result) is not str:
            return None
        try:
            return result.encode("utf-8")
        except UnicodeEncodeError:  # a lone surrogate from a \ud800 escape
            return None
    return None


def build_port(config, service_root, *, clock=time.monotonic, limit_seconds=None,
               context_limit=CONTEXT_LIMIT_CHARS):
    """A BrainPort over the brain CLI, or a brain_session.Refused; nothing runs until ask()."""
    made = adapter(config, service_root)
    if type(made) is brain_session.Refused:
        return made
    runner, argv_for, env = made
    limit = config.timeout_seconds if limit_seconds is None else limit_seconds
    return brain_port.BrainPort(runner, argv_for, config.tool_server_command, env, clock, limit, context_limit)
