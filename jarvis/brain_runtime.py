"""Brain runtime (BRAINRUNTIME1C): the production brain config and the BrainPort adapter.

``production_config`` picks the CLI, model and brain root; ``build_port`` wires the
brain session command builder into the runner + argv builder pair BrainPort expects.
Building starts nothing: no process, no file, no directory, no CLI lookup. Only an
ask() runs the CLI, once per call, with a fresh session and its own record file
under ``<service root>/talk/state/brain_records``. Stderr is never read back.
"""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - the runner is the one place that starts the brain CLI
import sys
import time
import uuid
from pathlib import Path

from jarvis import brain_port, brain_session

MODEL = "claude-fable-5-2"
EFFORT = "high"
CLI = "claude"
RECORDS = ("talk", "state", "brain_records")  # under the service root
CONTEXT_LIMIT_CHARS = 150_000
# A batch shim re-parses its arguments through cmd.exe: the JSON tool config in argv is not safe there.
SHIM_SUFFIXES = (".cmd", ".bat")
SERVE_MODULE = "jarvis.brain_serve"
_FAILED = (1, b"", None, False)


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
    return brain_session.BrainConfig(
        command=command, root=_brain_root(settings, root), model=MODEL,
        tool_server_command=sys.executable, effort=EFFORT, resumable=False,
    )


def _brain_root(settings, root):
    """settings["brain_root"] when it is an existing absolute directory, else root."""
    try:
        value = settings.get("brain_root") if isinstance(settings, dict) else None
        # No UNC or device path (\\host\share, \\?\): is_dir would probe the network, and brain_session wants a fixed drive.
        if type(value) is str and value and not value.replace("/", "\\").startswith("\\\\") \
                and Path(value).is_absolute() and Path(value).is_dir():
            return value
    except (OSError, ValueError):
        pass
    return root


def adapter(config, service_root):
    """(runner, argv_for, env) for BrainPort. env is the one scrubbed mapping both sides share."""
    records = Path(service_root, *RECORDS)
    env = {}
    built = []  # the BrainCommand argv_for made for the runner's next call; BrainPort's lock keeps calls in turn

    def argv_for(session_id, tool_server):
        del session_id, tool_server  # never resumed; the tool server is fixed by the config
        built.clear()
        record = records / (uuid.uuid4().hex + ".jsonl")
        records.mkdir(parents=True, exist_ok=True)  # the only write this module makes
        args = ("-m", SERVE_MODULE, "--root", str(config.root), "--home", str(service_root),
                "--record", str(record))
        command = brain_session.build(config._replace(tool_server_args=args))
        if type(command) is not brain_session.BrainCommand:
            raise ValueError("brain command refused: " + str(getattr(command, "code", "unknown")))
        built.append(command)
        env.clear()
        env.update(command.env)
        return command.argv

    def runner(argv, stdin, timeout):
        command = built.pop() if built else None
        if command is None or tuple(argv) != command.argv:
            raise RuntimeError("no brain command was built for this argv")
        # Same wire line as the session's own run step (brain_session.py:267).
        line = json.dumps({"type": "user", "message": {"role": "user", "content": stdin.decode("utf-8")}},
                          ensure_ascii=False) + "\n"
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
        return _FAILED if text is None else (0, text, None, False)

    return runner, argv_for, env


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
    """A BrainPort over the brain CLI; nothing runs until ask()."""
    runner, argv_for, env = adapter(config, service_root)
    limit = config.timeout_seconds if limit_seconds is None else limit_seconds
    return brain_port.BrainPort(runner, argv_for, config.tool_server_command, env, clock, limit, context_limit)
