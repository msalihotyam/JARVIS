"""Parallel runner for the JARVIS test suite (stdlib only).

Runs the SAME tests as ``python -m unittest discover -s tests`` as several
``python -m unittest -v <names>`` processes and prints one combined summary.
The serial run stays the reference when a result is disputed.

* Discovery first, in its own process: every module's TestCase classes and
  their test ids, checked against the serial ``discover -s tests`` set (the
  same ids, the same number of times) before anything runs.
* Work units are modules; a module whose recorded duration is large is split
  at TestCase level into duration-balanced chunks (``scripts/test_durations.json``,
  ``--write-durations``), and a long class goes into them one test method at a
  time. A module with ``load_tests`` is never split.
* Units that drive a real QML window or launch the app (modules importing
  PySide6 / jarvis.ui, directly or through another test module) run over K UI
  processes (default ``min(4, cpu_count // 3)``, at least 1); the rest over N
  workers (default ``min(cpu_count - 1, 6)``); longest first. Every process
  has its own TEMP / TMP / TMPDIR and, being a process, its own QApplication.
  ``tests/__init__.py`` (the live-database guard) is imported by every
  ``tests.*`` module, so the guard holds in every process.
* Exit code 0 only when every unit passed AND the union of dispatched test ids
  equals the discovered set exactly AND every process ran exactly the tests it
  was given (its ``Ran N`` count and every id in its ``-v`` output). A failure
  that is ONLY on the load-sensitive list in JARVIS_ACTIVE_STATE.md is rerun
  alone once; if all of those pass, the run counts as green and both results
  are printed (rule D).
* CI: ``--shard I/N`` runs shard I of a deterministic plan (the recorded
  durations, longest first onto the least-loaded shard; units without a
  recorded duration last, each onto the least-loaded shard) and ``--report``
  writes what it dispatched and ran (with every test's seconds);
  ``--aggregate DIR --shards N`` checks all the shard reports against a fresh
  discovery and the same plan and prints one combined summary, and with
  ``--write-durations`` records CI's own seconds for the next plan. It prints
  every skip with its reason and fails on any skip not on ``ALLOWED_SKIPS``
  (a local run also accepts ``LOCAL_ALLOWED_SKIPS``; CI never does).
  XFAIL1: an expected failure or an unexpected success counts as a skip that is not on it.
* CONVUI: the UI units of one run at a time on this machine (Salih 2026-10-12,
  "arayuz testleri sirayla"). TESTLOCK: a run's non-UI units go first, without
  the lock; its UI processes ask for ``build/locks/ui.json`` of the main checkout
  only once no non-UI unit is left to start, and the lock is freed as soon as its
  last UI unit ends (or on an error). A waiter prints who holds it and for how
  long. A full suite holding the A1 suite lock
  (``build/locks/suite.json``) of another session counts as holding it; a holder
  whose pid is gone is taken over. No lock under CI (the ``CI`` variable) or with
  ``--no-ui-lock``.
* CONVAUTO: the default worker counts also shrink with free physical memory
  (``WORKER_MEM_GB`` per process, never below 1; ``--workers`` / ``--ui-workers``
  still win), and every run on this machine shares one budget of worker processes
  (``POOL_TOKENS``, or ``test_pool_tokens`` in ``build/conveyor/pace.json``):
  ``build/locks/pool.json`` holds each run's tokens by pid. A run takes up to what
  it would start before its first worker (fewer when that is what is free, waiting
  in the foreground while none is; TESTLOCK: never more than ceil(budget / active
  runs), so one big run cannot starve the others), gives a token back as each of its
  workers runs out of units (the last one at its end), and the tokens of a pid that is gone are reclaimed.
  No pool under CI.
* TRAINPOOL1: a train run (``is_train``: its folder is an ``int-train*`` git worktree) stands first in the pool
  line and in the UI lock line and may take every free token; the other runs leave the last ``RESERVE`` tokens
  of the budget alone. Nothing is taken away from a run that holds it.
* TESTSPEED1: when memory or the pool cuts the process count, UI processes are
  filled first (up to the UI default, one plain worker kept when there is room),
  since a UI process also takes the plain units and only it may take UI units;
  the UI set's tail then spreads over more processes instead of setting the
  run's critical path. ``--ui-split share`` restores the old cut (UI share kept).
  Not under CI.
* UILOCKLOG1: a run's last act is one JSON line in ``build/locks/waits.jsonl`` (``log_waits``): how long it
  waited for the UI lock and the pool tokens and how long it held the lock. Only measured: nothing reads it
  here, and a line that cannot be written changes nothing. No line under CI.
* UILOCKYIELD1: the UI lock is shared in pieces, still one run at a time. Between two UI units, with none of its
  own running, the holder gives it back and joins the line again when a run of better prio (a train) waits, or
  when it has held it for ``UI_SHARE_S`` and anyone waits. It keeps its results and its processes and goes on with
  the units that are left. ``waits.jsonl`` sums the pieces and counts the yields (``ui_yields``).
  UILOCKYIELD1FIX: only a waiter that may take it counts: a live ``suite.json`` refuses every run of another session.
* UILOCKBEAT1: a run that hangs blocks nobody, although its process lives. Each poll renews a waiter's time in the
  line, and a waiter silent for ``UI_WAITER_S`` is dropped (it joins at the end when it asks again). The holder's
  heartbeat is renewed when a UI unit starts and ends; after ``UI_HOLDER_S`` without one it holds no more. Nothing
  is killed. Records of older code carry neither sign and are judged by their process alone.
* CIPROG1: a unit does not see codex or claude: every PATH directory that holds one of them is taken out of its
  environment, because CI has neither and a test that needs one is to be red here too. A directory that also holds
  python, git or node stays. One line of the output names them. ``--with-programs`` keeps all (a manual run only).

    python scripts/test_parallel.py [--workers N] [--ui-workers K] [--ui-split first|share] [--durations N] [--no-rerun]
                                    [--python PATH] [--shard I/N] [--report PATH] [--no-ui-lock]
                                    [--require-durations] [--write-durations PATH] [--with-programs] [modules ...]
    python scripts/test_parallel.py --aggregate DIR --shards N [--durations N] [--write-durations PATH]
"""

from __future__ import annotations

import argparse
import ast
import collections
import concurrent.futures as futures
import contextlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes
else:
    import fcntl

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
STATE = ROOT / "JARVIS_ACTIVE_STATE.md"
DURATIONS = Path(__file__).resolve().with_name("test_durations.json")
DURATIONS_D = DURATIONS.with_name("test_durations.d")  # DURD1: per-slice records, scripts/test_durations.d/<SLICEID>.json

#: A module recorded above this many seconds is split into chunks of about this size.
CHUNK_SECONDS = 60.0
#: THIZ: a class recorded above this many seconds goes into those chunks one test method at a time.
SPLIT_CLASS_SECONDS = CHUNK_SECONDS / 4

_UI_MARKERS = re.compile(r"^\s*(?:from|import)\s+(?:PySide6|jarvis\.ui)\b", re.MULTILINE)
_TEST_IMPORT = re.compile(r"^\s*(?:from|import)\s+tests\.(test_\w+)", re.MULTILINE)
_RAN = re.compile(r"^Ran (\d+) tests? in ([\d.]+)s", re.MULTILINE)
_PLAIN_OK = re.compile(r"^Ran 1 test in [\d.]+s\n\nOK\s*\Z", re.MULTILINE)
_COUNTS = re.compile(r"^(?:OK|FAILED)(?: \(([^)]*)\))?\s*$", re.MULTILINE)
_FAILED_TEST = re.compile(r"^(?:FAIL|ERROR): (\S+) \(([\w.]+)\)", re.MULTILINE)
_DURATION = re.compile(r"^\s*(\d+\.\d+)s\s+(\S.*)$", re.MULTILINE)
_SEEN = re.compile(r"\b(\w+) \((tests\.[\w.]+)\)")
_SKIPPED = re.compile(r" \.\.\. skipped (.*)$", re.MULTILINE)
#: PK3CI1: a skip of a class or module hook, or of a whole module at import (unittest.loader.ModuleSkipped): it
#: names no test. unittest writes the name and the outcome together, so a docstring that names a hook is none.
_HOOK_SKIPPED = re.compile(r"\b(?:(?:setUp|tearDown)(?:Class|Module) \(([\w.<>]+)\)"
                           r"|[\w.]+ \((unittest\.loader\.ModuleSkipped\.[\w.]+)\)) \.\.\. skipped ")

#: V2.1 C-5: the only skips CI's aggregate accepts, test id -> the reason it must skip with
#: (a skipped schema-10 rollback proof must never pass as green). Any other skip fails it.
ALLOWED_SKIPS = {
    "tests.test_local_file_write.ContainmentTests.test_the_posix_parent_walk_is_no_follow_at_every_step":
        "no directory-handle traversal",
    "tests.test_ui.LocalizationTests.test_turkish_catalog_covers_every_marked_string":
        "the PySide6 Linguist tools are not installed",
    # CI's windows-latest runner has no gws; locally these run against the installed CLI.
    "tests.test_gmail_minimum.LiveProbeTests.test_the_installed_cli_can_read_a_held_credential_but_not_remove_it":
        "the Google Workspace CLI is not installed here",
    "tests.test_gmail_minimum.LiveProbeTests.test_the_installed_cli_refuses_an_empty_dedicated_directory":
        "the Google Workspace CLI is not installed here",
    "tests.test_gmail_minimum.LiveProbeTests.test_the_installed_cli_rehearses_both_writes_as_bodiless_multipart_uploads":
        "the Google Workspace CLI is not installed here",
    # Gate 6G C-5: tool- or font-dependent skips the windows-latest image may hit (allowed when unsure).
    "tests.test_dffont.FaceTests.test_freetype_gets_the_variable_face_not_the_static_fallback":
        "Windows 11 Segoe UI Variable",
    "tests.test_dffont.FaceTests.test_directwrite_keeps_its_own_family":
        "Windows 11 Segoe UI Variable",
    "tests.test_trusted_exec.ChromeTrustTests.test_the_real_system_chrome_resolves_when_installed":
        "Google Chrome is not installed for this machine",
    "tests.test_trusted_exec.SpawnShapeTests.test_the_connector_and_the_intent_adapter_both_spawn_an_absolute_path":
        "the Claude CLI is not installed on this machine",
    "tests.test_trusted_exec.LegitimateAvailabilityTests.test_an_installed_tool_on_the_real_path_still_resolves":
        "no trusted CLI is installed on this machine",
    "tests.test_trusted_exec.LegitimateAvailabilityTests.test_a_real_resolution_survives_a_spawn_shaped_revalidation":
        "no trusted CLI is installed on this machine",
}

#: CIOFFICE1: accepted only in a run on this machine, whose Python has no python-docx and python-pptx. CI
#: installs both, so there each of these is red like any other skip.
LOCAL_ALLOWED_SKIPS = {
    "tests.test_office_real.WordTests.test_word_round_trip_with_the_real_library":
        "NOT PROVEN: python-docx is not installed in this Python; the real-library checks did not run",
    "tests.test_office_real.PowerPointTests.test_powerpoint_round_trip_with_the_real_library":
        "NOT PROVEN: python-pptx is not installed in this Python; the real-library checks did not run",
}


def discover(selected: list[str]) -> list[str]:
    names = sorted(p.stem for p in TESTS.glob("test_*.py"))
    if selected:
        wanted = {s.removeprefix("tests.") for s in selected}
        names = [n for n in names if n in wanted]
    return names


def ui_modules(names: list[str]) -> set[str]:
    """Modules that import PySide6 / jarvis.ui, directly or via another test module."""
    every = sorted(p.stem for p in TESTS.glob("test_*.py"))
    source = {n: (TESTS / f"{n}.py").read_text(encoding="utf-8", errors="replace") for n in every}
    ui = {n for n, text in source.items() if _UI_MARKERS.search(text)}
    changed = True
    while changed:
        changed = False
        for n, text in source.items():
            if n not in ui and any(m in ui for m in _TEST_IMPORT.findall(text)):
                ui.add(n)
                changed = True
    return ui & set(names)


STATE_CAP = 1 << 20   # the state file is ~6 KB; anything this big is not the file we expect


# an item line in any Markdown form (indented, quoted, other bullet): each one counts, only column 0 "- " is parsed
_ITEM_LINE = re.compile(r"[\s>]*(?:[-*+]|\d+[.)])\s+Load-sensitive list")
# a line that ends the item's plain text although Markdown may keep it inside the item
_ITEM_BREAK = re.compile(r"\s*(?:[-*+](?:\s|$)|\d+[.)](?:\s|$)|#{1,6}(?:\s|$)|[>|]|([-=*_~`])\1\1)")
# "``" and "<!--" (what follows may be no text), a code span with no or one balanced pair, a single bracket or "`"
_ITEM_MARK = re.compile(r"``+|<!--|`[^`()]*(?:\([^`()]*\)[^`()]*)?`(?!`)|\\?[()`]")
# a class or def of a test file; the indent stays on its own line, or a run of blank lines costs quadratic time
_DEFINITION = re.compile(r"^[ \t]*(class|def) (\w+)", re.MULTILINE)


def _load_sensitive_item(text: str) -> tuple[str, bool]:
    """The file's only "Load-sensitive list" item on one line; ValueError with the line numbers when there is
    not exactly one item line. What stands around it (fence, comment, HTML) is not read. It ends at the next
    bullet or heading, or at a paragraph that is not indented. True: it was cut earlier, at a line that may
    or may not belong to it (kept behind a mark, so that it can be named)."""
    lines = re.split(r"\r\n?|\n", text)
    found = [number for number, line in enumerate(lines, 1) if _ITEM_LINE.match(line)]
    if len(found) != 1 or not lines[found[0] - 1].startswith("- Load-sensitive list"):
        raise ValueError(f"item lines: {', '.join(map(str, found)) or 'none'}; needs exactly one, at column 0")
    item, blank = [lines[found[0] - 1]], False
    for line in lines[found[0]:]:
        if re.match(r"(?:-|#{1,6})(?:\s|$)", line):
            break
        elif not line.strip():
            blank = True
        elif blank and not line[0].isspace():
            break
        elif blank or _ITEM_BREAK.match(line):
            return re.sub(r"\s+", " ", " ".join([*item, "\xb6", line])), True
        else:
            item.append(line)
    return re.sub(r"\s+", " ", " ".join(item)), False


def _mark_reasons(item: str, unclear: bool) -> tuple[str, bool, bool]:
    """``item`` with each closed (possibly nested) bracket as one NUL mark; an unclosed one stays text. Then:
    is it unclear where a reason ends, and is there a ")" that closes nothing."""
    out, kept, depth, code, extra = [], 0, 0, False, False
    for m in _ITEM_MARK.finditer(item):
        mark = m[0]
        if mark == "`":
            code = not code
        elif mark[-1] not in "()":   # a balanced span changes nothing; the other marks may hide a bracket
            unclear = unclear or mark[0] != "`" or mark[1] == "`"
        else:
            unclear = unclear or code or mark[0] == "\\"
            if mark[-1] == "(":
                if not depth:
                    out.append(item[kept:m.start()])
                    kept = m.start()
                depth += 1
            elif depth:
                depth -= 1
                if not depth:
                    out.append("\0")
                    kept = m.end()
            else:
                extra = True
    return "".join([*out, item[kept:]]), unclear or extra, extra


def load_sensitive() -> set[str]:
    """Entries the orchestrator listed as load-sensitive: ``module`` (every test in it),
    ``module.Class`` or ``module.Class.test_name``. Only the "Load-sensitive list" item of the state
    file counts (none, or a second item line anywhere: no ids and a WARNING), and in it only the exact id
    each entry starts with, never an id in reason text; the first text that is no entry ends the list and
    is named on stderr. When it is unclear where a reason ends (a ")" that closes nothing, a bracket in a
    code span, an item cut at a doubtful line), no id after the item's first closed bracket
    counts. An entry that names no test under tests/ is kept but printed as a WARNING line."""
    try:
        size = STATE.stat().st_size if os.path.isfile(STATE) else 0   # no file: open() words that in ASCII
        if size > STATE_CAP:   # refused before a single byte is read
            raise ValueError(f"{size} bytes, over {STATE_CAP}")
        with STATE.open("rb") as f:
            raw = f.read(STATE_CAP + 1)
        if len(raw) > STATE_CAP:   # grew between stat and read
            raise ValueError(f"over {STATE_CAP} bytes")
        if b"\0" in raw:   # no text file, and NUL is the mark of a closed bracket below
            raise ValueError("holds a NUL byte")
        text = raw.decode("utf-8-sig")   # a BOM must not hide an item on line 1 from the count
    except (OSError, ValueError) as exc:   # UnicodeDecodeError is a ValueError
        print(f"WARNING: load-sensitive list: {STATE} not readable ({exc}); 0 ids", flush=True)
        return set()
    try:
        item = _load_sensitive_item(text)
    except ValueError as exc:
        print(f"WARNING: load-sensitive list: {STATE} {exc}; 0 ids", flush=True)
        return set()
    flat, unclear, extra = _mark_reasons(*item)
    # left to right: exact id, reason mark, then "," or "and" before the next id. Any other text ends the
    # list for good, so an id after it never counts, whatever separator stands before that id
    # a name that a line end may have cut is no id: a bare one with "." and more text behind it ("test_ui. A.test_x"),
    # any one followed by ".name" or by ". name.name"
    entry = re.compile(r"(`)?(test_\w+(?:\.\w+){0,2})(?(1)`|(?! ?\. ?[^ ]))(?: ?\0)*(?! ?\0| ?::| ?\.(?:\w| \w+\.\w))"
                       r"(?=[ ,]|[.;:](?: |$)|$|(?<=\0)[)`]) ?")
    separator = re.compile(r"(?:, ?and(?= |$)|,|and(?= |$)) ?")
    module_end = re.compile(r"[.;](?: |$)|$")
    header = re.match(r"- Load-sensitive list[ \0]*: ?", flat)
    ids, at = set(), header.end() if header else 0
    joined, rest = [], at   # modules before a bare "and": entries only if an entry follows; rest: first unused text
    limit = flat.find("\0") if unclear and "\0" in flat else len(flat)   # the header's own bracket counts as well
    while at <= limit and (m := entry.match(flat, at)):
        sep = separator.match(flat, m.end())
        module = "." not in m[2]
        if module and not sep and not module_end.match(flat, m.end()):
            break   # "`test_ui` ids rerun too" is prose about a module, not the module's entry
        joined.append(m[2])
        at = sep.end() if sep else m.end()
        if not (module and sep and sep[0].startswith("and")):
            ids.update(joined)
            joined, rest = [], at
        if not sep:
            break
    ignored = flat[rest:].replace("\0", "(...)").strip(" .")
    if ignored or unclear:   # an unclear bracket may have swallowed entries: never silent
        why = ' (the item holds an extra ")")' if extra else " (unclear where a reason ends)" if unclear else ""
        print(f"WARNING: load-sensitive list: no exact id, ignored from here on: {ignored[:200]!r}{why}",
              file=sys.stderr, flush=True)
    print(f"{'' if ids else 'WARNING: '}load-sensitive list: {len(ids)} ids from {STATE}", flush=True)
    modules: dict[str, set[tuple[str, str]] | OSError | None] = {}
    for test_id in sorted(ids):
        if _names_a_test(test_id, modules) is False:
            print(f"WARNING: load-sensitive entry matches no test: {test_id}", flush=True)
    return ids


def _names_a_test(entry: str, modules: dict[str, set[tuple[str, str]] | OSError | None]) -> bool | None:
    """None: the module file could not be read, so the entry is not validated (warned here). ``modules`` keeps
    what each file defines (None: no such file), so a file is read once however many entries name it."""
    module, *rest = entry.split(".")
    if module not in modules:
        path = TESTS / f"{module}.py"
        try:   # is_file() itself can raise (name too long); the file can vanish or be locked after it
            modules[module] = set(_DEFINITION.findall(path.read_text(
                encoding="utf-8", errors="replace"))) if path.is_file() else None
        except OSError as exc:
            modules[module] = exc
    defined = modules[module]
    if isinstance(defined, OSError):
        print(f"WARNING: load-sensitive entry not validated: {entry} ({defined})", flush=True)
        return None
    return defined is not None and set(zip(("class", "def"), rest)) <= defined


def _listed(allowed: set[str], module: str, key: str) -> bool:
    """``key`` is ``Class.test_name``: a module, class or test entry excuses it."""
    return bool({module, f"{module}.{key.split('.')[0]}", f"{module}.{key}"} & allowed)


# -- discovery (in its own process) ---------------------------------------------

def _discover_child(modules: list[str], serial: bool) -> dict:
    """``{module: {"split": bool, "classes": {attr: [ids]}}}`` as each worker loads it, and the
    serial ``discover -s tests`` id multiset when ``serial``. Runs in a child process."""
    import importlib
    import unittest

    sys.path.insert(0, str(ROOT))
    os.chdir(ROOT)
    loader = unittest.TestLoader()
    out: dict = {"modules": {}, "errors": []}

    def ids(suite) -> list[str]:
        found = []
        for item in suite:
            found.extend(ids(item) if isinstance(item, unittest.TestSuite) else [item.id()])
        return found

    for name in modules:
        try:
            module = importlib.import_module(f"tests.{name}")
        except Exception as exc:  # noqa: BLE001 - reported, the run is red
            out["errors"].append(f"tests.{name}: {type(exc).__name__}: {exc}")
            continue
        if hasattr(module, "load_tests"):
            out["modules"][name] = {"split": False, "classes": {"": ids(loader.loadTestsFromModule(module))}}
            continue
        classes = {}
        for attr in dir(module):                     # the loader's own order and filter
            obj = getattr(module, attr)
            if isinstance(obj, type) and issubclass(obj, unittest.TestCase):
                found = ids(loader.loadTestsFromTestCase(obj))
                if found:
                    classes[attr] = found
        out["modules"][name] = {"split": True, "classes": classes}
    out["errors"].extend(str(e) for e in loader.errors)
    if serial:
        reference = unittest.TestLoader().discover("tests")
        out["serial"] = [i if i.startswith("tests.") else "tests." + i for i in ids(reference)]
    return out


# -- the workers' console and lifetime (CONWIN1) --------------------------------------

def console_python(exe: str = sys.executable) -> str:
    """The python.exe beside a GUI Python (pythonw.exe or a renamed copy, as the conveyor's): CREATE_NO_WINDOW does
    nothing for a GUI Python, so every git its tests start would open a window. No such file: exe itself."""
    twin = Path(exe).with_name("python.exe")
    return str(twin) if os.name == "nt" and twin.is_file() else exe


def child_flags() -> int:
    """creationflags of every program the runner starts. A runner without a console gives each one a
    hidden console, which its own children inherit; otherwise Windows opens a window per start. A runner
    with a console shares it as before. (GetConsoleWindow is no test: a hidden console has no window.)"""
    if os.name != "nt" or ctypes.WinDLL("kernel32").GetConsoleProcessList((wintypes.DWORD * 1)(), 1):
        return 0
    return subprocess.CREATE_NO_WINDOW


def end_children_with_runner(kernel32=None) -> int | None:
    """Put this process in a job that ends with it, so no worker outlives a killed runner. Returns the job
    handle: it is never closed, Windows closes it when this process ends. Only for a runner that is its
    own process, never for main() called inside another one."""
    if os.name != "nt":
        return None
    k = kernel32 or ctypes.WinDLL("kernel32")
    k.CreateJobObjectW.restype = k.GetCurrentProcess.restype = ctypes.c_void_p
    k.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    job = k.CreateJobObjectW(None, None)
    info = ctypes.create_string_buffer(144)  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, 64 bit
    info[16:20] = (0x2000).to_bytes(4, "little")  # KILL_ON_JOB_CLOSE
    if not (job and k.SetInformationJobObject(job, 9, info, 144)
            and k.AssignProcessToJobObject(job, k.GetCurrentProcess())):
        print("warning: no job object, a killed run may leave its workers behind", file=sys.stderr, flush=True)
        return None
    return job


def discover_tests(python: str, modules: list[str], serial: bool) -> dict:
    command = [python, str(Path(__file__).resolve()), "--_discover-child", "--_serial" if serial else "--_no-serial", *modules]
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    base = Path(tempfile.mkdtemp(prefix="jarvis-test-discover-"))
    for key in ("TEMP", "TMP", "TMPDIR"):
        env[key] = str(base)
    try:
        done = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              creationflags=child_flags())
    finally:
        shutil.rmtree(base, ignore_errors=True)
    marker = done.stdout.rfind("\n@@DISCOVERY@@")
    if done.returncode != 0 or marker < 0:
        raise SystemExit(f"discovery failed (exit {done.returncode}):\n{done.stdout[-3000:]}{done.stderr[-3000:]}")
    return json.loads(done.stdout[marker + len("\n@@DISCOVERY@@"):])


# -- units and the plan -------------------------------------------------------------

class Unit:
    """One ``python -m unittest`` name list run as one process: a whole module or a chunk of its classes."""

    def __init__(self, module: str, attrs: list[str], ids: list[str], seconds: float | None, ui: bool):
        self.module, self.attrs, self.ids, self.seconds, self.ui = module, attrs, ids, seconds, ui

    @property
    def names(self) -> list[str]:
        return [f"tests.{self.module}"] if self.attrs == [""] else [f"tests.{self.module}.{a}" for a in self.attrs]

    @property
    def label(self) -> str:
        return self.names[0] if len(self.names) == 1 else f"tests.{self.module}[{self.attrs[0]}..{self.attrs[-1]}]"

    @property
    def weight(self) -> float:
        return self.seconds if self.seconds is not None else 0.0


def load_durations(path: Path | None = None, key: str = "classes") -> dict[str, float]:
    """The main file's ``key`` map united with every per-slice ``DURATIONS_D/*.json`` (DURD1), by
    file name: the main file wins a duplicate key; between two .d files the first wins (WARN
    line). A malformed .d file exits naming it (fail closed); a missing directory is no records."""
    try:
        merged = {k: float(v) for k, v in json.loads((path or DURATIONS).read_text(encoding="utf-8")).get(key, {}).items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        merged = {}
    main_keys, owner = set(merged), {}
    for file in sorted(DURATIONS_D.glob("*.json"), key=lambda p: p.name):
        for k, v in _read_slice_durations(file)[key].items():
            if k in main_keys:
                continue
            if k in owner:
                print(f"WARN: duration record {k} in {file.name} ignored, {owner[k]} has it", flush=True)
                continue
            owner[k], merged[k] = file.name, v
    return merged


def _read_slice_durations(file: Path) -> dict[str, dict[str, float]]:
    """One scripts/test_durations.d file, both maps validated, or SystemExit naming the file."""
    def bad(why: str) -> SystemExit:
        return SystemExit(f"malformed duration record file {file}: {why}")
    try:
        data = json.loads(file.read_text(encoding="utf-8-sig"))  # utf-8-sig: PowerShell 5.1 writes a BOM
    except (OSError, ValueError) as exc:
        raise bad(str(exc)) from None
    if not isinstance(data, dict):
        raise bad("top level is not an object")
    maps = {}
    for name in ("classes", "tests"):
        records = data.get(name, {})
        if not isinstance(records, dict):
            raise bad(f'"{name}" is not an object')
        for k, v in records.items():
            try:  # float(): a huge JSON int overflows here, not later without the file name
                ok = not isinstance(v, bool) and isinstance(v, (int, float)) and 0 <= float(v) < float("inf")
            except OverflowError:
                ok = False
            if not ok:
                raise bad(f'"{name}" {k}: {str(v)[:40]} is not a non-negative number of seconds')
        maps[name] = {k: float(v) for k, v in records.items()}
    return maps


def build_units(discovery: dict, ui: set[str], durations: dict[str, float], tests: dict[str, float] | None = None) -> list[Unit]:
    """Whole modules, except a module recorded above CHUNK_SECONDS: its classes in chunks of
    about CHUNK_SECONDS each, longest first onto the least-loaded chunk. A class recorded above
    SPLIT_CLASS_SECONDS goes into the chunks one test method at a time (THIZ: its seconds from
    ``tests``, the recorded per-test seconds, else an equal share), so one long class is no
    longer one long unit. A unit's seconds are the sum of its parts' recorded seconds; a class
    without a record counts as the module's median class (TESTINFRA); None only when no class of
    the module has a record."""
    tests = tests or {}
    units = []
    for module, info in sorted(discovery["modules"].items()):
        per: dict[str, float | None] = {}
        for attr, ids in info["classes"].items():
            known = [durations.get(c) for c in sorted({t.rsplit(".", 1)[0] for t in ids})]
            per[attr] = None if any(k is None for k in known) else sum(known)
        recorded = [v for v in per.values() if v is not None]
        if recorded:
            per = {a: statistics.median(recorded) if v is None else v for a, v in per.items()}
        total = None if any(v is None for v in per.values()) else sum(per.values())
        if not info["split"] or total is None or total <= CHUNK_SECONDS or len(per) == 1 and len(next(iter(info["classes"].values()))) == 1:
            ids = [t for attr_ids in info["classes"].values() for t in attr_ids]
            units.append(Unit(module, [""], ids, total, module in ui))
            continue
        members = {attr: info["classes"][attr] for attr in per}
        for attr, seconds in list(per.items()):
            ids = info["classes"][attr]
            if seconds > SPLIT_CLASS_SECONDS and len(ids) > 1:
                del per[attr], members[attr]
                for test in ids:
                    part = f"{attr}.{test.rsplit('.', 1)[1]}"
                    per[part], members[part] = tests.get(test, seconds / len(ids)), [test]
        pieces = max(2, round(total / CHUNK_SECONDS))
        bins: list[list[str]] = [[] for _ in range(pieces)]
        loads = [0.0] * pieces
        for attr in sorted(per, key=lambda a: (-per[a], a)):          # longest first onto the least-loaded chunk
            at = loads.index(min(loads))
            bins[at].append(attr)
            loads[at] += per[attr]
        for chunk, load in zip(bins, loads):
            if chunk:
                chunk.sort()
                ids = [t for attr in chunk for t in members[attr]]
                units.append(Unit(module, chunk, ids, load, module in ui))
    return units


def missing_records_message(units: list[Unit]) -> str:
    """TESTFIX1: the plan's failure text when a module has no duration record, else "". Such a
    module is one unknown unit on the flat timeout floor, the class that timed out INT100. A
    recorded 0 is a record (a module skipped on windows-latest): only None counts."""
    missing = sorted({u.module for u in units if u.seconds is None})
    if not missing:
        return ""
    return ("no duration record for these test modules, add it to scripts/test_durations.json "
            "or scripts/test_durations.d/<SLICEID>.json "
            "(without one a module runs as a single unit on the flat 600 s timeout):\n  " + "\n  ".join(missing))


def shard_plan(units: list[Unit], shards: int) -> list[list[Unit]]:
    """Deterministic. UI units and the others are balanced separately (a shard runs them side
    by side): recorded units longest first (ties by name) onto the shard least loaded with that
    kind (ties: the lowest index); then the units without a record, by name, onto the least-loaded
    shard overall."""
    plan: list[list[Unit]] = [[] for _ in range(shards)]
    loads = {kind: [0.0] * shards for kind in (True, False)}
    for kind in (True, False):
        for unit in sorted((u for u in units if u.seconds is not None and u.ui is kind), key=lambda u: (-u.seconds, u.label)):
            at = loads[kind].index(min(loads[kind]))
            plan[at].append(unit)
            loads[kind][at] += unit.seconds
    for unit in sorted((u for u in units if u.seconds is None), key=lambda u: u.label):
        total = [loads[True][i] + loads[False][i] for i in range(shards)]
        at = total.index(min(total))
        plan[at].append(unit)
        loads[unit.ui][at] += CHUNK_SECONDS / 4
    return plan


def discovered_ids(discovery: dict) -> collections.Counter:
    return collections.Counter(t for info in discovery["modules"].values() for ids in info["classes"].values() for t in ids)


# -- running ------------------------------------------------------------------------

_PRINT_LOCK = threading.Lock()


def _say(line: str) -> None:
    """PARPRINT1: one whole line from a worker thread: print() writes the text and its line end apart, so
    another worker's line could land between them."""
    with _PRINT_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


class Result:
    timed_out = False
    unread = False  # XFAIL1FIX: its record is there but is not one
    unrecorded = False  # XFAIL1FIX3: it left no record (killed, or the recorder crashed)

    def __init__(self, unit, command, returncode, output, wall, record=None):
        self.unit, self.command, self.returncode, self.output, self.wall = unit, command, returncode, output, wall
        self.label = unit.label if unit is not None else "rerun"
        ran = _RAN.search(output)
        self.ran = int(ran.group(1)) if ran else 0
        counts = {}
        tail = _COUNTS.findall(output)
        for part in (tail[-1] if tail else "").split(","):
            if "=" in part:
                key, value = part.strip().split("=", 1)
                counts[key] = int(value)
        self.failures, self.errors, self.skipped = (counts.get(k, 0) for k in ("failures", "errors", "skipped"))
        self.skipped += counts.get("expected failures", 0) + counts.get("unexpected successes", 0)  # XFAIL1: gated as skips
        self.parsed = bool(ran) and bool(tail)
        self.skips = _skips(output)
        if record is not None:  # XFAIL1FIX: what unittest itself recorded; the text above can be a test's own
            self.skipped, self.skips = len(record), record
        # ("Class.test_name", "module") for every FAIL / ERROR line.
        self.failed = [(".".join(path.split(".")[-2:]), path.split(".")[-3] if path.count(".") >= 2 else "")
                       for path in (m.group(2) for m in _FAILED_TEST.finditer(output))]
        seen = {m.group(2) for m in _SEEN.finditer(output) if m.group(2).endswith("." + m.group(1))}
        # Exactly what it was given: the count, and every id it was given in its -v output.
        self.missing = sorted(set(unit.ids) - seen) if unit is not None else []
        self.accounted = unit is None or (self.parsed and self.ran == len(unit.ids) and not self.missing)

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and self.parsed and not self.failures and not self.errors and self.accounted and not (self.timed_out or self.unread)


def _skips(output: str) -> list[list[str]]:
    """[test id, reason] for every ``... skipped 'reason'`` line of a -v run; the id is the last
    one named before it (a test with a docstring prints it on the line before); PK3CI1: a skip raised in
    a class or module hook, or at import, is that class's or module's, as in the record. XFAIL1FIX: only
    for a run without a record (_read_record); an expected failure or an unexpected success is then
    counted but not named, and _gate_skips refuses that."""
    seen = [(m.start(), m.group(2)) for m in _SEEN.finditer(output) if m.group(2).endswith("." + m.group(1))]
    seen = sorted(seen + [(m.start(), m.group(1) or m.group(2)) for m in _HOOK_SKIPPED.finditer(output)])
    skips = []
    for match in _SKIPPED.finditer(output):
        named = [test for at, test in seen if at < match.start()]
        try:
            reason = ast.literal_eval(match.group(1).strip())
        except Exception:  # noqa: BLE001 - any odd text is kept as it is, never ends the run
            reason = match.group(1).strip()
        skips.append([named[-1] if named else "?", str(reason)])
    return skips


#: CONVUI: the byte locked while a lock file is read and changed (past any record, so readers never block).
_CAS_OFFSET = 1 << 20
#: A1: a suite lock heartbeat older than this, or further ahead than _FUTURE_SKEW, is stale.
_SUITE_STALE = 45 * 60
_FUTURE_SKEW = 5 * 60
_SUITE_FIELDS = ("lane", "session", "started_at", "command", "heartbeat")
#: A longer suite.json is garbage: another process writes it, so it is read only up to here.
_SUITE_BYTES = 1 << 16


def lock_dir() -> Path:
    """``build/locks`` of the main checkout, shared by every worktree's runs (A1)."""
    try:
        done = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=ROOT,
                              capture_output=True, text=True, encoding="utf-8", creationflags=child_flags())
        common = done.stdout.strip() if done.returncode == 0 else ""
    except OSError:
        common = ""
    return (Path(common).parent if common else ROOT) / "build" / "locks"


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    # os.kill(pid, 0) would END the process on Windows: ask for its exit code instead.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5  # access denied: it exists
    try:
        code = wintypes.DWORD()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _created(pid: int) -> int | None:
    """The process's creation time (Windows FILETIME), so a reused pid is not mistaken for the holder;
    None where it cannot be read."""
    # ponytail: Windows only (the lanes' platform); elsewhere a reused pid still counts as the holder.
    if os.name != "nt" or pid <= 0:
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime
    finally:
        kernel32.CloseHandle(handle)


def _same_process(pid: int, created) -> bool:
    """Alive and, when its creation time was recorded, still the process that recorded it."""
    if not pid_alive(pid):
        return False
    now = _created(pid)
    return created is None or now is None or created == now


def _cas(path: Path, change):
    """``change(text) -> (result, new_text | None)`` on the lock file, one run at a time (empty file = free)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
    try:
        while True:
            os.lseek(fd, _CAS_OFFSET, os.SEEK_SET)
            try:
                if os.name == "nt":
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, _CAS_OFFSET)
                break
            except OSError:
                time.sleep(0.05)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            old = os.read(fd, 1 << 16)
            result, new = change(old.decode("utf-8", "replace"))
            if new is not None:
                data = new.encode("utf-8")
                if len(data) != len(old):  # UILOCKBEAT1: a renewed heartbeat never leaves the file empty for a reader
                    os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, data)
            return result
        finally:
            os.lseek(fd, _CAS_OFFSET, os.SEEK_SET)
            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.lockf(fd, fcntl.LOCK_UN, 1, _CAS_OFFSET)
    finally:
        os.close(fd)


#: CONVAUTO goal C: free physical memory each test process (UI or not) plans on.
WORKER_MEM_GB = 1.0
#: CONVAUTO goal D: worker processes all runs on this machine hold at once (pace.json test_pool_tokens).
POOL_TOKENS = 10
#: TRAINPOOL1: the last tokens of the budget, which only a train run may take.
RESERVE = 6


def is_train(folder: Path) -> bool:
    """TRAINPOOL1: is ``folder`` an integration train's checkout, a git worktree (``.git`` is a file) named int-train*?"""
    return folder.name.lower().startswith("int-train") and (folder / ".git").is_file()


def free_mem_gb() -> float | None:
    """Free physical GB (GlobalMemoryStatusEx, as the conveyor's memory guard reads it); None when unreadable."""
    if os.name != "nt":
        return None

    class MemStatus(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong)] + \
                   [(n, ctypes.c_ulonglong) for n in ("ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
                                                       "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual")]
    try:
        m = MemStatus(dwLength=ctypes.sizeof(MemStatus))
        return m.ullAvailPhys / 1e9 if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)) else None
    except (AttributeError, OSError):
        return None


def ui_first_split(total: int, ui: int) -> tuple[int, int]:
    """TESTSPEED1: (UI processes, plain workers) for ``total`` processes: up to ``ui`` UI processes first,
    one plain worker kept when there is room, at least one UI process."""
    ui = max(1, min(ui, total - 1))
    return ui, total - ui


def worker_counts(cpus: int, free_gb: float | None, workers: int = 0, ui_workers: int = 0,
                  ui_first: bool = False) -> tuple[int, int]:
    """(non-UI workers, UI processes), each >= 1: explicit counts win; else the CPU defaults cut to
    free_gb // WORKER_MEM_GB processes in all (UI share kept, or UI processes first with ``ui_first``);
    the CPU defaults when memory is unknown."""
    w, ui = min(cpus - 1, 6), min(4, cpus // 3)
    if free_gb is not None:
        slots = int(free_gb // WORKER_MEM_GB)
        if ui_first:
            ui, w = ui_first_split(min(slots, ui + w), ui)
        else:
            ui = min(ui, slots * ui // max(1, ui + w))
            w = min(w, slots - ui)
    return max(1, workers or w), max(1, ui_workers or ui)


def pool_budget(folder: Path) -> int:
    """POOL_TOKENS, or a positive int ``test_pool_tokens`` from build/conveyor/pace.json (only read)."""
    try:
        value = json.loads((folder.parent / "conveyor" / "pace.json").read_text(encoding="utf-8")).get("test_pool_tokens")
    except (OSError, ValueError, AttributeError):
        return POOL_TOKENS
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else POOL_TOKENS


class TestPool:
    """CONVAUTO goal D: the machine-wide budget of test worker processes, ``build/locks/pool.json`` = {pid: tokens}.
    TESTLOCKFIX: waiters line up FIFO in ``pool-queue.json``; only the head of the line may take tokens.
    TRAINPOOL1: trains stand before the others in it, and only they take the last RESERVE tokens."""

    poll = 2.0
    notice = 30.0

    def __init__(self, folder: Path, budget: int):
        self.path, self.budget, self.key, self.held = folder / "pool.json", budget, str(os.getpid()), 0
        self.queue, self.told = folder / "pool-queue.json", None
        self.waited = 0.0  # UILOCKLOG1: seconds acquire() took
        self.train = is_train(ROOT)
        self.entry = {"id": f"{os.getpid()}-{id(self)}", "pid": os.getpid(), "created": _created(os.getpid()),
                      "train": self.train}

    def _held(self, text: str) -> dict[str, int]:
        """The other live runs' tokens (garbage: none; a pid that is gone: reclaimed)."""
        try:
            items = json.loads(text or "{}").items()
        except (ValueError, AttributeError):
            return {}
        # ponytail: a reused pid keeps a dead run's tokens until that process ends (as the UI lock)
        return {k: v for k, v in items if k.isdigit() and k != self.key and isinstance(v, int) and v > 0
                and pid_alive(int(k))}

    def _take(self, want: int, waiting: int = 1):
        def change(text):
            held = self._held(text)
            # TESTLOCK: a fair share, ceil(budget / active runs), so one big run cannot starve the others.
            # TESTLOCKFIX: the runs waiting in line (us included) count as active.
            got = min(want, self.budget - sum(held.values()))
            if not self.train:
                got = min(got, -(-self.budget // (len(held) + waiting)), max(1, self.budget - RESERVE) - sum(held.values()))
            if got >= 1:
                held[self.key] = got
            return max(got, 0), json.dumps(held)
        return _cas(self.path, change)

    def _line(self, text: str) -> list[dict]:
        """The live waiters, trains first, else first come first; us at the end if new (a bad entry dropped
        alone; empty or garbage: a fresh line)."""
        def live(e):
            try:
                return e["id"] == self.entry["id"] or _same_process(int(e["pid"]), e.get("created"))
            except (ValueError, KeyError, TypeError, AttributeError):
                return False
        try:
            line = json.loads(text)
        except (ValueError, TypeError):
            line = []
        # ponytail: a live process that never releases its pool keeps its place; add a stamp and a stale timeout if seen
        line = [e for e in line if live(e)] if isinstance(line, list) else []
        if not any(e["id"] == self.entry["id"] for e in line):
            line.append(self.entry)
        return sorted(line, key=lambda e: e.get("train") is not True)  # stable; no mark (an older run): no train

    def try_acquire(self, want: int) -> int:
        """One poll of acquire(): tokens if we are first in line and any is free, else 0 (and a notice).
        TESTLOCKFIX m2: a newcomer never takes tokens ahead of a run already waiting."""
        def change(text):
            line = self._line(text)
            if line[0]["id"] != self.entry["id"]:
                return (0, line[0]), json.dumps(line)
            got = self._take(want, len(line))  # queue then pool: the one nesting order, so no deadlock
            return (got, None), json.dumps(line[1:] if got else line)
        got, ahead = _cas(self.queue, change)
        if got:
            self.held = got
            return got
        if self.told is None or time.monotonic() - self.told >= self.notice:
            why = f"queued behind pid {_plain(ahead.get('pid'))}" if ahead else "all held"
            print(f"waiting for a free test worker token (machine budget {self.budget}, {why})", flush=True)
            self.told = time.monotonic()
        return 0

    def _leave(self) -> None:
        def change(text):
            try:
                line = json.loads(text)
            except (ValueError, TypeError):
                return None, None
            if not isinstance(line, list):
                return None, None
            return None, json.dumps([e for e in line if not (isinstance(e, dict) and e.get("id") == self.entry["id"])])
        _cas(self.queue, change)

    def acquire(self, want: int) -> int:
        """Up to `want` (>= 1) tokens; waits in the foreground, in line, while none is free."""
        asked = time.monotonic()
        try:
            while not (got := self.try_acquire(want)):
                time.sleep(self.poll)
        except BaseException:  # Ctrl+C or an error while waiting: out of the line, so the runs behind go on
            self._leave()
            raise
        self.waited = time.monotonic() - asked
        return got

    def give_back(self) -> None:
        """TESTLOCK: a worker that ran out of units returns its token now, not at the run's end; the
        last token stays until release() (the rule D reruns after the workers still use one)."""
        if self.held > 1:
            self.held -= 1

            def change(text):
                held = self._held(text)
                held[self.key] = self.held
                return None, json.dumps(held)
            _cas(self.path, change)

    def release(self) -> None:
        self._leave()
        if self.held:
            self.held = 0
            _cas(self.path, lambda text: (None, json.dumps(self._held(text))))


def pool_for(ui_workers: int, workers: int, ui_first: bool = False) -> tuple[TestPool | None, int, int]:
    """Takes the run's tokens: (pool or None under CI, UI processes, non-UI workers) within what it got."""
    if os.environ.get("CI"):
        return None, ui_workers, workers
    folder = lock_dir()
    pool = TestPool(folder, pool_budget(folder))
    want = ui_workers + workers
    got = pool.acquire(want)
    if got < want and ui_first:  # TESTSPEED1: UI processes first
        ui_workers, workers = ui_first_split(got, ui_workers)
    elif got < want:  # fewer processes: the UI share kept, at least one UI process (it also takes plain units)
        ui_workers = max(1, got * ui_workers // want)
        workers = got - ui_workers
    return pool, ui_workers, workers


def _plain(text: object, limit: int = 40) -> str:
    return re.sub(r"[^A-Za-z0-9._:+-]", "_", str(text))[:limit]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _held_for(started_at: object) -> str:
    """TESTLOCK: ' (held 1h40m)' since a holder's ``started_at`` (naive = UTC); '' when unknown or in the future.
    TLMSGFIX: it goes AFTER the established '<holder> since <ts>' text, which readers match on."""
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        minutes = int((_now() - start).total_seconds() // 60)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return ""
    if minutes < 0:
        return ""
    return f" (held {minutes // 60}h{minutes % 60:02d}m)" if minutes >= 60 else f" (held {minutes}m)"


#: UILOCKYIELD1: a run that held the UI lock this long lets the others in before its next UI unit.
UI_SHARE_S = 600.0
#: TESTLIMIT1: the top of ``hard_cap``, the longest whole run of a unit.
HARD_CAP_S = 45 * 60.0
#: UILOCKBEAT1: a waiter that did not poll for this long (a poll comes every 2 s) is passed over, and so is a holder
#: whose last UI unit started or ended longer ago than a unit may take, plus 5 min.
UI_WAITER_S = 60.0
UI_HOLDER_S = HARD_CAP_S + 5 * 60.0


def _silent_for(stamp: object, limit: float) -> int | None:
    """UILOCKBEAT1: the seconds since ``stamp`` (naive = UTC) when they are more than ``limit``, else None. A time as
    far in the future is of a clock that was set back, and no sign of life either. An unreadable or missing one is
    of older code: None, so its process alone is asked."""
    try:
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        age = (_now() - at).total_seconds()
    except (AttributeError, ValueError):
        return None
    return int(age) if abs(age) > limit else None


class UiLock:
    """CONVUI: the machine-wide UI test lock, ``build/locks/ui.json`` (the A1 record plus ``pid`` and
    its process ``created`` time). TESTINFRA: waiters line up FIFO in ``ui-queue.json``, INT*/DRY*
    lanes first (TRAINPOOL1: train runs before them); only the head of the line may take a free lock."""

    poll = 2.0
    notice = 30.0

    def __init__(self, folder: Path, command: str):
        self.path, self.suite, self.queue = folder / "ui.json", folder / "suite.json", folder / "ui-queue.json"
        self.session = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        lane = os.environ.get("CONV_LANE") or ROOT.name
        stamp = _now().isoformat(timespec="seconds")
        pid, created = os.getpid(), _created(os.getpid())
        prio = -1 if is_train(ROOT) else 0 if lane.upper().startswith(("INT", "DRY")) else 1
        self.entry = {"id": f"{pid}-{id(self)}", "prio": prio,
                      "pid": pid, "created": created, "lane": lane, "session": self.session}
        self.record = json.dumps({"lane": lane, "session": self.session, "pid": pid, "created": created,
                                  "id": self.entry["id"], "started_at": stamp, "command": command[:200], "heartbeat": stamp,
                                  "beats": True})  # UILOCKBEAT1: older code writes a heartbeat too, but never renews it
        self.held = False
        self.told = None
        # UILOCKLOG1: since when it is asked for or held (None = it is not), and the seconds it was waited for and
        # held. UILOCKYIELD1: both are sums over all pieces; how often it was given back with units left.
        self.asked: float | None = None
        self.taken: float | None = None
        self.waited = self.held_for = 0.0
        self.yields = 0

    def _live_suite(self) -> dict | None:
        """The live full suite of any session, ours too (A1 rules: fresh heartbeat, all fields)."""
        try:
            with open(self.suite, "rb") as file:
                raw = file.read(_SUITE_BYTES + 1)
            if len(raw) > _SUITE_BYTES:
                return None
            rec = json.loads(raw.decode("utf-8"))
            if not all(isinstance(rec.get(k), str) for k in _SUITE_FIELDS):
                return None
            age = _now().timestamp() - datetime.fromisoformat(rec["heartbeat"].replace("Z", "+00:00")).timestamp()
        except (OSError, ValueError, AttributeError, RecursionError):
            return None  # no file, free (empty), mid-write or garbage: not a holder
        return rec if -_FUTURE_SKEW <= age <= _SUITE_STALE else None

    def _ours(self, suite: dict) -> bool:
        return bool(self.session) and suite["session"] == self.session

    def _suite_holder(self) -> str | None:
        """Another session's live full suite: it refuses us."""
        rec = self._live_suite()
        if rec is None or self._ours(rec):
            return None
        return f"{_plain(rec['lane'])} (full suite) since {_plain(rec['started_at'])}{_held_for(rec['started_at'])}"

    def _take(self, text: str):
        """Takes a free lock; (who holds it or None, who was passed over as in ``_enqueue``)."""
        passed: list[str] = []
        if text.strip() and text != self.record:
            try:
                rec = json.loads(text)
                pid = int(rec["pid"])
            except (ValueError, KeyError, TypeError):
                pid = 0  # garbage: stale
            if pid > 0 and _same_process(pid, rec.get("created")):  # pid reuse: another process is no holder
                who = f"{_plain(rec.get('lane'))}/{pid}"
                silent = _silent_for(rec.get("heartbeat"), UI_HOLDER_S) if rec.get("beats") is True else None
                if silent is None:
                    return (f"{who} since {_plain(rec.get('started_at'))}{_held_for(rec.get('started_at'))}", passed), None
                passed.append(f"passed over {who}, which holds the UI test lock: no UI unit of it started or ended for {silent} s")
        return (None, passed), self.record

    def _enqueue(self, text: str):
        """Joins the line (dropping waiters whose process is gone); who is first in line ahead of us, or None.
        UILOCKBEAT1: a waiter that stopped asking is dropped too, we as well (then we join at the end). The second
        result says who: only the run that drops an entry has it, so it is said once."""
        self.entry["polled"] = _now().isoformat(timespec="seconds")
        passed: list[str] = []
        try:
            line = []
            for e in json.loads(text):
                own = e["id"] == self.entry["id"]
                if not own and not _same_process(int(e["pid"]), e.get("created")):
                    continue
                silent = _silent_for(e.get("polled"), UI_WAITER_S)
                if silent is None:
                    line.append(self.entry if own else e)
                elif not own:
                    passed.append(f"passed over {_plain(e.get('lane'))}/{_plain(e.get('pid'))} in the line for the"
                                  f" UI test lock: it has not asked for {silent} s")
            if not any(e["id"] == self.entry["id"] for e in line):
                line.append(self.entry)
            head = min(range(len(line)), key=lambda i: (int(line[i]["prio"]), i))
        except (ValueError, KeyError, TypeError, AttributeError):
            line, head = [self.entry], 0  # empty or garbage: a fresh line
        first = line[head]
        ahead = None if first["id"] == self.entry["id"] else f"{_plain(first.get('lane'))}/{_plain(first.get('pid'))}"
        return (ahead, passed), json.dumps(line)

    def _dequeue(self, text: str):
        try:
            return None, json.dumps([e for e in json.loads(text) if e["id"] != self.entry["id"]])
        except (ValueError, KeyError, TypeError, AttributeError):
            return None, None

    def try_acquire(self) -> bool:
        if self.asked is None:
            self.asked = time.monotonic()
        if not self.held:  # TESTLOCK: the lock is taken after the non-UI units, so stamp when taken, not when built
            stamp = _now().isoformat(timespec="seconds")
            self.record = json.dumps({**json.loads(self.record), "started_at": stamp, "heartbeat": stamp})
        suite = self._suite_holder()
        ahead, passed = _cas(self.queue, self._enqueue)
        if ahead and (live := self._live_suite()) and self._ours(live):
            ahead = None  # UILOCKYIELD1FIX: our suite refuses those ahead of us, so to wait for them is to wait for ever
        holder = suite
        if not suite and not ahead:
            holder, hung = _cas(self.path, self._take)
            passed += hung
        for line in passed:
            _say(line)
        if holder is None and ahead is None:
            _cas(self.queue, self._dequeue)
            self.held = True
            self.taken = time.monotonic()
            self.waited += self.taken - self.asked
            self.asked = None
            return True
        if self.told is None or time.monotonic() - self.told >= self.notice:
            _say(f"waiting for the UI test lock {f'held by {holder}' if holder else f'queued behind {ahead}'}")
            self.told = time.monotonic()
        return False

    def wait(self) -> None:
        """The pause between two polls (TESTLOCKFIX m7: the tests replace it with an event)."""
        time.sleep(self.poll)

    def acquire(self) -> None:
        while not self.try_acquire():
            self.wait()

    def _best_waiting(self, text: str, suite: dict | None):
        """The best prio among the live runs in the line that ``suite`` does not refuse, or None (nobody, or a line
        that the next poll renews). An entry without a session is of a run with older code: it counts."""
        try:
            others = [int(e["prio"]) for e in json.loads(text)
                      if e["id"] != self.entry["id"] and _same_process(int(e["pid"]), e.get("created"))
                      and _silent_for(e.get("polled"), UI_WAITER_S) is None
                      and (suite is None or e.get("session", suite["session"]) == suite["session"] != "")]
            return min(others, default=None), None
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            return None, None

    def due(self) -> bool:
        """UILOCKYIELD1: the holder has to let others in: a better prio waits, or anyone does after UI_SHARE_S.
        UILOCKYIELD1FIX: never while our session's full suite is live, which refuses the others."""
        suite = self._live_suite()
        if suite is not None and self._ours(suite):
            return False
        best = _cas(self.queue, lambda text: self._best_waiting(text, suite))
        if best is None:
            return False
        return best < self.entry["prio"] or time.monotonic() - (self.taken or 0.0) >= UI_SHARE_S

    def give_way(self) -> None:
        """UILOCKYIELD1: back to the end of the line, then the lock goes free (a run that dies in between is a
        dead waiter and a dead holder, which the others pass over). ``try_acquire`` takes it again."""
        _, passed = _cas(self.queue, self._enqueue)
        self._free()
        self.yields += 1
        self.asked = time.monotonic()
        self.told = None
        for line in passed:
            _say(line)
        _say("gave the UI test lock back between two UI units: other runs wait")

    def beat(self) -> None:
        """UILOCKBEAT1: a UI unit starts or ended: the holder's record says so. A record that is no longer ours (we
        were silent too long, as over a sleep of the PC) is left alone, and then we hold nothing: ask again."""
        if not self.held:
            return
        fresh = json.dumps({**json.loads(self.record), "heartbeat": _now().isoformat(timespec="seconds")})
        if _cas(self.path, lambda text: (text == self.record, fresh if text == self.record else None)):
            self.record = fresh
        else:
            self._free()

    def _free(self) -> None:
        self.held = False
        self.held_for += time.monotonic() - (self.taken or 0.0)
        _cas(self.path, lambda text: (None, "" if text == self.record else None))

    def release(self) -> None:
        _cas(self.queue, self._dequeue)
        if self.asked is not None:  # the run ended while it still waited
            self.waited += time.monotonic() - self.asked
            self.asked = None
        if self.held:
            self._free()


def ui_lock_for(args, units: list[Unit]) -> UiLock | None:
    if args.no_ui_lock or os.environ.get("CI") or not any(u.ui for u in units):
        return None
    return UiLock(lock_dir(), " ".join(["test_parallel.py", *sys.argv[1:]]))


#: UILOCKLOG1: waits.jsonl keeps its newest lines; a line is under 512 bytes, so more bytes than this are no log of ours.
WAITS_LINES = 5000
WAITS_BYTES = WAITS_LINES * 512
WAITS_TRIES = 100  # of 0.05 s: a log that stays locked costs the run 5 s and its line, never more
_WAITS_LOCK = 1 << 30  # the locked byte: past any data, below the 2 GB msvcrt.locking can address


def _waits_lock(fd: int) -> bool:
    """One try for the log's OS lock; it goes with the process that holds it."""
    os.lseek(fd, _WAITS_LOCK, os.SEEK_SET)
    try:
        if os.name == "nt":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _waits_unlock(fd: int) -> None:
    if os.name == "nt":
        os.lseek(fd, _WAITS_LOCK, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _waits_tail(fd: int) -> tuple[bytes, bool]:
    """The log's last WAITS_BYTES at most, from a line's start on, and whether that left anything out."""
    start = max(0, os.lseek(fd, 0, os.SEEK_END) - WAITS_BYTES)
    os.lseek(fd, start, os.SEEK_SET)
    old = os.read(fd, WAITS_BYTES)
    return (old.partition(b"\n")[2] if start else old), start > 0


def _add_wait(path: Path, line: bytes) -> None:
    """Adds one line (b"\\n" at its end) in one write, under the log's lock; a longer log is cut to WAITS_LINES."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
    try:
        for _ in range(WAITS_TRIES):
            if _waits_lock(fd):
                break
            time.sleep(0.05)
        else:
            return
        try:
            old, cut = _waits_tail(fd)
            if old and not old.endswith(b"\n"):  # a write that was cut off spoils its own line only
                line = b"\n" + line
            rows = (old + line).split(b"\n")[:-1]
            if cut or len(rows) > WAITS_LINES:
                new = b"\n".join(rows[-WAITS_LINES:]) + b"\n"
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, new)
                os.ftruncate(fd, len(new))
            else:
                os.lseek(fd, 0, os.SEEK_END)
                os.write(fd, line)
        finally:
            _waits_unlock(fd)
    finally:
        os.close(fd)


def log_waits(pool: TestPool | None, ui_lock: UiLock | None, ui_units: int, code: int | None) -> None:
    """UILOCKLOG1: the run's line in ``waits.jsonl`` beside its pool file (no pool, so under CI: no line).
    ``exit`` is null when an exception or Ctrl+C ended the run. Whatever goes wrong here stays here."""
    if pool is None:
        return
    try:
        row = {"time": _now().isoformat(timespec="seconds"),
               "lane": _plain(os.environ.get("CONV_LANE") or ROOT.name, 200), "train": pool.train,
               "ui_wait_s": round(ui_lock.waited, 1) if ui_lock else 0,
               "ui_held_s": round(ui_lock.held_for, 1) if ui_lock else 0,
               "pool_wait_s": round(pool.waited, 1), "ui_units": ui_units, "exit": code,
               "ui_yields": ui_lock.yields if ui_lock else 0}
        _add_wait(pool.path.with_name("waits.jsonl"), json.dumps(row).encode("ascii") + b"\n")
    except Exception:  # a measurement never changes a run's result
        pass


#: CIPROG1: programs CI does not have, and programs the tests do need
HIDDEN_PROGRAMS = ("codex", "claude")
NEEDED_PROGRAMS = ("python", "python3", "py", "git", "node")
#: set by every main() call from --with-programs
WITH_PROGRAMS = False


def hide_programs(path: str, pathext: str) -> tuple[str, list[str], dict[str, list[str]]]:
    """PATH without the directories that hold a hidden program; those directories; and the ones that had to
    stay, with the needed files they hold. Only looks whether the files are there, starts nothing."""
    endings = ["", *(e.strip().lower() for e in pathext.split(";") if e.strip())]

    def held(entry: str, programs: tuple[str, ...]) -> list[str]:
        folder = entry.strip().strip('"')
        if not folder:
            return []
        return [name + end for name in programs for end in endings if os.path.isfile(os.path.join(folder, name + end))]

    left: list[str] = []
    out: list[str] = []
    stay: dict[str, list[str]] = {}
    for entry in path.split(os.pathsep):
        if held(entry, HIDDEN_PROGRAMS):
            needed = held(entry, NEEDED_PROGRAMS)
            if not needed:
                out.append(entry)
                continue
            stay[entry] = needed
        left.append(entry)
    return os.pathsep.join(left), list(dict.fromkeys(out)), stay


def _hidden_here() -> tuple[str, list[str], dict[str, list[str]]]:
    return hide_programs(os.environ.get("PATH", ""), os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD")


def programs_line() -> str:
    """The run's one line about the PATH directories with codex or claude ("" when there are none)."""
    _path, out, stay = _hidden_here()
    parts = ["taken out: " + ", ".join(out)] if out else []
    parts += [f"stays, it also holds {', '.join(needed)}: {entry}" for entry, needed in stay.items()]
    return "PATH directories with codex or claude: " + "; ".join(parts) if parts else ""


def worker_env(index: int, bases: list[Path]) -> dict[str, str]:
    base = Path(tempfile.mkdtemp(prefix=f"jarvis-test-w{index}-"))
    bases.append(base)
    env = dict(os.environ)
    for key in ("TEMP", "TMP", "TMPDIR"):
        env[key] = str(base)
    env["PYTHONUNBUFFERED"] = "1"
    # TUICRASH: a native crash (0xC0000005) prints the Python stack it hit, not just an exit code.
    env["PYTHONFAULTHANDLER"] = "1"
    if not WITH_PROGRAMS and "PATH" in env:
        env["PATH"] = _hidden_here()[0]
    return env


#: set by main() for a --shard run, so the CI timeout applies even without the CI variable
SHARDED = False


def unit_timeout(unit: Unit) -> float:
    """TESTLIMIT1: the longest silence of a unit, counted from its last finished test (hard_cap stands above it).
    TESTINFRA: 4x the unit's recorded seconds, at least 120 s; 600 s when it has no record.
    INT57B: under CI (the CI variable or --shard) 10x, at least 600 s: loaded windows-latest shards run
    I/O-heavy units far past their recorded seconds; CI's 90 min job timeout stays the outer bound."""
    if os.environ.get("CI") or SHARDED:
        return max(600.0, 10 * (unit.seconds or 0.0))
    return 600.0 if unit.seconds is None else max(120.0, 4 * unit.seconds)


def hard_cap(limit: float) -> float:
    """TESTLIMIT1: the longest whole run of a unit with this silence limit, however much it goes on:
    6x the limit, at most 45 min, never under the limit itself."""
    return max(limit, min(HARD_CAP_S, 6 * limit))


#: The end of a finished test's line under ``unittest -v``. After a test's own output, or a docstring, it stands
#: on a later line than the test's name.
_FINISHED = re.compile(r"(?:^|\.\.\. )(?:ok|FAIL|ERROR|expected failure|unexpected success|skipped .*)$")
_LINE_EDGE = 4096


class _Reader(threading.Thread):
    """TESTLIMIT1: reads one pipe of a unit to its end while the unit runs. ``text`` is then all of it, as
    subprocess's text mode gives it, and ``progress`` the time of the last test it saw finish."""

    def __init__(self, pipe, started: float) -> None:
        super().__init__(daemon=True)
        self.pipe, self.progress, self.text = pipe, started, None
        self.line, self.test, self.finished = b"", "", set()

    def run(self) -> None:
        data = bytearray()
        with self.pipe:
            while chunk := self.pipe.read1(1 << 16):  # what is there: it never waits for a line end
                data += chunk
                self.scan(chunk)
        self.text = data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")

    def scan(self, chunk: bytes) -> None:
        *lines, self.line = (self.line + chunk).split(b"\n")
        if len(self.line) > 2 * _LINE_EDGE:  # the name stands at the start of a line, the outcome at its end
            self.line = self.line[:_LINE_EDGE] + self.line[-_LINE_EDGE:]
        for raw in lines:
            line = raw.decode("utf-8", "replace").rstrip("\r")
            seen = _SEEN.search(line)
            if seen and seen[2].endswith("." + seen[1]):
                self.test = seen[2]
            if self.test and self.test not in self.finished and _FINISHED.search(line):
                self.finished.add(self.test)  # so a line printed again is no progress
                self.progress = time.monotonic()


#: The longest wait between two looks at the file of finished tests.
_LOOK_SECONDS = 1.0


def _limit_met(proc, out: _Reader, err: _Reader, started: float, limit: float,
               finished: Path | None = None) -> tuple[float, str] | None:
    """Waits for the unit: None when it ended, else the limit it met in seconds and the words for its TIMEOUT line.
    PK4TOOLS1: progress is the growth of ``finished``, where _CHILD adds one byte per finished test; only its size
    is read. A test can write any text to stderr, so stderr counts only when there is no such file."""
    cap, progress, size = hard_cap(limit), started, 0
    while True:
        reading = [reader for reader in (out, err) if reader.is_alive()]
        if not reading and proc.poll() is not None:  # before the clock: a unit that ended is never cut
            return None
        now = time.monotonic()
        if finished is None:
            progress = err.progress
        elif (grown := _size(finished)) > size:
            size, progress = grown, now
        silent, ran = now - progress, now - started
        said = f"{silent:.0f}s without a finished test, {ran:.0f}s in all"
        if silent >= limit:
            return limit, f"silence limit met: {said}"
        if ran >= cap:
            return cap, f"hard cap met: {said}"
        left = min(limit - silent, cap - ran)
        if finished is not None:
            left = min(left, _LOOK_SECONDS)
        if reading:
            reading[0].join(left)
        else:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=left)


def _size(path: Path) -> int:
    """The file's size through a handle of its own (a directory entry can lag behind); 0 when it cannot be read."""
    try:
        with open(path, "rb") as file:
            return file.seek(0, os.SEEK_END)
    except OSError:
        return 0


#: XFAIL1FIX: ``python -m unittest`` that also writes [test id, reason] of every skip, expected failure and
#: unexpected success from unittest's own result to the file named first: a test can write any text to the
#: output, also a line that looks like an outcome. A skip in setUpClass or setUpModule is its class's or module's.
#: PK4TOOLS1: for the same reason it adds one byte per finished test to the file named second.
_CHILD = """
import json, os, re, sys, unittest
record = sys.argv.pop(1)
finished, write = os.open(sys.argv.pop(1), os.O_WRONLY | os.O_CREAT | os.O_APPEND), os.write
sys.argv[0] = 'python -m unittest'
if sys.path[:1] == ['']:
    sys.path[0] = os.getcwd()
def row(test, reason):
    name = (test.test_case if isinstance(test, unittest.case._SubTest) else test).id()
    hook = re.fullmatch(r'(?:setUp|tearDown)(?:Class|Module) \\((.+)\\)', name)
    return [str(text).encode('utf-8', 'replace').decode() for text in (hook[1] if hook else name, reason)]
class Result(unittest.TextTestResult):
    def stopTest(self, test):
        super().stopTest(test)
        write(finished, b'.')
class Runner(unittest.TextTestRunner):
    resultclass = Result
    def run(self, test):
        result = super().run(test)
        rows = [row(t, reason) for t, reason in result.skipped]
        rows += [row(t, 'expected failure') for t, _ in result.expectedFailures]
        rows += [row(t, 'unexpected success') for t in result.unexpectedSuccesses]
        with open(record, 'w', encoding='utf-8') as file:
            json.dump(rows, file)
        return result
unittest.main(module=None, testRunner=Runner)
"""
_RECORD_MAX = 4 << 20


def _read_record(path: Path) -> list[list[str]] | None:
    """The rows _CHILD wrote; None when it wrote none (killed or crashed); ValueError for any other content."""
    try:
        with open(path, "rb") as file:
            data = file.read(_RECORD_MAX + 1)
    except FileNotFoundError:
        return None
    if len(data) > _RECORD_MAX:
        raise ValueError(f"over {_RECORD_MAX} bytes")
    try:
        rows = json.loads(data.decode("utf-8"))
    except RecursionError as exc:
        raise ValueError("nested too deep") from exc
    if not isinstance(rows, list) or not all(
            isinstance(row, list) and len(row) == 2 and all(isinstance(text, str) for text in row) for row in rows):
        raise ValueError("not a list of [test id, reason]")
    return rows


def run_unit(python: str, unit: Unit, env: dict[str, str], durations: int | None) -> Result:
    with tempfile.TemporaryDirectory(prefix="jarvis-test-record-", ignore_cleanup_errors=True) as folder:
        return _run_unit(python, unit, env, durations, Path(folder, "record.json"))


def _run_unit(python: str, unit: Unit, env: dict[str, str], durations: int | None, record: Path) -> Result:
    command = [python, "-m", "unittest", "-v", *unit.names]
    if durations is not None:
        command[4:4] = ["--durations", str(durations)]
    started = time.monotonic()
    finished = record.with_name("finished")
    proc = subprocess.Popen([python, "-c", _CHILD, str(record), str(finished), *command[3:]], cwd=ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=os.name != "nt", creationflags=child_flags())
    out, err = _Reader(proc.stdout, started), _Reader(proc.stderr, started)
    out.start()
    err.start()
    met = _limit_met(proc, out, err, started, unit_timeout(unit), finished)
    timed_out = met is not None
    if met:
        # The whole tree: a hung UI test's helper processes would otherwise keep the pipes open.
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                           creationflags=child_flags())
        else:
            os.killpg(proc.pid, 9)
        proc.kill()
        out.join()
        err.join()
        proc.wait()
    output = out.text + err.text
    if met:
        last = next((line.strip() for line in reversed(output.splitlines()) if _SEEN.search(line)), "none")
        line = f"TIMEOUT: {unit.label} after {met[0]:.0f}s; last test line: {last}; {met[1]}"
        _say(line)
        output += f"\n{line}\n"
    rows, unread = None, False
    try:
        rows = _read_record(record)
    except (OSError, ValueError) as exc:
        unread = True
        line = f"RECORD: {unit.label}: the outcomes unittest recorded cannot be read ({exc})"
        print(f"{line}\n", end="", flush=True)  # one write: other workers print too
        output += f"\n{line}\n"
    result = Result(unit, command, proc.returncode, output, time.monotonic() - started, rows)
    result.timed_out, result.unread = timed_out, unread
    result.unrecorded = rows is None and not unread
    # DURSTALE1: a stale record makes unit_timeout too tight; say so (a timeout gives only a lower bound).
    measured = met[0] if met else result.wall
    if unit.seconds is not None and measured > 2 * unit.seconds:
        _say(f"kayıt eskidi: {unit.label} {unit.seconds:.1f}s -> {measured:.1f}s{'+' if timed_out else ''}")
    if not result.ok:  # PARPRINT1: a run cut before its final block still names its red units
        _say(f"===== FAILED {unit.label}")
    return result


def _dispatch_order(u: Unit) -> tuple[float, str]:
    """execute()'s queue order: the longest recorded first (unknown = CHUNK_SECONDS / 4), then by label."""
    return -(u.seconds if u.seconds is not None else CHUNK_SECONDS / 4), u.label


def plan_processes(units: list[Unit], ui_workers: int, workers: int) -> dict[str, list[Unit]]:
    """TESTSPEED1: execute()'s dispatch replayed on recorded seconds (no clock): the units each process
    ("ui1".., then "plainN") would take. An estimate; execute() keeps its live queue."""
    queues = {"ui": sorted((u for u in units if u.ui), key=_dispatch_order),
              "plain": sorted((u for u in units if not u.ui), key=_dispatch_order)}
    clock = {f"ui{i}": 0.0 for i in range(1, ui_workers + 1)}
    clock.update({f"plain{i}": 0.0 for i in range(ui_workers + 1, ui_workers + workers + 1)})
    plan: dict[str, list[Unit]] = {name: [] for name in clock}
    while clock:
        name = min(clock, key=clock.__getitem__)
        queue = queues["plain"] or (queues["ui"] if name.startswith("ui") else [])
        if not queue:
            del clock[name]
            continue
        plan[name].append(queue.pop(0))
        clock[name] -= _dispatch_order(plan[name][-1])[0]
    return plan


def ui_wall(plan: dict[str, list[Unit]]) -> float:
    """TESTSPEED1: the UI set's planned wall, the most recorded UI seconds one process carries."""
    return max((-sum(_dispatch_order(u)[0] for u in run if u.ui) for run in plan.values()), default=0.0)


def execute(args, units: list[Unit], ui_workers: int, workers: int,
            ui_lock: UiLock | None = None, pool: TestPool | None = None) -> tuple[list[Result], dict[str, float], float, list[Path]]:
    durations = 0 if args.write_durations or args.report else (args.durations or None)
    bases: list[Path] = []
    results: list[Result] = []
    lock, gate = threading.Lock(), threading.Lock()
    order = _dispatch_order
    queues = {"ui": sorted((u for u in units if u.ui), key=order), "plain": sorted((u for u in units if not u.ui), key=order)}
    ui_left = len(queues["ui"])
    ui_running = 0
    worker_wall: dict[str, float] = {}

    def next_ui() -> Unit | None:
        """CONVUI: the next UI unit, only under the machine-wide UI lock (None: not now). UILOCKYIELD1: the look at
        the line, the yield and the start of a unit are one step, so no unit starts while the lock goes back."""
        nonlocal ui_running
        with gate:
            with lock:  # TESTLOCK: not taken again once another worker ran the last UI unit and released it
                left, busy = bool(queues["ui"]), ui_running
            if not left:
                return None
            if ui_lock is not None:
                if ui_lock.held and ui_lock.due():
                    if busy:  # a unit that runs is never cut, and none starts meanwhile
                        return None
                    ui_lock.give_way()
                with lock:  # UILOCKBEAT1: as at the end of a unit, so two processes never renew it at once
                    ui_lock.beat()
                if not ui_lock.held and not ui_lock.try_acquire():
                    return None
            with lock:
                ui_running += 1
                return queues["ui"].pop(0)

    def worker(kind: str, index: int) -> None:
        nonlocal ui_left, ui_running
        env, began = worker_env(index, bases), time.monotonic()
        while True:
            with lock:
                # TESTLOCK: the UI lock is asked for only once no non-UI unit is left to start.
                want_ui = kind == "ui" and bool(queues["ui"]) and not queues["plain"]
            if want_ui:
                unit = next_ui()
            else:
                with lock:
                    # THIZ2: an idle UI process takes the non-UI units (never the reverse); every unit is
                    # its own subprocess, so nothing carries over between them. TESTLOCK: it drains them
                    # first, without the lock, so the lock covers the UI units only.
                    unit = queues["plain"].pop(0) if queues["plain"] else None
            if unit is None:
                with lock:
                    left = kind == "ui" and bool(queues["ui"])
                if left:
                    if want_ui:  # the lock is another run's, or goes back after a unit that still runs
                        ui_lock.wait()
                    continue
                break
            try:
                result = run_unit(args.python, unit, env, durations)
            finally:
                if unit.ui:  # also when it raised: the other workers wait for this count
                    with lock:
                        ui_running -= 1
                        if ui_lock is not None:
                            ui_lock.beat()
            with lock:
                results.append(result)
                if unit.ui:
                    ui_left -= 1
                    if not ui_left and ui_lock is not None:
                        ui_lock.release()
        worker_wall[f"{kind}{index}"] = time.monotonic() - began
        if pool is not None:
            with lock:  # workers end together; give_back's check-then-decrement is not thread-safe
                pool.give_back()

    started = time.monotonic()
    plan = [("ui", i) for i in range(1, ui_workers + 1)] + [("plain", i) for i in range(ui_workers + 1, ui_workers + workers + 1)]
    try:
        with futures.ThreadPoolExecutor(len(plan)) as executor:
            for job in [executor.submit(worker, kind, i) for kind, i in plan]:
                job.result()
    finally:
        if ui_lock is not None:
            ui_lock.release()
    return results, worker_wall, time.monotonic() - started, bases


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("modules", nargs="*", help="test modules (default: all of tests/)")
    parser.add_argument("--workers", type=int, default=0,
                        help="non-UI workers (default min(cpu_count - 1, 6), cut by free memory, >= 1)")
    parser.add_argument("--ui-workers", type=int, default=0,
                        help="UI processes at once (default min(4, cpu_count // 3), cut by free memory, >= 1)")
    parser.add_argument("--ui-split", choices=("first", "share"), default="first",
                        help="how a memory or pool cut splits the processes: UI processes first (default, "
                             "TESTSPEED1) or the old UI share kept (rollback); CI always keeps the share")
    parser.add_argument("--durations", type=int, default=0, help="report the N slowest tests")
    parser.add_argument("--no-rerun", action="store_true", help="do not rerun load-sensitive failures alone")
    parser.add_argument("--python", default=console_python(), help="interpreter for the workers")
    parser.add_argument("--shard", default="", help="I/N: run shard I of N of the deterministic plan (CI)")
    parser.add_argument("--report", default="", help="write a JSON report of what was dispatched and ran")
    parser.add_argument("--write-durations", default="", help="record every test class's seconds to this JSON file")
    parser.add_argument("--aggregate", default="", help="check and combine the shard reports in this directory")
    parser.add_argument("--shards", type=int, default=0, help="with --aggregate: the number of shards")
    parser.add_argument("--no-ui-lock", action="store_true", help="do not wait for the machine-wide UI test lock (a deliberate manual run)")
    parser.add_argument("--with-programs", action="store_true",
                        help="leave codex and claude on the units' PATH (a deliberate manual run; CI has neither)")
    parser.add_argument("--require-durations", action="store_true",
                        help="fail the plan when a module has no duration record (always on under CI or --shard)")
    parser.add_argument("--_discover-child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_serial", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_no-serial", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    global WITH_PROGRAMS
    WITH_PROGRAMS = args.with_programs
    # A test's output may hold any character; a console code page (cp1254) must never end the run.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")

    if args._discover_child:
        print("\n@@DISCOVERY@@" + json.dumps(_discover_child(args.modules, args._serial)), flush=True)
        return 0
    if args.aggregate:
        return aggregate(args)

    names = discover(args.modules)
    if not names:
        print("no test modules found", file=sys.stderr)
        return 2
    shard = None
    if args.shard:
        match = re.fullmatch(r"(\d+)/(\d+)", args.shard)
        if not match or not 1 <= int(match.group(1)) <= int(match.group(2)) or args.modules:
            print("--shard must be I/N with 1 <= I <= N, over the whole suite", file=sys.stderr)
            return 2
        shard = (int(match.group(1)), int(match.group(2)))
        global SHARDED
        SHARDED = True

    ui_first = args.ui_split == "first" and not os.environ.get("CI")
    workers, ui_workers = worker_counts(os.cpu_count() or 2, free_mem_gb(), args.workers, args.ui_workers, ui_first)
    began = time.monotonic()
    discovery = discover_tests(args.python, names, serial=not args.modules)
    if discovery["errors"]:
        print("discovery errors:\n  " + "\n  ".join(discovery["errors"]))
        return 1
    expected = discovered_ids(discovery)
    if not args.modules and collections.Counter(discovery["serial"]) != expected:
        _print_set_difference("the serial discover -s tests set", collections.Counter(discovery["serial"]), expected)
        return 1
    units = build_units(discovery, ui_modules(names), load_durations(), load_durations(key="tests"))
    if args.require_durations or os.environ.get("CI") or SHARDED:  # before the split: every shard fails alike
        message = missing_records_message(units)
        if message:
            print(message, flush=True)
            return 1
    if shard is not None:
        units = shard_plan(units, shard[1])[shard[0] - 1]
    # The union of dispatched ids equals the discovered set exactly (the whole suite, or this shard's plan).
    dispatched = collections.Counter(t for u in units for t in u.ids)
    if shard is None and dispatched != expected:
        _print_set_difference("the dispatched ids", dispatched, expected)
        return 1
    ui_count = sum(1 for u in units if u.ui)
    pool, ui_workers, workers = pool_for(ui_workers, workers, ui_first)
    print(f"{len(names)} modules, {sum(expected.values())} tests discovered (serial set checked: "
          f"{'yes' if not args.modules else 'no, modules given'}) in {time.monotonic() - began:.0f}s"
          + (f"; shard {shard[0]}/{shard[1]}" if shard else ""), flush=True)
    print(f"{len(units)} units: {ui_count} UI over {ui_workers} processes, {len(units) - ui_count} other over {workers} workers;"
          f" {sum(dispatched.values())} tests dispatched", flush=True)
    hidden = "" if WITH_PROGRAMS else programs_line()
    if hidden:
        print(hidden, flush=True)

    bases: list[Path] = []
    ui_lock: UiLock | None = None
    code: int | None = None
    tripwire = db_snapshot() if os.environ.get("JARVIS_DB_TRIPWIRE") == "1" else None
    try:
        ui_lock = ui_lock_for(args, units)
        results, worker_wall, wall, bases = execute(args, units, ui_workers, workers, ui_lock, pool=pool)
        ran = sum(r.ran for r in results)
        skipped = sum(r.skipped for r in results)
        failures = sum(r.failures for r in results)
        errors = sum(r.errors for r in results)
        broken = [r for r in results if not r.ok]
        print()
        for label, seconds in sorted(worker_wall.items(), key=lambda kv: (kv[0][0] != "u", int(re.sub(r"\D", "", kv[0])))):
            print(f"worker {label}: {seconds:.0f} s")
        print(f"Ran {ran} tests in {wall:.1f}s wall (skipped={skipped}, failures={failures}, errors={errors})")
        accounted = len(results) == len(units) and all(r.accounted for r in results) and ran == sum(dispatched.values())
        if not accounted:
            for r in results:
                if not r.accounted:
                    print(f"NOT ACCOUNTED: {r.label}: ran {r.ran} of {len(r.unit.ids)}"
                          + (f"; missing {', '.join(r.missing[:5])}{' ...' if len(r.missing) > 5 else ''}" if r.missing else ""))
            print(f"dispatched {sum(dispatched.values())} tests in {len(units)} units; {len(results)} units reported, {ran} ran")
        green = accounted and not broken
        rule_d = []
        if broken:
            green = _report_failures(broken, args, bases, rule_d) and accounted
        if shard is None:
            for problem in _gate_skips("local", {"skipped": skipped, "skips": [s for r in results for s in r.skips]}):
                print(f"PROBLEM: {problem}")
                green = False
        if tripwire is not None and db_snapshot() != tripwire:
            print("TRIPWIRE: data/jarvis.db* changed during the run")
            green = False
        if args.durations:
            _print_durations(results, args.durations)
        if args.write_durations:
            _write_durations(_durations_of(results), [t for r in results for t in r.unit.ids], Path(args.write_durations),
                             "one local parallel run")
        if args.report:
            _write_report(Path(args.report), shard, units, results, wall, green, rule_d, discovery)
        print("OK" if green else "FAILED", flush=True)
        code = 0 if green else 1
        return code
    finally:
        if pool is not None:
            pool.release()
        for base in bases:
            shutil.rmtree(base, ignore_errors=True)
        log_waits(pool, ui_lock, ui_count, code)


def db_snapshot(folder: Path = ROOT / "data") -> dict:
    """Size and mtime of every ``jarvis.db*`` file: stat only, the database is never opened."""
    return {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in folder.glob("jarvis.db*")}


def _print_set_difference(what: str, got: collections.Counter, expected: collections.Counter) -> None:
    extra, lost = got - expected, expected - got
    print(f"MISMATCH: {what} differ from the discovered set ({sum(got.values())} vs {sum(expected.values())});"
          f" {sum(extra.values())} extra, {sum(lost.values())} missing")
    for test in list(extra)[:10]:
        print(f"  extra:   {test}")
    for test in list(lost)[:10]:
        print(f"  missing: {test}")


def _plain_pass(done: subprocess.CompletedProcess[str]) -> bool:
    """XFAIL1FIX3: exit code 0, one summary, of exactly one test, and a bare "OK" as the last line. Exit code 0
    alone is also a skip, an expected failure or no test at all, and none of these proves that the test passes."""
    return (done.returncode == 0 and len(_RAN.findall(f"{done.stdout}\n{done.stderr}")) == 1
            and _PLAIN_OK.search(done.stderr) is not None)


def _report_failures(broken: list[Result], args, bases: list[Path], rule_d: list) -> bool:
    """Print every failure; apply rule D. True when the run counts as green."""
    allowed = load_sensitive()
    named = [test for r in broken for test in r.failed]
    # XFAIL1FIX2: every red unit must be red only for the failures it names. A rerun proves nothing about a unit
    # whose record is unreadable or missing, that ran out of time, that ended with another exit code than
    # unittest's 1 or that has an unexpected success.
    only_known = not args.no_rerun and bool(broken) and all(
        r.parsed and r.accounted and not (r.timed_out or r.unread or r.unrecorded) and r.returncode == 1
        and not any(reason == "unexpected success" for _, reason in r.skips)
        and 0 < len(r.failed) == r.failures + r.errors
        and all(_listed(allowed, module, key) for key, module in r.failed) for r in broken)
    for result in broken:
        print(f"\n===== FAILED: {result.label} (exit {result.returncode}) {' '.join(result.command[2:])}")
        print(result.output[-6000:] if not result.parsed else _traces(result.output))
    if not only_known:
        return False
    print("\nOnly load-sensitive tests failed; rerunning each alone once (rule D):")
    green = True
    for key, module in dict.fromkeys(named):
        command = [args.python, "-m", "unittest", f"tests.{module}.{key}"]
        done = subprocess.run(command, cwd=ROOT, env=worker_env(99, bases), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", creationflags=child_flags())
        passed = _plain_pass(done)
        rule_d.append({"test": f"{module}.{key}", "alone": "PASS" if passed else "FAIL"})
        print(f"  {module}.{key}: {'PASS' if passed else 'FAIL'} alone (first run failed)")
        if not passed:
            print(done.stdout + done.stderr)
        green &= passed
    print("rule D: " + ("every rerun passed - the run counts as green" if green else "a rerun failed - the run is red"))
    return green


def _traces(output: str) -> str:
    start = output.find("======")
    return output[start:] if start >= 0 else output[-4000:]


def _durations_of(results: list[Result]) -> list[tuple[float, str]]:
    return sorted(((float(m.group(1)), m.group(2)) for r in results for m in _DURATION.finditer(r.output)), reverse=True)


def _print_durations(results: list[Result], top: int) -> None:
    _print_rows(_durations_of(results), top)


def _print_rows(rows: list[tuple[float, str]], top: int) -> None:
    print(f"\nSlowest {top} tests (all workers):")
    for seconds, name in rows[:top]:
        print(f"  {seconds:8.3f}s  {name}")


def _write_durations(rows: list[tuple[float, str]], dispatched: list[str], path: Path, source: str) -> None:
    """Seconds per test class (``tests.module.Class``), averaged over the times it ran, and (THIZ)
    per test (``tests.module.Class.test``) for a class long enough to be split by its methods."""
    runs = collections.Counter(dispatched)
    total: dict[str, float] = collections.defaultdict(float)
    tests: dict[str, float] = collections.defaultdict(float)
    for seconds, name in rows:
        match = _SEEN.search(name)
        if match:
            share = seconds / max(1, runs.get(match.group(2), 1))
            total[match.group(2).rsplit(".", 1)[0]] += share
            tests[match.group(2)] += share
    classes = {cls: round(seconds, 3) for cls, seconds in sorted(total.items())}
    for cls in {t.rsplit(".", 1)[0] for t in dispatched}:  # classes too fast to be listed still get a record
        classes.setdefault(cls, 0.0)
    split = {t: round(s, 3) for t, s in sorted(tests.items()) if classes[t.rsplit(".", 1)[0]] > SPLIT_CLASS_SECONDS / 2}
    path.write_text(json.dumps({"version": 1, "about": f"Seconds per test class from {source}, and per test for the long "
                                "classes; scripts/test_parallel.py plans its units and CI shards from it (--write-durations "
                                "regenerates it; CI's aggregate job writes it as ci-durations.json).",
                                "classes": dict(sorted(classes.items())), "tests": split},
                               indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(classes)} class and {len(split)} test durations to {path}")


def _write_report(path: Path, shard, units, results, wall, green, rule_d, discovery) -> None:
    path.write_text(json.dumps({
        "shard": list(shard) if shard else None,
        "green": green,
        "wall": round(wall, 1),
        "units": [u.label for u in units],
        "dispatched": [t for u in units for t in u.ids],
        "ran": sum(r.ran for r in results),
        "skipped": sum(r.skipped for r in results),
        "skips": [skip for r in results for skip in r.skips],  # [id, reason] each; the aggregate gates them
        "failures": sum(r.failures for r in results),
        "errors": sum(r.errors for r in results),
        "accounted": all(r.accounted for r in results) and len(results) == len(units),
        "rule_d": rule_d,
        "durations": _durations_of(results),                 # every test: the aggregate writes CI's durations from them
        "discovered": sum(discovered_ids(discovery).values()),
    }, ensure_ascii=False), encoding="utf-8")


def _gate_skips(shard: str, report: dict) -> list[str]:
    """V2.1 C-5: print every skip with its reason; a problem for each one not on ALLOWED_SKIPS
    (same id and reason), and when the skips cannot all be named. PK3CI1: an entry that is no
    [id, reason] list is a named problem too, never an exception. CIOFFICE1: LOCAL_ALLOWED_SKIPS count
    only for a local run outside CI (CI's os-shadow job runs without a shard, so its label is "local" too)."""
    accepted = dict(ALLOWED_SKIPS)
    if shard == "local" and not os.environ.get("CI"):
        accepted.update(LOCAL_ALLOWED_SKIPS)
    skips = report.get("skips")
    problems = []
    if not isinstance(skips, list) or len(skips) != report["skipped"]:
        problems.append(f"{shard}: {report['skipped']} skipped, but {len(skips) if isinstance(skips, list) else 'none'} named")
    for entry in skips if isinstance(skips, list) else []:
        if type(entry) is not list or len(entry) != 2:  # a two-key object would unpack into its keys
            print(f"  skipped (NOT ALLOWED): malformed entry {ascii(entry)[:200]}")
            problems.append(f"{shard}: malformed skip entry {ascii(entry)[:200]}, not [id, reason]")
            continue
        test, reason = entry
        # A shard report is JSON: a null reason equals what .get() gives for an unlisted id, so both must be text.
        allowed = type(test) is str and type(reason) is str and accepted.get(test) == reason
        print(f"  skipped{'' if allowed else ' (NOT ALLOWED)'}: {test}: {reason}")
        if not allowed:
            problems.append(f"{shard}: {test} skipped ({reason}) and is not on the allowed-skip list")
    return problems


_ARTIFACT = re.compile(r"ci-shard-(\d+)(?:-a(\d+))?")


def _attempt(file: Path, directory: Path) -> int:
    """CIFLAKE1: the run attempt from the artifact folder ci-shard-<n>-a<attempt>; an old name or none is attempt 1."""
    match = _ARTIFACT.fullmatch(file.relative_to(directory).parts[0])
    return int(match.group(2)) if match and match.group(2) else 1


def aggregate(args) -> int:
    """CI's final job: every shard's report against a fresh discovery and the same plan; one result."""
    directory = Path(args.aggregate)
    shards = args.shards
    names = discover([])
    discovery = discover_tests(args.python, names, serial=True)
    expected = discovered_ids(discovery)
    units = build_units(discovery, ui_modules(names), load_durations(), load_durations(key="tests"))
    plan = shard_plan(units, shards) if shards > 0 else []
    # CIFLAKE1: one report per shard, from its highest run attempt (compared as numbers, never by path order).
    found: dict = collections.defaultdict(lambda: collections.defaultdict(list))  # index -> attempt -> reports
    outside = []
    for file in sorted(directory.rglob("*.json")):
        try:
            report = json.loads(file.read_text(encoding="utf-8"))
        except (ValueError, RecursionError):
            continue
        shard = report.get("shard") if isinstance(report, dict) else None
        if not (isinstance(shard, list) and len(shard) == 2 and all(type(n) is int for n in shard)):
            continue
        if shard[1] != shards or not 1 <= shard[0] <= shards:
            outside.append(f"{shard[0]}/{shard[1]}")
        else:
            found[shard[0]][_attempt(file, directory)].append(report)
    problems = []
    if outside:
        problems.append(f"{len(outside)} shard reports do not fit the plan's {shards} shards: " + ", ".join(outside))
    reports, used = {}, {}
    for index, attempts in sorted(found.items()):
        used[index] = max(attempts)
        reports[index] = attempts[used[index]][0]
        problems += [f"shard {index}/{shards}: {len(same)} reports in attempt {attempt}"
                     for attempt, same in sorted(attempts.items()) if len(same) > 1]
    if discovery["errors"]:
        problems.append("discovery errors: " + "; ".join(discovery["errors"]))
    if collections.Counter(discovery["serial"]) != expected:
        problems.append("the per-module discovery differs from the serial discover -s tests set")
    if shards <= 0:
        problems.append("--shards N is required")
    dispatched: collections.Counter = collections.Counter()
    print(f"{sum(expected.values())} tests discovered; {len(units)} units over {shards} shards")
    for index in range(1, shards + 1):
        report = reports.get(index)
        if report is None:
            problems.append(f"shard {index}/{shards}: no report")
            print(f"shard {index}/{shards}: NO REPORT")
            continue
        planned = [u.label for u in plan[index - 1]]
        if report["units"] != planned:
            problems.append(f"shard {index}/{shards}: its units differ from the plan")
        dispatched.update(report["dispatched"])
        if not report["accounted"] or report["ran"] != len(report["dispatched"]):
            problems.append(f"shard {index}/{shards}: ran {report['ran']} of {len(report['dispatched'])} dispatched")
        if not report["green"]:
            problems.append(f"shard {index}/{shards}: red")
        planned_ui = sum(u.weight for u in plan[index - 1] if u.ui)
        planned_other = sum(u.weight for u in plan[index - 1] if not u.ui)
        print(f"shard {index}/{shards}: {'green' if report['green'] else 'RED'}, {report['ran']} tests in {report['wall']:.0f}s"
              f" (planned UI {planned_ui:.0f}s / other {planned_other:.0f}s;"
              f" skipped={report['skipped']}, failures={report['failures']}, errors={report['errors']})"
              + (f", rule D: {report['rule_d']}" if report["rule_d"] else "") + f", attempt {used[index]}")
        problems += _gate_skips(f"shard {index}/{shards}", report)
    if dispatched != expected:
        _print_set_difference("the shards' dispatched ids", dispatched, expected)
        problems.append("the union of dispatched ids is not the discovered set")
    ran = sum(r["ran"] for r in reports.values())
    print(f"Ran {ran} tests over {len(reports)} shards (discovered {sum(expected.values())};"
          f" skipped={sum(r['skipped'] for r in reports.values())}, failures={sum(r['failures'] for r in reports.values())},"
          f" errors={sum(r['errors'] for r in reports.values())})")
    rows = sorted((tuple(row) for r in reports.values() for row in r["durations"]), reverse=True)
    if rows:
        _print_rows(rows, args.durations or 30)
    if args.write_durations and rows and not problems:      # never a partial plan from a red or missing shard
        _write_durations(rows, [t for r in reports.values() for t in r["dispatched"]], Path(args.write_durations),
                         f"CI ({shards} shards)")
    for problem in problems:
        print(f"PROBLEM: {problem}")
    green = not problems
    print("OK" if green else "FAILED", flush=True)
    return 0 if green else 1


if __name__ == "__main__":
    end_children_with_runner()
    raise SystemExit(main())
