"""SVCCTL3: python scripts/jarvis_ctl.py {start|stop|restart|geri|status|install-shortcuts}
[--root R] [--from-window PID].

Start, stop and restart JARVIS of root R through its identity registry (jarvis/run_registry.py):
four kinds - shell (the window), service_host, watch and launch - each record their pid and process
creation time in R/build/run. Stop
ends a recorded process only when, through ONE handle, its creation time still equals the record;
a process without a record is never opened. No tree kill, never this process or its parent.
Stdlib only (ctypes), Windows only. The Win32 calls, spawner, shortcut runner, clock, sleep, output
and message box are injectable; tests use fakes and never open, start or end a real process.

A record is stale only when OpenProcess fails with ERROR_INVALID_PARAMETER or the pid has another
creation time; any other failure (access denied, unreadable error or time, odd wait) is "belirsiz".

WINCTL1: the window's own two buttons run stop or restart with --from-window PID and then close the
window. Before stop reads the records it waits at most 20 s for that one process, named by its "shell"
record (pid and creation time), to end by itself; no record, another creation time or a window that
stays is "belirsiz" (3) and nothing is ended. The window is only waited for, never terminated.

E7FRESH1: start and status compare the commit the live service recorded for itself (jarvis/app_version.py)
with the commit of the checkout R. An older service is only named ("eski sürüm çalışıyor"), never ended by
start: a running turn or job is known only inside the service, so nothing here can tell that it is idle.
restart loads the new code. An unknown version changes nothing.

E7CTL1: a cold start (start with no live service, restart) opens a stored copy of the newest commit of main
(jarvis/app_release.py makes, checks and activates it under R/build/app). When that fails it opens the last good
copy, else the checkout as before, and says one line. A checkout that is not on main makes no new copy. Old
copies are tidied only after the new version answers. geri ends JARVIS and opens the version before this one; it
changes code only, and start stays on that version until main has a newer commit than the one he left. Data, talk
and the logon entry belong to R in every version.

Exit codes: 0 done, 2 argv, root or not Windows, 3 a record is invalid or belirsiz (the step that
saw it ends or starts nothing; an earlier stop, spawn or terminate may already have run), 4 a recorded
process is still alive after stop, 5 no live service after start, 6 the launcher or the shortcut
script could not be started, 7 the service port answers but no live recorded service_host holds it
(SVCCTL4: start, restart and status print "kayıtsız servis portu tutuyor (pid N)", N read from
the service lock file, or the line without the pid; start starts nothing when it answers
before the start, and gives 7 instead of 5 when it answers without a record at the end of the wait;
that process is never opened, signalled or ended), 8 geri did not go back (no earlier version, or it is damaged:
nothing was ended or changed; or the change was refused: the version he had is open again), 1 unexpected error.
A non-zero exit started from a shortcut (pythonw, no console) also shows one message box with the last line; a
start that had to fall back shows its one line there too.
"""
from __future__ import annotations

import base64
import os
import re
import subprocess  # nosec B404 - fixed argv lists (powershell, this repo's launcher), never a shell
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from jarvis import app_home, app_release, app_store, app_switch, app_version, run_registry  # noqa: E402
from jarvis.face import autostart, launch  # noqa: E402  (SVCCTL4: the port probe and its config)
from jarvis.face.appid import APP_ID  # noqa: E402

CMDS = ("start", "stop", "restart", "geri", "status", "install-shortcuts")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
LOCK = "talk/state/local_service.lock"  # SVCCTL4: under --root; only its pid is read
UNRECORDED = "kayıtsız servis portu tutuyor"  # SVCCTL4: the port answers, no recorded service_host holds it
OLD_LINE = "eski sürüm çalışıyor, yeni kod için: JARVIS Yeniden Başlat"  # E7FRESH1
HELD_LINE = "önceki sürüm açık; daha yeni bir sürüm gelene kadar böyle kalır"  # E7CTL1: he went back
STORE, SWITCH = "build/app/store", "build/app/switch.json"  # E7CTL1: under --root; the copies, and which one opens
LOCK_WAIT = 120.0  # seconds for another start that is making a copy right now
MAIN, HEAD_CAP = b"ref: refs/heads/main", 4096  # .git/HEAD of a checkout on main; bytes of it read at most
STAYS = ("held", "not_newer_than_held")  # why app_release keeps the old version after he went back: no failure
SHORT = 12  # hex signs of a commit that status prints
LOCK_CAP = 4096  # bytes of the service lock file read at most; its text {"pid": N, ...} is far shorter
LOCK_PID = re.compile(r'\{"pid": ([0-9]{1,10})[,}]')  # the closing sign: a cut-off text names no pid
START_WAIT = 20.0
POLL = 0.5
QUERY, TERMINATE, SYNCHRONIZE = 0x1000, 0x0001, 0x00100000  # PROCESS_QUERY_LIMITED_INFORMATION, ...
ACCESS = QUERY | TERMINATE | SYNCHRONIZE
ALIVE_ACCESS = QUERY | SYNCHRONIZE
WAIT_OBJECT_0, WAIT_TIMEOUT = 0, 258
ERROR_INVALID_PARAMETER = 87  # OpenProcess on a pid that does not exist: the only proof a record is stale
STOP_WAIT_MS = 5000
WINDOW_WAIT_MS = 20000  # WINCTL1: how long the window that asked may take to close itself
ORDER = ("shell", "service_host", "watch", "launch")  # WINCLOSE2: the window, then the service it uses
LINKS = (("JARVIS Başlat.lnk", "start"), ("JARVIS Kapat.lnk", "stop"),
         ("JARVIS Yeniden Başlat.lnk", "restart"), ("JARVIS Önceki Sürüm.lnk", "geri"))
MENU = "JARVIS (acil)"  # WINCTL1: the Start menu folder of the links in MENU_CMDS; start stays on the Desktop
MENU_CMDS = ("stop", "restart", "geri")
PS_QUOTES = "'‘’‚‛"  # PowerShell treats all of these as a single quote
ENV_KEYS = frozenset((
    "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "COMSPEC", "TEMP", "TMP", "HOME",
    "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH", "USERNAME", "USERDOMAIN",
    "COMPUTERNAME", "PROGRAMDATA", "ALLUSERSPROFILE", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "PROGRAMW6432", "COMMONPROGRAMFILES", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
    "CODEX_HOME", "CLAUDE_CONFIG_DIR", "PYTHONIOENCODING", "PYTHONUTF8"))


@dataclass(frozen=True)
class Refused:
    reason: str


def _out(line):
    try:
        print(line, flush=True)
    except Exception:  # a console that cannot encode "ı" / "ş" still gets the line
        try:
            print(line.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:  # nosec B110 - no usable stdout (pythonw): the last line still reaches the box
            pass


@dataclass
class Deps:
    open_process: Callable  # (access, pid) -> handle, falsy on failure (OpenProcess)
    process_times: Callable  # handle -> creation FILETIME int, None on failure (GetProcessTimes)
    terminate: Callable  # handle -> bool (TerminateProcess)
    wait: Callable  # (handle, ms) -> WAIT_OBJECT_0 | WAIT_TIMEOUT | ... (WaitForSingleObject)
    close_handle: Callable  # handle -> None (CloseHandle)
    spawner: Callable
    shortcut_runner: Callable
    clock: Callable
    sleep: Callable
    out: Callable = _out
    alert: Callable | None = None
    last_error: Callable | None = None  # () -> the Win32 error of the failed OpenProcess (GetLastError)
    last: str = ""
    port_up: Callable | None = None  # port -> bool; None: launch.probe (one loopback connect)
    renew: Callable | None = None  # folder -> None | Refused; None: autostart.renew (the logon entry)
    note: str = ""  # E7CTL1: the line of a start that had to fall back; main shows it in the box


@dataclass(frozen=True)
class Version:
    """What a start opens: a stored copy, or the checkout itself (commit None)."""
    folder: Path
    commit: str | None = None
    tidy: bool = False  # a good new start: old copies may go once it answers


def norm(text) -> str:
    """Case-folded, / and \\ unified, quotes removed; "" for anything that is not a str."""
    if type(text) is not str:
        return ""
    return text.replace('"', "").replace("'", "").replace("/", "\\").lower()


def child_env(environ) -> dict:
    """The launcher's environment: an allow-list (Windows basics and JARVIS_*), so no GIT_* or other
    caller state leaks into JARVIS."""
    return {k: v for k, v in environ.items() if k.upper() in ENV_KEYS or k.upper().startswith("JARVIS_")}


def _say(deps, line):
    deps.last = line
    try:
        deps.out(line)
    except Exception:  # nosec B110 - output is best effort; the exit code and the box still report
        pass


def _call(fn, *args):
    try:
        return fn(*args)
    except Exception:
        return None


def _pid(v) -> bool:
    return type(v) is int and v > 0


def _probe(deps, rec, access):
    """(handle, None): the record's process, its creation time checked on that open handle (the caller
    closes it). (None, None): stale, only when OpenProcess fails with ERROR_INVALID_PARAMETER (no such
    pid) or the pid now belongs to another creation time. (None, reason): ambiguous, anything else."""
    try:
        h = deps.open_process(access, rec.pid)
    except Exception:
        return None, "açılamadı"
    if not h:
        err = _call(deps.last_error) if deps.last_error is not None else None
        if type(err) is not int:
            return None, "hata okunamadı"
        return (None, None) if err == ERROR_INVALID_PARAMETER else (None, f"açılamadı {err}")
    t = _call(deps.process_times, h)
    if type(t) is int and t == rec.create_time:
        return h, None
    _call(deps.close_handle, h)
    return (None, None) if type(t) is int else (None, "zaman okunamadı")


def _belirsiz(deps, rec, why) -> int:
    _say(deps, f"belirsiz {rec.kind} {rec.pid}: {why}")
    return 3


def stop_records(records, deps, *, self_pid, parent_pid, ended=None) -> int | Refused:
    """First probe every record in ORDER (never self_pid or parent_pid, both required real pids, else
    Refused): one ambiguous record refuses with 3 before anything is terminated. Then, in ORDER, terminate
    each matching process through the SAME handle its creation time was checked on; every handle is
    closed. 0 when every live record ended, 4 when one is still alive, 3 when a wait result is neither
    signalled nor timeout (the later records are not touched). ended: the one record wait_window proved
    over; only a record equal to it (pid and creation time) is reported closed and not opened again."""
    if not _pid(self_pid) or not _pid(parent_pid):
        return Refused("self")
    plan = []  # (rec, handle or None); handle None: "atlandı" for self/parent, else "bayat"
    try:
        for rec in sorted(records, key=lambda r: ORDER.index(r.kind)):
            if rec == ended:
                _say(deps, f"kapandı {rec.kind} {rec.pid}")
                continue
            if rec.pid in (self_pid, parent_pid):
                plan.append((rec, None))
                continue
            h, why = _probe(deps, rec, ACCESS)
            if why is not None:
                return _belirsiz(deps, rec, why)
            plan.append((rec, h))
        left = False
        for rec, h in plan:
            if rec.pid in (self_pid, parent_pid):
                _say(deps, f"atlandı {rec.kind} {rec.pid}")
                left = True
                continue
            if not h:
                _say(deps, f"bayat {rec.kind} {rec.pid}")
                continue
            _call(deps.terminate, h)
            w = _call(deps.wait, h, STOP_WAIT_MS)
            if type(w) is int and w == WAIT_OBJECT_0:
                _say(deps, f"durduruldu {rec.kind} {rec.pid}")
            elif type(w) is int and w == WAIT_TIMEOUT:
                _say(deps, f"kalan {rec.kind} {rec.pid}")
                left = True
            else:
                return _belirsiz(deps, rec, f"bekleme {w}")
        return 4 if left else 0
    finally:
        for _, h in plan:
            if h:
                _call(deps.close_handle, h)


def _records(deps, root):
    """The valid records of root, or None after printing the one refusal line."""
    got = run_registry.read_all(root)
    if type(got) is not run_registry.Records:
        _say(deps, f"kayıt geçersiz: {getattr(got, 'file', '')}: {getattr(got, 'reason', '?')}")
        return None
    return got.records


def wait_window(root, deps, pid):
    """The "shell" record of pid once that exact process has ended (at most WINDOW_WAIT_MS), else 3 after
    one line. The handle can only query and wait; the wait is on the handle whose creation time matched."""
    recs = _records(deps, root)
    if recs is None:
        return 3
    rec = next((r for r in recs if r.kind == "shell" and r.pid == pid), None)
    if rec is None:
        _say(deps, f"belirsiz shell {pid}: kayıt yok")
        return 3
    try:
        h = deps.open_process(ALIVE_ACCESS, pid)
    except Exception:
        return _belirsiz(deps, rec, "açılamadı")
    if not h:
        err = _call(deps.last_error) if deps.last_error is not None else None
        if type(err) is int and err == ERROR_INVALID_PARAMETER:
            return rec  # no such pid any more: it closed before this script looked
        return _belirsiz(deps, rec, f"açılamadı {err}")
    try:
        t = _call(deps.process_times, h)
        if type(t) is not int or t != rec.create_time:
            return _belirsiz(deps, rec, "başka süreç" if type(t) is int else "zaman okunamadı")
        w = _call(deps.wait, h, WINDOW_WAIT_MS)
        if type(w) is int and w == WAIT_OBJECT_0:
            return rec
        return _belirsiz(deps, rec, "pencere kapanmadı" if type(w) is int and w == WAIT_TIMEOUT
                         else f"bekleme {w}")
    finally:
        _call(deps.close_handle, h)


def stop(root, deps, *, self_pid, parent_pid, ended=None) -> int:
    recs = _records(deps, root)
    if recs is None:
        return 3
    if not recs:
        _say(deps, "kayıt yok")
        return 0
    code = stop_records(recs, deps, self_pid=self_pid, parent_pid=parent_pid, ended=ended)
    if type(code) is Refused:
        _say(deps, "süreç kimliği yok")
        return 1
    return code


def _alive(deps, rec) -> bool | str:
    """True: the recorded process still runs (same creation time on one handle, not yet signalled).
    False: stale or exited. A str: the reason the state is ambiguous."""
    h, why = _probe(deps, rec, ALIVE_ACCESS)
    if not h:
        return False if why is None else why
    try:
        w = _call(deps.wait, h, 0)
        if type(w) is int and w in (WAIT_TIMEOUT, WAIT_OBJECT_0):
            return w == WAIT_TIMEOUT
        return f"bekleme {w}"
    finally:
        _call(deps.close_handle, h)


def _states(deps, recs):
    """[(rec, alive)] in ORDER, or None after printing the one "belirsiz" line of the first ambiguous record."""
    got = []
    for rec in sorted(recs, key=lambda r: ORDER.index(r.kind)):
        a = _alive(deps, rec)
        if type(a) is str:
            _belirsiz(deps, rec, a)
            return None
        got.append((rec, a))
    return got


def _version(root, rec):
    """E7FRESH1: (the commit the live service rec recorded or None, app_version.SAME | OLD | UNKNOWN)."""
    running = app_version.read_running(root, rec.pid, rec.create_time)
    known = type(running) is app_version.Running
    return running.commit if known else None, app_version.compare(running, app_version.read_commit(root))


def _version_text(root, rec) -> str:
    """What status adds to the line of a live service; "" when it recorded no version."""
    commit, state = _version(root, rec)
    if commit is None:
        return ""
    word = {app_version.SAME: "", app_version.OLD: " eski"}.get(state, " karşılaştırılamadı")
    return f" sürüm {commit[:SHORT]}{word}"


def _live_service(deps, recs) -> bool | None:
    """Every record probed (fail closed): None when one is ambiguous, else whether a service_host lives."""
    got = _states(deps, recs)
    return None if got is None else any(r.kind == "service_host" and a for r, a in got)


def _usable(root, copy, tidy=False) -> Version | None:
    """The stored copy as a Version when its marker names root as its home: the launcher refuses any other."""
    home = app_home.find(copy.folder)
    if type(home) is app_home.Home and home.path == Path(root):  # no marker: path is the copy itself
        return Version(Path(copy.folder), copy.commit, tidy)
    return None


def _stored(root, commit) -> Version | None:
    """The undamaged stored copy of commit, else None."""
    got = app_store.check_copy(Path(root) / STORE, commit, extra=app_release.EXTRA)
    return _usable(root, got) if type(got) is app_store.AppCopy else None


def _last(root) -> Version:
    """The version that is active now when its copy is whole, else the checkout."""
    now = app_switch.read(Path(root) / SWITCH)
    active = now.active if type(now) is app_switch.State else None
    return (_stored(root, active) if active else None) or Version(Path(root))


def _on_main(root) -> bool:
    try:
        with open(Path(root) / ".git" / "HEAD", "rb", buffering=0) as src:
            raw = src.read(HEAD_CAP + 1)  # one byte over the cap shows a file that is too big
            return len(raw) <= HEAD_CAP and raw.rstrip(b"\r\n") == MAIN
    except OSError:  # no checkout of its own (.git is a file in a worktree)
        return False


def _logon(root, deps):
    """The step app_release runs on every folder it hands out: the marker that names root as the home, then
    the logon entry."""
    def step(folder):
        got = app_home.write(folder, home=root)
        return got if type(got) is app_home.Refused else (deps.renew or autostart.renew)(folder)
    return step


def _fall_back(root, deps, why) -> Version:
    """The last good version, and the one line that says so (why: a reason word, never a path or a text)."""
    version = _last(root)
    where = f"son sağlam sürüm ({version.commit[:SHORT]})" if version.commit else "ana klasördeki kod"
    deps.note = f"yeni sürüm hazırlanamadı ({why}); {where} açılıyor"
    _say(deps, deps.note)
    return version


def _pick(root, deps) -> Version:
    """E7CTL1: what a cold start opens. On main: the newest commit as a stored copy, else the last good one."""
    if not _on_main(root):
        version = _last(root)
        if version.commit:
            _say(deps, f"ana klasör main dalında değil; kayıtlı sürüm açılıyor ({version.commit[:SHORT]})")
        return version
    try:
        (Path(root) / STORE).mkdir(parents=True, exist_ok=True)
        head = app_version.read_commit(root)
        if type(head) is not app_version.Commit:
            return _fall_back(root, deps, head.reason)
        got = app_release.newest(Path(root), Path(root) / STORE, Path(root) / SWITCH, head.sha, wait=LOCK_WAIT,
                                 logon=_logon(root, deps), clock=deps.clock, sleep=deps.sleep)
        if type(got) is not app_release.Ready:
            return _fall_back(root, deps, got.reason)
        why = got.kept_because
        if why is not None and why not in STAYS:
            return _fall_back(root, deps, why)
        version = _usable(root, got, tidy=got.logon is None)
        if version is None:
            return _fall_back(root, deps, got.logon or "marker")
    except Exception as exc:  # no room, a locked file: JARVIS still opens
        return _fall_back(root, deps, type(exc).__name__)
    if got.logon is not None:
        _say(deps, f"oturum açılışı kaydı yenilenemedi ({got.logon})")
    if why is not None:
        _say(deps, HELD_LINE)
    return version


def _answers(root, deps, commit) -> bool:
    """Whether the recorded live service says it runs commit and its port answers, within START_WAIT."""
    deadline = deps.clock() + START_WAIT
    while True:
        got = _states(deps, _records(deps, root) or ())
        live = [r for r, a in got or () if r.kind == "service_host" and a]
        if live and _version(root, live[0])[0] == commit and _port(root, deps) is not None:
            return True
        if deps.clock() >= deadline:
            return False
        deps.sleep(POLL)


def _tidy(root, deps) -> None:
    """Old copies go (app_release keeps the newest 3, the open one and the one before it); never an exit code."""
    got = app_release.tidy(Path(root) / STORE, Path(root) / SWITCH, wait=LOCK_WAIT, clock=deps.clock,
                           sleep=deps.sleep)
    if type(got) is not app_release.Tidied:
        _say(deps, f"eski sürümler temizlenemedi ({got.reason})")
        return
    if got.stuck:
        _say(deps, f"silinemeyen eski sürüm: {len(got.stuck)}")
    if got.leftovers_stuck:
        _say(deps, f"silinemeyen yarım klasör: {len(got.leftovers_stuck)}")


def _spawn(deps, root, version=None) -> int:
    """The launcher out of version's folder (None: the checkout), always with root as the home."""
    argv = [sys.executable, "-m", "jarvis.face.launch", "--root", str(root)]
    stored = version is not None and version.commit is not None
    if _call(deps.spawner, argv, *((str(version.folder), app_release.ENV) if stored else (str(root),))) is not True:
        _say(deps, "başlatılamadı")
        return 6
    return 0


def _poll(root, deps) -> int:
    """A live service_host record within START_WAIT (injected clock and sleep) -> 0, else 5 (3: invalid),
    or 7 when the port answers by then but its holder has no record (its registration failed)."""
    deadline = deps.clock() + START_WAIT
    while True:
        recs = _records(deps, root)
        if recs is None:
            return 3
        live = _live_service(deps, recs)
        if live is None:
            return 3
        if live:
            _say(deps, "açıldı")
            return 0
        if deps.clock() >= deadline:
            if _unrecorded(root, deps):
                return 7
            _say(deps, "servis açılmadı")
            return 5
        deps.sleep(POLL)


def lock_pid(lock):
    """SVCCTL4: the pid that the service lock file names, else None. Read-only and capped: strict ASCII
    text that starts with {"pid": <digits> and "," or "}"; no other field is read (the lock text outlives
    a dead holder)."""
    try:
        with open(Path(lock), "rb", buffering=0) as src:  # unbuffered: a buffer would read past the cap
            raw = src.read(LOCK_CAP + 1)  # one byte over the cap shows a file that is too big
        found = LOCK_PID.match(raw.decode("ascii")) if len(raw) <= LOCK_CAP else None
    except Exception:
        return None
    return int(found.group(1)) or None if found else None


def unrecorded_line(lock) -> str:
    """SVCCTL4: the one line naming a port holder no live service_host record covers."""
    pid = lock_pid(lock)
    return UNRECORDED if pid is None else f"{UNRECORDED} (pid {pid})"


def _port(root, deps) -> int | None:
    """The service port of root when it answers, else None."""
    cfg = _call(launch.service_config.load, str(Path(root).resolve() / "talk" / "state" / "service.json"))
    if type(cfg) is not launch.service_config.ServiceConfig:
        return None
    return cfg.port if _call(deps.port_up or launch.probe, cfg.port) is True else None


def _unrecorded(root, deps) -> bool:
    """SVCCTL4: called with no live recorded service_host. True after one line when the service port
    still answers; that holder is never opened, signalled or ended (K254: only recorded processes)."""
    if _port(root, deps) is None:
        return False
    _say(deps, unrecorded_line(Path(root) / LOCK))
    return True


def _old_line(root) -> str:
    """After geri the left version is held: a restart would not open it, so OLD_LINE would be wrong."""
    now, head = app_switch.read(Path(root) / SWITCH), app_version.read_commit(root)
    held = now.held if type(now) is app_switch.State else None
    return HELD_LINE if held and type(head) is app_version.Commit and held == head.sha else OLD_LINE


def start(root, deps, version=None) -> int:
    """A live recorded service gets only the launcher (its window, out of the same version), and one more line
    when it is older than the checkout; an unrecorded port holder gets one line and exit 7 (nothing started);
    otherwise a cold start of version (None: _pick), a poll, and the old copies go once it answers."""
    recs = _records(deps, root)
    if recs is None:
        return 3
    got = _states(deps, recs)
    if got is None:
        return 3
    live = [r for r, a in got if r.kind == "service_host" and a]
    if live:
        _say(deps, "zaten çalışıyor")
        commit, state = _version(root, live[0])
        if state == app_version.OLD:
            _say(deps, _old_line(root))
        return _spawn(deps, root, _stored(root, commit) if commit else None)
    if _unrecorded(root, deps):
        return 7
    version = version or _pick(root, deps)
    code = _spawn(deps, root, version) or _poll(root, deps)
    if code == 0 and version.tidy and _answers(root, deps, version.commit):
        _tidy(root, deps)
    return code


def back(root, deps, window=None, self_pid=None, parent_pid=None) -> int:
    """E7CTL1: the one way back (the tray entry and the Start menu link run it as the command geri). 0: the
    version before this one is open; 8: there is none or it cannot open; else the code of the step that
    failed. Code only: data, talk and the logon entry stay with root."""
    now = app_switch.read(Path(root) / SWITCH)
    previous = now.previous if type(now) is app_switch.State else None
    if previous is None:
        _say(deps, "önceki sürüm yok, bir şey değişmedi")
        return 8
    if _stored(root, previous) is None:
        _say(deps, "önceki sürüm bozuk, bir şey değişmedi")
        return 8
    code = _end(root, deps, window, self_pid, parent_pid)
    if code:
        return code
    got = app_release.back(Path(root) / STORE, Path(root) / SWITCH, wait=LOCK_WAIT, logon=_logon(root, deps),
                           clock=deps.clock, sleep=deps.sleep)
    version = _usable(root, got) if type(got) is app_release.Ready else None
    if version is not None:
        if got.logon is not None:
            _say(deps, f"oturum açılışı kaydı yenilenemedi ({got.logon})")
        _say(deps, f"önceki sürüm açılıyor ({version.commit[:SHORT]})")
        return start(root, deps, version)
    code = start(root, deps, _last(root))
    if code:
        return code
    _say(deps, f"önceki sürüme dönülemedi ({getattr(got, 'reason', 'marker')}); eldeki sürüm açık")
    return 8


def _end(root, deps, window, self_pid, parent_pid) -> int:
    """stop, after the window that asked has closed itself."""
    ended = wait_window(root, deps, window) if window else None
    if type(ended) is int:
        return ended
    return stop(root, deps, ended=ended, self_pid=os.getpid() if self_pid is None else self_pid,
                parent_pid=os.getppid() if parent_pid is None else parent_pid)


def status(root, deps) -> int:
    recs = _records(deps, root)
    if recs is None:
        return 3
    got = _states(deps, recs)
    if got is None:
        return 3
    if not recs:
        _say(deps, "kayıt yok")
    for rec, a in got:
        extra = _version_text(root, rec) if a and rec.kind == "service_host" else ""
        _say(deps, f"{rec.kind} {rec.pid} {'canlı' if a else 'bayat'}{extra}")
    if not any(r.kind == "service_host" and a for r, a in got) and _unrecorded(root, deps):
        return 7
    return 0


USAGE = ("kullanım: jarvis_ctl.py {start|stop|restart|geri|status|install-shortcuts} [--root R]"
         " [--from-window PID]")
OUT_CAP = 1024 * 1024  # bytes of shortcut-script stdout read at most
LINK_CAP = 1024 * 1024  # bytes of a link that is already there; a real one has a few thousand


def parse_argv(argv):
    """[cmd] or [cmd, "--root", R] -> (cmd, resolved R); R must hold jarvis/face/launch.py. stop,
    restart and geri also take a last "--from-window" PID -> (cmd, R, pid)."""
    if type(argv) not in (list, tuple) or any(type(a) is not str for a in argv):
        return Refused("argv")
    window = ()
    if len(argv) in (3, 5) and argv[-2] == "--from-window":
        if argv[0] not in MENU_CMDS or not re.fullmatch(r"[1-9][0-9]{0,9}", argv[-1]) or int(argv[-1]) > 0xFFFFFFFF:
            return Refused("argv")
        window, argv = (int(argv[-1]),), argv[:-2]
    if len(argv) not in (1, 3) or argv[0] not in CMDS:
        return Refused("argv")
    if len(argv) == 3 and (argv[1] != "--root" or not argv[2] or "\x00" in argv[2]):
        return Refused("argv")
    try:
        root = Path(argv[2]).resolve() if len(argv) == 3 else REPO
        ok = (root / "jarvis" / "face" / "launch.py").is_file()
    except Exception:
        return Refused("root")
    return (argv[0], root, *window) if ok else Refused("root")


def _psq(s) -> str:
    """A PowerShell single-quoted literal: every quote PowerShell reads as ' is doubled."""
    return "'" + "".join(c * 2 if c in PS_QUOTES else c for c in s) + "'"


def _wq(s) -> str:
    """A Windows argv token in double quotes (trailing backslashes doubled so the quote stays closing)."""
    return '"' + re.sub(r"(\\+)$", r"\1\1", s) + '"'


def link_args(root, cmd) -> str:
    return _wq(root.rstrip("\\") + "\\scripts\\jarvis_ctl.py") + " " + cmd + " --root " + _wq(root)


def _bad(v) -> bool:
    if type(v) is not str or not v or any(c in v for c in '"\x00\r\n'):
        return True
    try:
        v.encode("utf-16-le")
    except Exception:  # a lone surrogate
        return True
    return False


# APPID1: WScript.Shell cannot write System.AppUserModel.ID; this sets it through the link's property store.
LINK_ID_CS = (
    "using System; using System.Runtime.InteropServices; public static class JarvisLinkId { "
    "[StructLayout(LayoutKind.Sequential, Pack=4)] struct Key { public Guid F; public uint P; } "
    "[StructLayout(LayoutKind.Sequential)] struct Var { public ushort T, A, B, C; public IntPtr V, W; } "
    '[ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)] '
    "interface IStore { void GetCount(out uint n); void GetAt(uint i, out Key k); void GetValue(ref Key k, out Var v); "
    "void SetValue(ref Key k, ref Var v); void Commit(); } "
    '[DllImport("shell32.dll", CharSet=CharSet.Unicode, PreserveSig=false)] static extern void '
    "SHGetPropertyStoreFromParsingName(string p, IntPtr c, int f, ref Guid i, out IStore s); "
    "public static void Set(string path, string id) { "
    'Guid iid = typeof(IStore).GUID; IStore s; Key k; k.F = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"); k.P = 5; '
    "SHGetPropertyStoreFromParsingName(path, IntPtr.Zero, 2, ref iid, out s); "
    "Var v = new Var(); v.T = 31; v.V = Marshal.StringToCoTaskMemUni(id); "
    "try { s.SetValue(ref k, ref v); s.Commit(); } "
    "finally { Marshal.FreeCoTaskMem(v.V); Marshal.ReleaseComObject(s); } } }")


def shortcut_script(root, target, icon=None):
    """The PowerShell text that writes the LINKS (start on the Desktop, MENU_CMDS in the Start menu folder
    MENU) and lists other Desktop .lnk files naming root. A Desktop link that is the start command under another
    name is kept as it is (KEPT) instead of a second one; a link named JARVIS that is anything else, such as the
    old application, is only named (SPARE). A Desktop link with exactly a MENU_CMDS name is
    moved into MENU first, under a free name, so nothing is deleted or overwritten by the move. WScript.Shell
    takes a path through the ANSI code page, so it only sees a temporary ASCII name in the link's own folder (a
    copy of the link that is there, at most LINK_CAP bytes): that file is saved, gets APP_ID (a failed id keeps
    the link and prints NOID) and takes the real name in one step. Move-Item -Force would delete the old link
    first; MoveFile with overwrite is one MoveFileEx call, so a stop at any point leaves the old or the new link.
    A failure on the way leaves the old link and removes the file. Pure; Refused for a value with a double quote,
    NUL, CR/LF or a lone surrogate."""
    if any(_bad(v) for v in (root, target)) or (icon is not None and _bad(icon)):
        return Refused("shortcut")
    lines = ["$ErrorActionPreference='Stop'", "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8",
             "$d=[Environment]::GetFolderPath('Desktop')", "if(-not $d){throw 'no desktop'}",
             "$p=[Environment]::GetFolderPath('Programs')", "if(-not $p){throw 'no start menu'}",
             f"$m=Join-Path $p {_psq(MENU)}",
             "if(-not (Test-Path -LiteralPath $m)){[void](New-Item -ItemType Directory -Path $m)}",
             "$w=New-Object -ComObject WScript.Shell",
             "[void][Reflection.Assembly]::Load('Microsoft.VisualBasic, Version=10.0.0.0, Culture=neutral, "
             "PublicKeyToken=b03f5f7f11d50a3a')",   # part of .NET 4, as Windows PowerShell 5.1 is
             f"try {{ Add-Type -TypeDefinition {_psq(LINK_ID_CS)} }} catch {{}}",  # no type: each Set below says NOID
             "$own=@(" + ",".join(_psq(n) for n, _ in LINKS) + ")",
             "$e=(New-Object -ComObject Shell.Application).NameSpace($d)",  # reads a link under any Unicode name
             "$x={param($v) $v.ToLowerInvariant().Replace('/','\\').Replace('\"','').Replace(\"'\",'')}",
             "$y={param($v) $l=$e.ParseName($v).GetLink; & $x ($l.Path+' '+$l.Arguments)}",
             f"$r=(& $x {_psq(root)}).TrimEnd('\\'); $g=$null",
             f"$a=(& $x {_psq(target)})+' '+$r+'\\scripts\\jarvis_ctl.py start --root '+$r",
             "Get-ChildItem -LiteralPath $d -Filter *.lnk | Where-Object { $own -notcontains $_.Name } | "
             "ForEach-Object { try { if((& $y $_.Name) -ceq $a){$g=$_.FullName} } catch {} }",
             # once, not per link: the script has to fit the command line
             "$c={ if(Test-Path -LiteralPath $f){$q=[IO.File]::OpenRead($f); $z=$q.Length; $q.Close(); "
             f"if($z -gt {LINK_CAP}){{throw 'link size'}}; "
             "$k=[IO.File]::GetAttributes($f); Copy-Item -LiteralPath $f -Destination $t} }"]
    for name, cmd in LINKS:
        if cmd == "start":  # his own name for the start link stays, without a second link beside it
            lines.append("if($g -and -not (Test-Path -LiteralPath (Join-Path $d $own[0]))){'KEPT '+$g}else{$g=$null")
        at = "$m" if cmd in MENU_CMDS else "$d"
        if cmd in MENU_CMDS:
            lines += [f"$o=Join-Path $d {_psq(name)}; $n=Join-Path $m {_psq(name)}; $i=2",
                      "if(Test-Path -LiteralPath $o){while(Test-Path -LiteralPath $n){$n=Join-Path $m ("
                      f"{_psq(name[:-4] + ' (')}+$i+').lnk'); $i++}}; "
                      "Move-Item -LiteralPath $o -Destination $n; 'MOVED '+$n}"]
        lines += [f"$f=Join-Path {at} {_psq(name)}; "
                  f"$t=Join-Path {at} ('j-'+[guid]::NewGuid().ToString('N').Substring(0,8)+'.lnk'); $k=$null",
                  "try { . $c",
                  "$s=$w.CreateShortcut($t)", f"$s.TargetPath={_psq(target)}",
                  f"$s.Arguments={_psq(link_args(root, cmd))}", f"$s.WorkingDirectory={_psq(root)}"]
        if icon is not None:
            lines.append(f"$s.IconLocation={_psq(icon + ',0')}")
        lines += ["$s.Save()", f"try {{ [JarvisLinkId]::Set($t, {_psq(APP_ID)}) }} catch {{ 'NOID' }}",
                  # a scanner may hold the new file for a moment: ten tries, then the old link stays
                  "for($i=1;;$i++){try{[Microsoft.VisualBasic.FileIO.FileSystem]::MoveFile($t,$f,$true); break}"
                  "catch{if($i -ge 10){throw}; Start-Sleep -Milliseconds 100}}; 'SHORTCUT '+$f",
                  "} finally { if($null -ne $k){[IO.File]::SetAttributes($f,$k)}",
                  "if(Test-Path -LiteralPath $t){Remove-Item -LiteralPath $t -Force} }"]
        if cmd == "start":
            lines.append("}")
    lines += ["Get-ChildItem -LiteralPath $d -Filter *.lnk | "
              "Where-Object { $own -notcontains $_.Name -and $_.FullName -cne $g } | ForEach-Object { $t=''; "
              "try { $t=& $y $_.Name } catch {}; if($_.BaseName -eq 'JARVIS' -and $t -cne $a){'SPARE '+$_.FullName}"
              "elseif($t.Contains($r)){'OTHER '+$_.FullName} }"]
    return "\n".join(lines) + "\n"


def target_exe() -> str:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w) if w.is_file() else str(exe)


def _ps_lines(res):
    """(rc, stdout bytes) -> lines; None unless rc 0 and capped strict UTF-8."""
    if type(res) is not tuple or len(res) != 2 or type(res[0]) is not int or res[0] != 0:
        return None
    if type(res[1]) is not bytes or len(res[1]) > OUT_CAP:
        return None
    try:
        # not splitlines(): a link's name may hold U+0085 or U+2028, never CR or LF
        return res[1].decode("utf-8").lstrip("\ufeff").replace("\r\n", "\n").removesuffix("\n").split("\n")
    except Exception:
        return None


def install(root, deps) -> int:
    ico = root / "jarvis" / "ui" / "qml" / "assets" / "app.ico"
    script = shortcut_script(str(root), target_exe(), str(ico) if ico.is_file() else None)
    lines = None if type(script) is Refused else _ps_lines(_call(deps.shortcut_runner, script))
    links = [ln[9:] for ln in lines or () if ln.startswith("SHORTCUT ")]
    kept = [ln[5:] for ln in lines or () if ln.startswith("KEPT ")]
    if len(links) + len(kept) != len(LINKS):
        _say(deps, "kısayollar kurulamadı")
        return 6
    for ln in lines:
        if ln.startswith("MOVED "):
            _say(deps, "taşındı: " + ln[6:])
    for path in links:
        _say(deps, "kısayol: " + path)
    for path in kept:
        _say(deps, "kısayol zaten var, korundu: " + path)
    if "NOID" in lines:
        _say(deps, "kısayola görev çubuğu kimliği yazılamadı; sabitlenen simge pencereyle birleşmez")
    for ln in lines:
        if ln.startswith("OTHER "):
            _say(deps, "R'yi açan başka kısayol: " + ln[6:])
        elif ln.startswith("SPARE "):
            _say(deps, "JARVIS adlı başka kısayol, dokunulmadı: " + ln[6:])
    return 0


def spawn(argv, cwd, extra=()) -> bool:
    """Detached, no window, own process group, allow-listed env plus the extra pairs: the launcher outlives
    this script."""
    subprocess.Popen(argv, cwd=cwd, shell=False, stdin=subprocess.DEVNULL,  # nosec B603
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=child_env(os.environ) | dict(extra),
                     creationflags=NO_WINDOW | NEW_GROUP, close_fds=True)
    return True


def run_ps(script):
    b64 = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", b64],  # nosec B603 B607
                       capture_output=True, timeout=120, shell=False, creationflags=NO_WINDOW)
    return (r.returncode, r.stdout)


def _box(line):
    import ctypes
    ctypes.windll.user32.MessageBoxW(None, str(line), "JARVIS", 0x10)


def _windowless() -> bool:
    return sys.stdout is None or Path(sys.executable).name.lower() == "pythonw.exe"


def _windows() -> bool:
    return os.name == "nt"


def default_deps() -> Deps | Refused:
    """The real Win32 calls through a private kernel32 (argtypes never leak); Refused("os") elsewhere."""
    if not _windows():
        return Refused("os")
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k.GetProcessTimes.restype = wintypes.BOOL
    k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.TerminateProcess.restype = wintypes.BOOL
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL

    def times(h):
        ft = [wintypes.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(h, *(ctypes.byref(f) for f in ft)):
            return None
        return (ft[0].dwHighDateTime << 32) | ft[0].dwLowDateTime

    return Deps(lambda access, pid: k.OpenProcess(access, False, pid), times,
                lambda h: bool(k.TerminateProcess(h, 1)), k.WaitForSingleObject, k.CloseHandle,
                spawn, run_ps, time.monotonic, time.sleep, alert=_box if _windowless() else None,
                last_error=ctypes.get_last_error)


def run(argv, deps, self_pid=None, parent_pid=None) -> int:
    parsed = parse_argv(argv)
    if type(parsed) is Refused:
        _say(deps, USAGE if parsed.reason == "argv" else "kök geçersiz")
        return 2
    cmd, root, *window = parsed
    if cmd == "install-shortcuts":
        return install(root, deps)
    if cmd == "status":
        return status(root, deps)
    if cmd == "start":
        return start(root, deps)
    if cmd == "geri":
        return back(root, deps, window[0] if window else None, self_pid, parent_pid)
    code = _end(root, deps, window[0] if window else None, self_pid, parent_pid)
    return code or (start(root, deps) if cmd == "restart" else 0)


def main(argv=None, deps=None) -> int:
    """Never raises. A non-zero exit and the line of a fallback go to deps.alert (pythonw: one message box)."""
    try:
        deps = deps if deps is not None else default_deps()
    except Exception:
        return 1
    if type(deps) is Refused:
        _out("yalnız Windows")
        return 2
    try:
        code = run(sys.argv[1:] if argv is None else argv, deps)
    except Exception:
        _say(deps, "beklenmeyen hata")
        code = 1
    if (code != 0 or deps.note) and deps.alert is not None:
        _call(deps.alert, (deps.last if code else deps.note) or f"çıkış {code}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
