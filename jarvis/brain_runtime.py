"""Brain runtime (BRAINRUNTIME1C): the production brain config and the BrainPort adapter.

``production_config`` picks the CLI, model and brain root; ``build_port`` wires the
brain session command builder into the runner + argv builder pair BrainPort expects.
Building starts nothing: no process, no file, no directory, no CLI lookup. Only an
ask() runs the CLI, once, each run with its own record file under
``<service root>/talk/state/brain_records``. The one exception is a resume that ends
without a reply (no timeout, cancel or CLI limit): BrainPort runs that ask a second
time, as a fresh session. Every session is fresh and leaves no chat record on disk,
unless the injected warm getter says True for that turn (E1RUNTIME1; the service host injects one, E1WIRE2). Each
session id such a turn used goes to the injected wrote callable, whose owner removes its record later (E1WIRE2RL).
Stderr is never read back. The bounded stdout is
handed back in memory only (BrainPort Reply.cli_json); it is never written or logged.
Around each ask() brain_turn_manifest writes the turn's image manifest and empties it after (BRAINVIEWSRV1).
A bad config or service root is a brain_session.Refused, never an exception.
"""

from __future__ import annotations

import datetime
import json
import re
import shutil
import subprocess  # nosec B404 - the runner is the one place that starts the brain CLI
import sys
import threading
import time
import uuid
from pathlib import Path

from jarvis import (brain_honey, brain_port, brain_record, brain_session, brain_turn_manifest, brain_usage,
                    owned_process)

MODEL = "claude-fable-5-2"
EFFORT = "high"
MAX_BUDGET_USD = 2.0  # BRAINBUDGET1: 1.0 stopped every turn (error_max_budget_usd at turns 8-9)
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
LIMITS = {"error_max_turns": "limit_turns", "error_max_budget_usd": "limit_budget"}  # BRAINMAXTURN1
_TIMED_OUT = object()
_MISSING = object()  # _wait's timeout marker: communicate itself may hand back stdout None
PROPOSE = "propose"  # a name in brain_session.TOOL_NAMES (tested); its "ok" record means a proposal was stored
KILL_SECONDS = 10  # bound on ending a process tree and reaping it
# trusted_exec.NO_CONSOLE_WINDOW's value; spelled here because this module's dependency set is pinned (tested)
NO_CONSOLE_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# The cancel marker lives in brain_port (this module imports it): ask() maps it to the typed "cancelled".
Cancelled = brain_port.Cancelled
CANCELLED = brain_port.CANCELLED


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
        max_budget_usd=MAX_BUDGET_USD,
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


def _picked(config, choice):
    """BRAINPICK1: config with the injected pick's (alias, effort); a None, raising or malformed pick keeps config's.

    The alias goes to --model as is (the CLI resolves it); brain_session still validates both values."""
    try:
        pick = choice() if choice is not None else None
    except Exception:  # noqa: BLE001 - a broken pick is no pick
        return config
    if (type(pick) is not tuple or len(pick) != 2 or type(pick[0]) is not str
            or (pick[1] is not None and type(pick[1]) is not str)):
        return config
    return config._replace(model=pick[0], effort=pick[1])


def _is_warm(warm):
    """E1RUNTIME1: only an exact True from the injected getter is warm; None (no getter), odd or raising is off."""
    try:
        return warm() is True
    except Exception:  # noqa: BLE001 - unknown means off: no chat record stays on disk on a guess
        return False


def adapter(config, service_root, attachments=None, out_root=None, choice=None, warm=None, wrote=None):
    """(runner, argv_for, env) for BrainPort, or a brain_session.Refused. env is the one scrubbed mapping both
    sides share. attachments: the injected source with for_entry(entry_id), or None (no images). choice: a
    getter read on each argv_for, returning (alias, effort) or None (BRAINPICK1); not read when BrainPort set
    argv_for.again: the second run of one ask uses the pick of the first (BRAINPICK4).
    warm (E1RUNTIME1): a getter read once on each argv_for; True: the CLI keeps the session and resumes the id
    BrainPort hands over.
    wrote (E1WIRE2RLFIX): wrote(session id, ended). Called with False before a warm CLI starts; only its True lets
    the session start. Called with True once that CLI ended, whatever the end, and for any other id it named."""
    refused = _refusal(config, service_root)
    if refused is not None:
        return refused
    service_root = _long_name(str(service_root))
    turns = brain_turn_manifest.paths(service_root)  # (manifest, attachment root), both refused to the brain
    if type(turns) is brain_session.Refused:
        return turns
    records = Path(service_root, *RECORDS)
    env = {}
    held = [config]  # BRAINPICK4: the config with the pick of the ask that runs now
    built = []  # the BrainCommand argv_for made for the runner's next call; BrainPort's lock keeps calls in turn

    def argv_for(session_id, tool_server, entry=""):
        del tool_server  # fixed by the config
        argv_for.resumes = False  # BrainPort's E1RETRY1 mark: True only when this argv holds the session id
        again, argv_for.again = argv_for.again, False  # taken at once: a raise below never holds a pick for the next ask
        if again is not True:
            held[0] = _picked(config, choice)
        # entry: the turn's view entry id, the manifest's "turn"; "" is a turn without images
        while built:  # a command that never reached the runner: its session is no longer running either
            _tell(wrote, built.pop()[4][2], True)
        record = records / (uuid.uuid4().hex + ".jsonl")
        records.mkdir(parents=True, exist_ok=True)  # the only write this module makes itself
        images = brain_turn_manifest.prepare(service_root, entry, attachments)  # never raises
        view = ("--turn", turns[0], "--att-root", turns[1]) if images else ()
        args = ("-I", "-c", SERVE_CODE, "--root", str(config.root), "--home", str(service_root),
                "--record", str(record), *view, *_out_args(out_root, config.root, service_root))
        is_open = _is_warm(warm)  # only a warm turn's session may be kept by the CLI
        resumes = is_open and session_id is not None
        # E1WIRE2RLFIX: the id of a warm session is chosen here and owed on disk before any CLI can start with it;
        # an id that could not be stored is not used, and the turn runs without a kept session.
        own = (session_id if resumes else str(uuid.uuid4())) if is_open else None
        for _ in range(2):
            turn = held[0]._replace(tool_server_args=args, resumable=is_open)
            command = brain_session.resume(turn, session_id) if resumes else brain_session.build(turn)
            if type(command) is not brain_session.BrainCommand:
                brain_turn_manifest.clear(service_root, quiet=not images)
                raise ValueError("brain command refused: " + str(getattr(command, "code", "unknown")))
            if own is None or _tell(wrote, own, False):
                break
            is_open, resumes, own = False, False, None
        if own is not None and not resumes:
            at = command.argv.index("--no-chrome") + 1  # where brain_session puts its own session words
            command = command._replace(argv=command.argv[:at] + ("--session-id", own) + command.argv[at:])
        built.append((command, record, entry, images, (is_open, resumes, own)))
        argv_for.resumes = resumes
        env.clear()
        env.update(command.env)
        return command.argv

    argv_for.again = False

    def runner(argv, stdin, timeout):
        runner.writer = ()  # TGMODELLINE2: no answer yet; an earlier run's model never stands under this one
        command, record, _entry, images, session = built.pop() if built else (None, None, "", False, None)
        if command is None:
            raise RuntimeError("no brain command was built for this argv")
        try:
            result = _run(command, record, argv, stdin, timeout, session)
            runner.writer = _writer(result, held[0].effort)  # held: still this argv's pick, BrainPort's lock holds
            return result
        finally:  # done, error, timeout or exception: the next reader sees no turn's images
            try:
                _tell(wrote, session[2], True)  # E1WIRE2RLFIX: its CLI ended, so its record may be removed now
            finally:
                brain_turn_manifest.clear(service_root, quiet=not images)

    def _run(command, record, argv, stdin, timeout, session):
        if tuple(argv) != command.argv:
            raise RuntimeError("no brain command was built for this argv")
        # Same packet bound as the session's run step (brain_session.py:265); BrainPort maps this to runner_failed.
        if type(stdin) is not bytes or len(stdin) > brain_session.MAX_PACKET_BYTES:
            raise ValueError("brain packet is not bytes or exceeds MAX_PACKET_BYTES")
        time_line = _time_line()  # CLOCK1: only on the wire; screens and usage numbers see the bare packet
        if len(stdin) + len(time_line.encode("utf-8")) > brain_session.MAX_PACKET_BYTES:
            time_line = ""  # the bound holds with the line; a packet that fits alone is still sent
        # Same wire form as the session's own run step (brain_session.run).
        line = json.dumps({"type": "user", "message": {"role": "user", "content": time_line + stdin.decode("utf-8")}},
                          ensure_ascii=False) + "\n"
        # shortcut: communicate buffers stdout and stderr unbounded; max_output_bytes is checked only after
        # exit. Read stdout with a cap and send stderr to DEVNULL when a chatty CLI makes memory matter.
        # POLISHC5: started suspended so no child the CLI starts can run before the job holds it.
        suspended = owned_process.ownership_is_available()
        t0 = _clock()  # BRAINWARM1: every timing is ms from here
        proc = subprocess.Popen(  # nosec B603 - list argv from brain_session.build, no shell
            list(command.argv), cwd=str(command.cwd), env=command.env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
            creationflags=(owned_process._CREATE_SUSPENDED | NO_CONSOLE_WINDOW) if suspended else NO_CONSOLE_WINDOW,
        )
        spawned, arrivals = _clock(), []
        if sys.platform == "win32" and getattr(proc, "stdout", None) is not None:
            proc.stdout = _Tap(proc.stdout, arrivals)  # only Windows' communicate reads through stdout.read()
        job = _job_for(proc)  # BRAINJOB1: a hard kill of this process still ends the CLI tree; None: runs as before
        if suspended and not _resume(proc):  # resumed exactly once, job or not; never left suspended
            killed = False
            try:
                proc.kill()
                killed = True
            except Exception:  # noqa: BLE001, S110 - closing the job or ending the tree still ends it  # nosec B110
                pass
            finally:  # PK3BRAINRT1: a KeyboardInterrupt inside kill skips neither the close nor the reap
                try:
                    _close_job(job)
                    if job is None and not killed:
                        _end_tree(proc)  # no job whose close ends it
                finally:  # _end_tree kills again, so it can be interrupted too
                    try:
                        proc.communicate(timeout=KILL_SECONDS)
                    except Exception:  # noqa: BLE001, S110 - the call fails closed below either way  # nosec B110
                        pass
            raise RuntimeError("brain CLI could not be resumed")  # BrainPort maps this to runner_failed
        with guard:
            live["proc"], live["cancelled"] = proc, False
        broken, heard = None, []
        try:
            out = _wait(proc, line.encode("utf-8"), timeout, heard)  # _TIMED_OUT: the tree already ended
        except Exception as error:  # noqa: BLE001 - raised again below, once the stop mark is read
            out, broken = None, error
        finally:
            with guard:
                cancelled = live["cancelled"]
                live["proc"], live["cancelled"] = None, False
            _close_job(job)  # once per call: ends whatever the CLI left running
        ended = _clock()
        # BRAINSTOPLATE1: the first thing judged once the CLI ended; it wins below. The raw output counts at every
        # end: whole after an exit, else what the last reap or (when that failed) the tap got.
        raw = out if type(out) is bytes else b"".join(part for part in heard if type(part) is bytes) \
            or b"".join(tuple(getattr(getattr(proc, "stdout", None), "chunks", ())))
        is_open, resumed, held = session
        # before any raise: each end may leave a record. The output only confirms the id this run was started with.
        alone = _tell_ids(wrote, held, raw, command.max_output_bytes) if is_open else True
        stopped = _stopped(record) or _baited(runner.hit, raw)
        if broken is not None and not stopped:
            raise broken
        done = not cancelled and type(out) is bytes
        text = _result(out, command.max_output_bytes) if done and type(proc.returncode) is int \
            and proc.returncode == 0 else None
        # BRAINUSAGE1: one int-only line per run that reached the CLI; never raises. K27: no CLI JSON on disk.
        # BRAINDIAG1: usage and the why-not codes come from one parse; only ints and fixed words reach disk.
        payload = _last_result(out, command.max_output_bytes) if done else None
        rc = proc.returncode if done and type(proc.returncode) is int else -1
        diag = (rc, *_diag(payload))
        brain_usage.save(service_root, _usage(payload), len(stdin.decode("utf-8")), text is not None,
                         timings=_timings(out if done else None, arrivals, t0, spawned, ended,
                                          command.max_output_bytes),
                         diag=diag, warm=resumed)
        # The 5th item is the whole stdout, already bounded by _result: the canary reads a few fields from it.
        if stopped:  # HONEYTOK1: a tool call hit the bait; the stop mark wins over every other end
            return (0, brain_honey.STOP_MARK.encode("ascii"), None, _needs_you(record, runner.counts),
                    None if text is None else out)
        if cancelled:
            return CANCELLED  # whatever the CLI printed is dropped: a cancelled turn is never an answer
        if out is _TIMED_OUT:
            raise TimeoutError("brain call ran past its time limit")
        if text is None:
            if diag[1] in LIMITS:  # BRAINMAXTURN1: a CLI limit fails as its own code; nothing re-runs it
                raise brain_port.LimitStop(LIMITS[diag[1]])
            return _FAILED
        needs_you, names, reasons = _facts(record, runner.counts)
        # E1WIRE2RLFIX: kept only when the CLI named the very id it was given and no other; else warm ends
        kept = held if is_open and alone and payload.get("session_id") == held else None
        return (0, text, kept, needs_you, out, names, reasons) if names else (0, text, kept, needs_you, out)

    live = {"proc": None, "cancelled": False}  # the running call's process; BrainPort runs one call at a time
    guard = threading.Lock()

    def cancel():
        """Ends the running call's process tree; that call returns CANCELLED. False (a no-op) when no call is
        running, it is already cancelled, or communicate() has reaped it (returncode set; its answer stands).
        Not poll(): an exited CLI whose pipes a grandchild still holds stays cancellable. Never raises.
        shortcut: a cancel before the process has started is a no-op; queue it when a caller needs that."""
        with guard:
            proc = live["proc"]
            if proc is None or live["cancelled"] or proc.returncode is not None:
                return False
            live["cancelled"] = True
        _end_tree(proc)
        return True

    runner.counts = {"record_unread": 0}  # calls whose record was missing or not whole: needs_you False
    runner.cancel = cancel
    runner.writer = ()  # TGMODELLINE2: (model id, effort) of the run that just answered; BrainPort reads it
    runner.hit = None  # the bait check of the raw output; build_port sets it
    return runner, argv_for, env


def _wait(proc, data, timeout, heard):
    """proc's stdout after it exits, or _TIMED_OUT when it ran past timeout. Any failure ends the tree and reaps it
    (bounded); what the CLI had printed by then goes to the list heard."""
    try:
        return proc.communicate(input=data, timeout=timeout)[0]
    except Exception as error:
        _end_tree(proc)
        try:
            heard.append(proc.communicate(timeout=KILL_SECONDS)[0])  # a process outside the tree may hold the pipes
        except Exception:  # noqa: BLE001, S110 - the call has already failed  # nosec B110
            pass
        if isinstance(error, subprocess.TimeoutExpired):
            return _TIMED_OUT
        raise
    except BaseException:
        _end_tree(proc)
        raise


def _job_for(proc):
    """A kill-on-close job holding proc, the way work_checks._spawn_owned builds one; None when there is no job
    (not Windows, create, limit or assign failed): the call then runs as before and _end_tree still ends it.
    proc starts suspended, so it is in the job before it runs any code (POLISHC5). Never raises."""
    handle = getattr(proc, "_handle", None)  # Popen's process handle on Windows
    if handle is None or not owned_process.ownership_is_available():
        return None
    job = None
    try:
        from ctypes import byref, sizeof, wintypes
        k32 = owned_process._kernel32
        job = k32.CreateJobObjectW(None, None)
        if job:
            limits = owned_process._JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            limits.BasicLimitInformation.LimitFlags = owned_process._JOB_KILL_ON_CLOSE
            if (k32.SetInformationJobObject(wintypes.HANDLE(job), owned_process._JOB_EXTENDED_LIMIT,
                                            byref(limits), sizeof(limits))
                    and owned_process._assign_to_job(int(job), int(handle))):
                return job
    except Exception:  # noqa: BLE001, S110 - no job: the call still runs  # nosec B110
        pass
    _close_job(job)
    return None


def _resume(proc):
    """Resumes proc, started suspended, through its one thread; False when that fails. Never raises.
    Popen keeps no thread handle, so the thread is found by a kernel32 thread snapshot of proc.pid."""
    snap = thread = None
    try:
        import ctypes
        from ctypes import wintypes

        class Entry(ctypes.Structure):  # THREADENTRY32
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ThreadID", wintypes.DWORD),
                        ("th32OwnerProcessID", wintypes.DWORD), ("tpBasePri", wintypes.LONG),
                        ("tpDeltaPri", wintypes.LONG), ("dwFlags", wintypes.DWORD)]

        k32 = owned_process._kernel32
        # PPBRAIN1: k32["name"] is a new function object each time (k32.name is one shared by every user of the
        # handle), so these prototypes are this call's own and owned_process' handle is left as it was.
        snapshot, open_thread = k32["CreateToolhelp32Snapshot"], k32["OpenThread"]
        first, following = k32["Thread32First"], k32["Thread32Next"]
        snapshot.argtypes, snapshot.restype = (wintypes.DWORD, wintypes.DWORD), wintypes.HANDLE
        first.argtypes = following.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
        first.restype = following.restype = wintypes.BOOL
        open_thread.argtypes, open_thread.restype = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), wintypes.HANDLE
        snap = snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
        if snap in (None, ctypes.c_void_p(-1).value):
            snap = None
            return False
        entry, tids = Entry(), []
        entry.dwSize = ctypes.sizeof(Entry)
        more = first(wintypes.HANDLE(snap), ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == proc.pid:
                tids.append(entry.th32ThreadID)
            more = following(wintypes.HANDLE(snap), ctypes.byref(entry))
        if len(tids) != 1:  # a process started suspended has its main thread only
            return False
        thread = open_thread(0x2, False, tids[0])  # THREAD_SUSPEND_RESUME
        return bool(thread) and k32.ResumeThread(wintypes.HANDLE(thread)) != owned_process._RESUME_FAILED
    except Exception:  # noqa: BLE001 - not resumed: the caller kills it
        return False
    finally:
        for handle in (thread, snap):
            try:
                if handle:
                    owned_process._kernel32.CloseHandle(wintypes.HANDLE(handle))
            except Exception:  # noqa: BLE001, S110 - a handle left open ends with this process  # nosec B110
                pass


def _close_job(job):
    """Closes a job from _job_for (its processes end with it). A None job is a no-op. Never raises."""
    if not job:
        return
    try:
        from ctypes import wintypes
        owned_process._kernel32.CloseHandle(wintypes.HANDLE(job))
    except Exception:  # noqa: BLE001, S110 - nothing more to end  # nosec B110
        pass


def _taskkill():
    """taskkill.exe's absolute System32 path on Windows, else None."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes  # Windows-only lookup; an absolute path so no PATH entry can stand in for it
        buf = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf))
        return str(Path(buf.value, "taskkill.exe")) if 0 < size < len(buf) else None
    except Exception:  # noqa: BLE001 - no lookup: only the direct child is killed
        return None


def _end_tree(proc):
    """Ends proc and, on Windows, every process it started (grandchildren included). Never raises.
    proc still holds its process handle, so Windows cannot hand its PID to another process meanwhile.
    shortcut: off Windows only the direct child is killed; start it in its own session and kill the group
    when a POSIX host runs the brain. A grandchild whose parent already exited is not reached by /T either."""
    taskkill = _taskkill()
    if taskkill is not None:
        try:
            subprocess.run(  # nosec B603 - absolute System32 path, fixed argv, no shell
                [taskkill, "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, shell=False, check=False,
                timeout=KILL_SECONDS, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:  # noqa: BLE001, S110 - proc.kill below still ends the direct child  # nosec B110
            pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001, S110 - already gone  # nosec B110
        pass


def _facts(record, counts):
    """(needs_you, written names, their reasons) from this call's record: the "ok" write_output lines in order
    (BRAINOUTCHIP1, XLSXSTATE1; brain_port keeps the valid names and turns each reason into a state). Reads only
    the record; it is kept, and the written files are never opened."""
    records = brain_record.read(record)  # never raises; size-capped and strict
    if type(records) is not brain_record.Records:
        counts["record_unread"] += 1
        return False, (), ()
    landed = [r for r in records if r["tool"] == "write_output" and r["outcome"] == "ok"]
    return (any(r["tool"] == PROPOSE and r["outcome"] == "ok" for r in records),
            tuple(r["target"] for r in landed), tuple(r["reason"] for r in landed))


def _out_args(out_root, root, home):
    """BRAINOUTCHIP1: ("--out-root", folder) when the injected out_root(root, home) accepts one, else ()."""
    if out_root is None:
        return ()
    try:
        got = out_root(root, home)
    except Exception:  # noqa: BLE001 - a broken getter only drops the flag
        return ()
    return ("--out-root", got) if type(got) is str and got else ()


def _needs_you(record, counts):
    """True when this call's record holds an "ok" propose line; never raises: a stop already found must stand."""
    try:
        return _facts(record, counts)[0]
    except Exception:  # noqa: BLE001 - this second read of the record can not turn a stop into runner_failed
        counts["record_unread"] += 1
        return False


class _DuplicateKey(ValueError):
    """A JSON object of the CLI's stdout names one key twice."""


def _no_dupes(pairs):
    """object_pairs_hook: the object as a dict; _DuplicateKey when a key is named twice (json keeps the last)."""
    made = dict(pairs)
    if len(made) != len(pairs):
        raise _DuplicateKey("duplicate key")
    return made


def record_path(config, session_id):
    """E1WIRE2RL: the file in which the CLI keeps the record of exactly this session, or None. Nothing is read here.

    The place is the one the CLI itself picks for the very env and working folder a brain run gets: <config folder>/
    projects/<working folder, every sign but a letter or digit as "-">/<session id>.jsonl."""
    if type(session_id) is not str or re.fullmatch(brain_port.SESSION_ID, session_id, re.ASCII) is None:
        return None
    try:
        command = brain_session.build(config)
        if getattr(command, "code", None) is not None:
            return None
        home = command.env.get("CLAUDE_CONFIG_DIR") or Path(command.env["USERPROFILE"], ".claude")
        folder = re.sub("[^A-Za-z0-9]", "-", str(command.cwd))
        if not Path(home).is_absolute() or len(folder) > 200:  # the CLI shortens a longer name in its own way
            return None
        return Path(home, "projects", folder, session_id + ".jsonl")
    except Exception:  # noqa: BLE001 - no known place: the record stays owed, nothing is touched
        return None


def _tell(wrote, session_id, ended):
    """E1WIRE2RLFIX: wrote(session id, ended). Before the start (ended False) only an exact True counts: the id is
    on disk. No listener at all is True, as before. Never raises."""
    if session_id is None or wrote is None:
        return True
    try:
        return wrote(session_id, ended) is True
    except Exception:  # noqa: BLE001 - a failed store is no store
        return False


def _tell_ids(wrote, held, raw, limit):
    """E1WIRE2RLFIX: hand wrote every other session id the CLI named in its own system and result events, as one
    whose run ended. True when it named none but held. Never raises; an id of another form is not passed on."""
    ids = []
    for line in raw[:limit].split(b"\n"):
        try:
            event = json.loads(line.decode("utf-8"), object_pairs_hook=_no_dupes)
        except (ValueError, RecursionError):  # no whole JSON line: a killed CLI's last one
            continue
        if type(event) is dict and event.get("type") in ("system", "result"):
            ids.append(event.get("session_id"))
    form = brain_port.SESSION_ID
    named = dict.fromkeys(x for x in ids if type(x) is str)  # an id of another type is no id (and may not hash)
    other = [x for x in named if x != held and re.fullmatch(form, x, re.ASCII)]
    for one in other:
        _tell(wrote, one, True)
    return not other


def _last_result(out, limit):
    """The last {"type": "result"} event of the stdout as a dict, or None. Only a line that is no JSON at all and an
    event of another type are passed over. Any other line met on the way (a doubled key, too deep, a huge number, no
    object with a type name) ends the search with None (PPBRAIN1): it may be the real last result, so no earlier one
    stands in."""
    if type(out) is not bytes or len(out) > limit:
        return None
    try:
        text = out.decode("utf-8")
    except UnicodeDecodeError:
        return None
    for line in reversed(text.split("\n")):  # not splitlines: U+2028 may sit unescaped inside a JSON string
        try:
            payload = json.loads(line, object_pairs_hook=_no_dupes)
        except json.JSONDecodeError:
            continue
        except (ValueError, RecursionError):  # _DuplicateKey too
            return None
        if not isinstance(payload, dict) or type(payload.get("type")) is not str:
            return None
        if payload["type"] == "result":
            return payload
    return None


def _result(out, limit):
    """The result text as UTF-8 bytes, or None. Mirrors the session's reply parser (brain_session.py:286-300)."""
    payload = _last_result(out, limit)
    if payload is None:
        return None
    result = payload.get("result")
    if payload.get("is_error") is not False or type(result) is not str:
        return None
    try:
        return result.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate from a \ud800 escape
        return None


def _writer(result, effort):
    """TGMODELLINE2: (model id, effort) of the run that gave this runner result, or (). The id is the CLI's own word
    in that run's stdout: the model of the last assistant event of the turn itself, else the one the init event
    names. The pick is no source: it is an alias. A line that may be an event but cannot be read ends it with ()."""
    out = result[4] if type(result) is tuple and len(result) >= 5 and result[0] == 0 else None
    if type(out) is not bytes:
        return ()
    first = last = None
    for line in out.split(b"\n"):  # already bounded by _result
        try:
            event = json.loads(line.decode("utf-8"), object_pairs_hook=_no_dupes)
        except json.JSONDecodeError:
            continue
        except (ValueError, RecursionError):  # _DuplicateKey too
            return ()
        if type(event) is not dict:
            continue
        if event.get("type") == "system" and event.get("subtype") == "init":
            first = event.get("model")
        elif event.get("type") == "assistant" and event.get("parent_tool_use_id") is None:
            message = event.get("message")
            last = message.get("model") if type(message) is dict else None
    model = first if last is None else last
    return (model, "" if effort is None else effort) if type(model) is str and model else ()


#: BRAINUSAGE1: the result event's usage keys, in brain_usage's (in, out, cache_w, cache_r) order.
#: Same names as the existing parsers: app.py:3820-3822, intent.py:913, connectors/claude_code.py:1935.
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def _usage(payload):
    """The four token counts of a _last_result payload (or None) as ints; a missing, non-int, bool or negative
    one is -1, never guessed."""
    usage = payload.get("usage") if payload is not None else None
    if not isinstance(usage, dict):
        usage = {}
    return tuple(v if type(v) is int and v >= 0 else -1 for v in (usage.get(k) for k in USAGE_KEYS))


def _diag(payload):
    """BRAINDIAG1: (sub, turns, err) of a _last_result payload (or None), as fixed words and an int only.
    sub: a known subtype, "other" for any other present value, "none" when there is no event or no subtype.
    err: "false" / "true" for is_error False / True, "other" for anything else, "none" when missing."""
    if payload is None:
        return "none", -1, "none"
    sub = payload.get("subtype")
    sub = "none" if sub is None else (sub if type(sub) is str and sub in brain_usage.SUBTYPES else "other")
    turns = payload.get("num_turns")
    turns = turns if type(turns) is int and 0 <= turns <= brain_usage.MAX_TURNS else -1
    err = payload.get("is_error", _MISSING)
    err = "none" if err is _MISSING else "false" if err is False else "true" if err is True else "other"
    return sub, turns, err


_clock = time.monotonic  # BRAINWARM1's timing clock; tests patch in a scripted one
TIMED_LINES = 1024  # arrival times kept per call; a later line has none (its event then counts as not seen)


DAYS = ("Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar")  # weekday() order; no locale


def _now():
    """CLOCK1's wall clock: local time with its UTC offset. Tests patch in a fixed one."""
    return datetime.datetime.now().astimezone()


def _time_line():
    """'[Yerel saat: DD.MM.YYYY HH:MM <day> UTC+HH:MM]\\n', or '' when the clock raises or gives no local time."""
    try:
        t = _now()
        seconds = int(t.utcoffset().total_seconds())  # naive or not a datetime: raises here
        hours, minutes = divmod(abs(seconds) // 60, 60)
        return (f"[Yerel saat: {t:%d.%m.%Y %H:%M} {DAYS[t.weekday()]} "
                f"UTC{'-' if seconds < 0 else '+'}{hours:02d}:{minutes:02d}]\n")
    except Exception:  # a broken clock never fails the turn
        return ""


class _Tap:
    """BRAINWARM1: proc.stdout as Windows' communicate reads it (one read() to EOF in its reader thread, then
    close()). Keeps every piece as it comes and notes each line's arrival on _clock; hands back the same bytes."""

    def __init__(self, stream, arrivals):
        self._stream, self._arrivals = stream, arrivals
        self.chunks = []  # what was read so far, also when communicate never returns it

    def read(self, *_):
        while True:
            chunk = self._stream.read1(65536)  # not readline: a last line without its newline must be kept too
            if chunk:
                self.chunks.append(chunk)
            lines = chunk.count(b"\n") if chunk else int(bool(self.chunks) and not self.chunks[-1].endswith(b"\n"))
            for _ in range(min(lines, TIMED_LINES - len(self._arrivals))):
                self._arrivals.append(_clock())
            if not chunk:
                return b"".join(self.chunks)

    def __getattr__(self, name):  # close, fileno, closed: the pipe itself
        return getattr(self._stream, name)


def _ms(start, at):
    """Whole ms from start to at, or -1 when either is not a finite number or at is before start."""
    try:
        value = round((at - start) * 1000)
    except (TypeError, ValueError, OverflowError):
        return -1
    return value if type(value) is int and value >= 0 else -1


def _timings(out, arrivals, t0, spawned, ended, limit):
    """BRAINWARM1: (spawn_ms, init_ms, tool_ms, first_out_ms, total_ms), ms from t0 (just before Popen).
    init: the first system/init event's line. tool: the same moment, only when that event lists the tool server
    as "connected" (the CLI reports its tool servers there; nothing later says so). first_out: the first
    assistant event's line. An event not seen, or a line with no arrival time, is -1, never guessed.
    A line with a doubled key is not an event: it is skipped like a broken one (PPBRAIN1)."""
    found = {}
    if type(out) is bytes and len(out) <= limit:
        for raw, at in zip(out.split(b"\n"), arrivals):  # the tap notes one time per b"\n" too
            try:
                event = json.loads(raw, object_pairs_hook=_no_dupes)
            except (ValueError, RecursionError):  # _DuplicateKey too: a doubled line is not an event
                continue
            if not isinstance(event, dict):
                continue
            if "init" not in found and event.get("type") == "system" and event.get("subtype") == "init":
                found["init"] = _ms(t0, at)
                servers = event.get("mcp_servers")
                if isinstance(servers, list) and any(
                        isinstance(s, dict) and s.get("name") == brain_session.TOOL_SERVER_NAME
                        and s.get("status") == "connected" for s in servers):
                    found["tool"] = found["init"]
            if "first_out" not in found and event.get("type") == "assistant":
                found["first_out"] = _ms(t0, at)
            if "init" in found and "first_out" in found:
                break
    return (_ms(t0, spawned), found.get("init", -1), found.get("tool", -1), found.get("first_out", -1),
            _ms(t0, ended))


def _stopped(record):
    """HONEYTOK1: True when the turn's tool record holds a security_stop row, or may have lost one; never raises."""
    try:
        got = brain_record.read(record)
        if type(got) is brain_record.Refused:  # a killed tool server leaves no end line, its rows still count
            if got.lost:
                return True
            got = list(got.rows)
        return isinstance(got, list) and any(type(r) is dict and r.get("reason") == "security_stop" for r in got)
    except Exception:  # noqa: BLE001 - an unreadable record is a stop (fail closed)
        return True


def _baited(hit, raw):
    """BRAINSTOPLATE1: True when the CLI's raw output holds the bait, or the check failed; counts nothing itself."""
    if hit is None or not raw:
        return False  # no check was handed in, or nothing was printed
    try:
        return hit(raw) is not False
    except Exception:  # noqa: BLE001 - a failed check is a stop (fail closed)
        return True


def build_port(config, service_root, *, clock=time.monotonic, limit_seconds=None,
               context_limit=CONTEXT_LIMIT_CHARS, attachments=None, out_root=None, bait=brain_honey.prepare,
               choice=None, warm=None, wrote=None):
    """A BrainPort over the brain CLI, or a brain_session.Refused; nothing runs until ask()."""
    made = adapter(config, service_root, attachments, out_root, choice, warm, wrote)
    if type(made) is brain_session.Refused:
        return made
    runner, argv_for, env = made
    honey = bait(str(config.root))  # HONEYTOK1: a fresh token per start; no bait, no brain (K130)
    if type(honey) is not brain_honey.Honey:
        return brain_session.Refused("bait_unavailable")
    runner.hit = honey.hit
    limit = config.timeout_seconds if limit_seconds is None else limit_seconds
    try:  # DORASCREEN2: the profile path for the port's Dora screen only; the runner env stays command.env
        command = brain_session.build(config)
        if type(command) is brain_session.BrainCommand and type(command.env) is dict:
            values = [v for k, v in dict.items(command.env) if type(k) is str and k == "USERPROFILE"]  # exact key only
            if len(values) == 1:
                env["USERPROFILE"] = values[0]
    except Exception:  # noqa: BLE001 - no profile, no exemption
        pass
    return brain_port.BrainPort(runner, argv_for, config.tool_server_command, env, clock, limit, context_limit,
                                stop=honey.trips)
