"""SVCCTL3: scripts/jarvis_ctl.py - stop/start/restart/status through the run registry, shortcuts, box.

Fakes only: every OpenProcess/GetProcessTimes/TerminateProcess/WaitForSingleObject/CloseHandle call goes
to the World below, so no real process is opened, terminated or spawned; nothing is written to the
Desktop; each registry lives in its own temp root. The clock and sleep are injected.
"""
import base64
import contextlib
import dataclasses
import inspect
import io
import json
import os
import re
import runpy
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each, narrow_stdout

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import jarvis_ctl as C  # noqa: E402
from jarvis import app_release  # noqa: E402
from jarvis import run_registry as R  # noqa: E402

SELF, PARENT = 90000, 90001
RELEASE_LINK = "JARVIS" + ".lnk"
TMP = None


def setUpModule():
    global TMP
    TMP = tempfile.mkdtemp(prefix="svcctl3 ")


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def make_root(name="my jarvis şı", ico=False):
    root = Path(TMP) / name
    (root / "jarvis" / "face").mkdir(parents=True, exist_ok=True)
    (root / "jarvis" / "face" / "launch.py").write_text("", encoding="utf-8")
    if ico:
        (root / "jarvis" / "ui" / "qml" / "assets").mkdir(parents=True, exist_ok=True)
        (root / "jarvis" / "ui" / "qml" / "assets" / "app.ico").write_bytes(b"\0")
    return C.parse_argv(["status", "--root", str(root)])[1]


TURKISH = "r ş "


def fresh(prefix="r s "):
    """A root of its own, so no two tests share a registry. ASCII by default (E7CTL1FIX2): a start of the checkout
    asks the port, and launch.py refuses the config of a root that is not ASCII; TURKISH where no port counts."""
    return make_root(Path(tempfile.mkdtemp(prefix=prefix, dir=TMP)).name)


NO_SERVICE = set()  # E7CTL1FIX2: (pid, creation time) recorded as a window or a watcher
# The port of a World answers while a process lives that the command found in its records and that is none of these.


def rec(root, kind, pid, ct):
    got = R.register(root, kind, pid=pid, create_time=ct)
    if type(got) is not R.Ok:
        raise AssertionError(got)
    (NO_SERVICE.discard if kind == "service_host" else NO_SERVICE.add)((pid, ct))


def put(root, name, data):
    folder = Path(os.path.realpath(root)) / "build" / "run"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(data)


def body(root, kind, pid, ct, **kw):
    out = {"schema": 1, "kind": kind, "pid": pid, "create_time": ct, "root": os.path.realpath(root)}
    out.update(kw)
    return json.dumps(out).encode("utf-8")


class Handle:
    def __init__(self, pid, access):
        self.pid, self.access, self.timed, self.closed = pid, access, False, False


class World:
    """The Win32 calls jarvis_ctl makes, over a fake process table {pid: create_time}.

    jarvis_ctl swallows exceptions raised by deps, so a misuse is recorded in errors (asserted empty):
    a call on a handle this world did not hand out, or already closed; a terminate before the creation
    time was read on that same handle, or through a handle opened without TERMINATE."""

    def __init__(self, procs=None, stubborn=(), denied=()):
        self.procs = {pid: [ct, True] for pid, ct in (procs or {}).items()}
        self.stubborn, self.denied = set(stubborn), set(denied)
        self.errors, self.opened, self.handles, self.events, self.waits = [], [], [], [], []
        self.spawns, self.lines, self.alerts, self.slept, self.extras = [], [], [], [], []
        self.t, self.on_spawn, self.on_sleep, self.err = 0.0, None, None, None

    def open_process(self, access, pid):
        self.opened.append((access, pid))
        if pid in self.denied:  # a live process this user may not open
            self.err = 5
            return 0
        if pid not in self.procs or not self.procs[pid][1]:
            self.err = C.ERROR_INVALID_PARAMETER  # what OpenProcess reports for a pid that does not exist
            return 0
        h = Handle(pid, access)
        self.handles.append(h)
        return h

    def _mine(self, h, what):
        if not any(x is h for x in self.handles) or h.closed:
            self.errors.append((what, "not an open handle of this world"))
            return False
        return True

    def process_times(self, h):
        if not self._mine(h, "times"):
            return None
        h.timed = True
        return self.procs[h.pid][0]

    def terminate(self, h):
        if not self._mine(h, "terminate"):
            return False
        if not h.timed or not h.access & C.TERMINATE:
            self.errors.append(("terminate unchecked", h.pid))
        self.events.append(("terminate", h.pid))
        if h.pid not in self.stubborn:
            self.procs[h.pid][1] = False
        return True

    def wait(self, h, ms):
        if not self._mine(h, "wait"):
            return None
        self.waits.append(ms)
        return C.WAIT_TIMEOUT if self.procs[h.pid][1] else C.WAIT_OBJECT_0

    def close_handle(self, h):
        if self._mine(h, "close"):
            h.closed = True

    def spawner(self, argv, cwd, extra=()):
        self.spawns.append((argv, cwd))
        self.extras.append(extra)                     # E7CTL1: what a stored copy gets besides child_env
        self.events.append(("spawn",))
        if self.on_spawn:
            self.on_spawn()
        return True

    def shortcut_runner(self, script):
        return None

    def clock(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s
        if self.on_sleep:
            self.on_sleep()

    def deps(self, **kw):
        d = C.Deps(self.open_process, self.process_times, self.terminate, self.wait, self.close_handle,
                   self.spawner, self.shortcut_runner, self.clock, self.sleep, out=self.lines.append,
                   alert=self.alerts.append, last_error=lambda: self.err,
                   port_up=lambda _port: any(p[1] and (pid, p[0]) not in NO_SERVICE and any(pid == o for _, o in self.opened)
                                              for pid, p in self.procs.items()),  # SVCCTL4: never a real port probe
                   port_pid=lambda _port: None,  # VXBACK1FIX3: never the real TCP table
                   renew=lambda _folder: None)   # E7CTL1: never the real logon entry
        for k, v in kw.items():
            setattr(d, k, v)
        return d

    def terminated(self):
        return [e[1] for e in self.events if e[0] == "terminate"]


class StopTests(unittest.TestCase):
    def setUp(self):
        self.rt = fresh(TURKISH)

    def stop(self, w, rt=None, **kw):
        return C.run(["stop", "--root", str(rt or self.rt)], w.deps(**kw), self_pid=SELF, parent_pid=PARENT)

    def test_order_and_same_handle(self):
        rec(self.rt, "launch", 103, 3003)
        rec(self.rt, "watch", 102, 2002)
        rec(self.rt, "service_host", 101, 1001)
        w = World({101: 1001, 102: 2002, 103: 3003})
        self.assertEqual(self.stop(w), 0)
        self.assertEqual(w.lines, ["durduruldu service_host 101", "durduruldu watch 102", "durduruldu launch 103"])
        self.assertEqual(w.opened, [(C.ACCESS, 101), (C.ACCESS, 102), (C.ACCESS, 103)])
        self.assertEqual(C.ACCESS, 0x1000 | 0x0001 | 0x00100000)
        self.assertEqual(w.terminated(), [101, 102, 103])
        self.assertEqual(w.waits, [C.STOP_WAIT_MS] * 3)
        self.assertTrue(all(h.closed and h.timed for h in w.handles))
        self.assertEqual((len(w.handles), w.errors), (3, []))

    def test_open_failure_is_stale(self):
        rec(self.rt, "watch", 102, 2002)
        w = World()  # no such process any more
        self.assertEqual(self.stop(w), 0)
        self.assertEqual((w.lines, w.opened, w.terminated(), w.errors), (["bayat watch 102"], [(C.ACCESS, 102)], [], []))

        def boom(access, pid):
            raise OSError("access denied")
        w = World({102: 2002})
        self.assertEqual(self.stop(w, open_process=boom), 3)  # SVCCTL3FIX: a raising open is not proof of absence
        self.assertEqual((w.lines, w.terminated()), (["belirsiz watch 102: açılamadı"], []))

    def test_create_time_mismatch_is_stale_and_kills_nothing(self):
        rec(self.rt, "service_host", 101, 1001)
        w = World({101: 9999})  # the pid now belongs to another process
        self.assertEqual(self.stop(w), 0)
        self.assertEqual((w.lines, w.terminated(), w.errors), (["bayat service_host 101"], [], []))
        self.assertTrue(w.handles[0].closed)
        w = World({101: 1001})
        self.assertEqual(self.stop(w, process_times=lambda h: None), 3)  # SVCCTL3FIX: unreadable time is belirsiz
        self.assertEqual((w.lines, w.terminated()), (["belirsiz service_host 101: zaman okunamadı"], []))
        self.assertTrue(w.handles[0].closed)

    def test_one_invalid_record_kills_nothing(self):
        rec(self.rt, "service_host", 101, 1001)
        put(self.rt, "watch.json", body(self.rt, "watch", 102, 2002, extra=1))
        w = World({101: 1001, 102: 2002})
        self.assertEqual(self.stop(w), 3)
        self.assertEqual((w.lines, w.opened, w.terminated()), (["kayıt geçersiz: watch.json: keys"], [], []))

    def test_self_and_parent_are_never_touched(self):
        rec(self.rt, "service_host", SELF, 1001)
        rec(self.rt, "watch", PARENT, 2002)
        w = World({SELF: 1001, PARENT: 2002})
        self.assertEqual(self.stop(w), 4)
        self.assertEqual(w.lines, [f"atlandı service_host {SELF}", f"atlandı watch {PARENT}"])
        self.assertEqual((w.opened, w.terminated()), ([], []))

    def test_missing_self_pid_is_refused(self):
        rec(self.rt, "watch", 102, 2002)
        w = World({102: 2002})
        recs = C._records(w.deps(), self.rt)
        for bad in (None, True, 0, -1, "5", 1.5):
            with self.subTest(bad=bad):
                self.assertEqual(C.stop_records(recs, w.deps(), self_pid=bad, parent_pid=PARENT), C.Refused("self"))
                self.assertEqual(C.stop_records(recs, w.deps(), self_pid=SELF, parent_pid=bad), C.Refused("self"))
        self.assertEqual(C.stop(self.rt, w.deps(), self_pid=None, parent_pid=PARENT), 1)
        self.assertEqual(w.lines[-1], "süreç kimliği yok")
        self.assertEqual((w.opened, w.terminated()), ([], []))

    def test_unrecorded_processes_are_never_touched(self):
        # K188 NEVER pin: a lane/worktree python, notepad on a jarvis path and a foreign interpreter have no record
        rec(self.rt, "watch", 102, 2002)
        w = World({102: 2002, 4242: 1, 4243: 2, 4244: 3})
        self.assertEqual(self.stop(w), 0)
        self.assertEqual(([p for _, p in w.opened], w.terminated()), ([102], [102]))
        self.assertEqual({p: alive for p, (_, alive) in w.procs.items()},
                         {102: False, 4242: True, 4243: True, 4244: True})
        w = World({4242: 1, 4243: 2, 4244: 3})
        self.assertEqual(self.stop(w, rt=fresh(TURKISH)), 0)
        self.assertEqual((w.lines, w.opened), (["kayıt yok"], []))
        self.assertEqual([f.name for f in dataclasses.fields(C.Deps)],
                         ["open_process", "process_times", "terminate", "wait", "close_handle", "spawner",
                          "shortcut_runner", "clock", "sleep", "out", "alert", "last_error", "last", "port_up",
                          "renew", "note", "port_pid"])  # no process lister; port_pid (VXBACK1FIX3) only names a pid

    def test_bom_records_are_exit_3(self):
        # F19
        for name, bom in (("double", R.BOM * 2), ("single", R.BOM)):
            with self.subTest(name):
                rt = fresh(TURKISH)
                put(rt, "watch.json", bom + body(rt, "watch", 102, 2002))
                w = World({102: 2002})
                self.assertEqual(self.stop(w, rt=rt), 3)
                self.assertEqual((w.lines, w.opened), (["kayıt geçersiz: watch.json: bom"], []))

    def test_pid_bounds(self):
        # F18
        for pid in (7, 0, -1, 0x100000000):
            with self.subTest(pid=pid):
                rt = fresh(TURKISH)
                put(rt, "watch.json", body(rt, "watch", pid, 2002))
                w = World({pid: 2002})
                self.assertEqual(self.stop(w, rt=rt), 3)
                self.assertEqual((w.lines, w.opened), (["kayıt geçersiz: watch.json: pid"], []))
        rec(self.rt, "watch", 8, 5)
        rec(self.rt, "launch", 0xFFFFFFFF, 6)
        w = World({8: 5, 0xFFFFFFFF: 6})
        self.assertEqual(self.stop(w), 0)
        self.assertEqual(w.lines, ["durduruldu watch 8", f"durduruldu launch {0xFFFFFFFF}"])

    def test_a_survivor_is_exit_4(self):
        rec(self.rt, "watch", 102, 2002)
        w = World({102: 2002}, stubborn={102})
        self.assertEqual(self.stop(w), 4)
        self.assertEqual((w.lines, w.terminated(), w.errors), (["kalan watch 102"], [102], []))
        self.assertTrue(w.handles[0].closed)


class StartTests(unittest.TestCase):
    def setUp(self, prefix=TURKISH):
        self.rt = fresh(prefix)
        self.argv = [sys.executable, "-m", "jarvis.face.launch", "--root", str(self.rt)]

    def start(self, w, **kw):
        return C.run(["start", "--root", str(self.rt)], w.deps(**kw))

    def up_at(self, w, pid, ct, t=1.0):
        def up():
            if w.t >= t and pid not in w.procs:
                w.procs[pid] = [ct, True]
                rec(self.rt, "service_host", pid, ct)
        w.on_sleep = up

    def test_live_service_spawns_only_the_launcher(self):
        rec(self.rt, "service_host", 101, 1001)
        w = World({101: 1001})
        self.assertEqual(self.start(w), 0)
        self.assertEqual(w.lines, ["zaten çalışıyor"])
        self.assertEqual(w.spawns, [(self.argv, str(self.rt))])
        self.assertEqual((w.opened, w.slept, w.terminated()), ([(C.ALIVE_ACCESS, 101)], [], []))
        self.assertFalse(C.ALIVE_ACCESS & C.TERMINATE)
        self.assertTrue(w.handles[0].closed)

    def test_cold_start_spawns_polls_and_exits_0(self):
        self.setUp("r s ")
        rec(self.rt, "service_host", 101, 1001)  # stale: that process is gone
        w = World()
        self.up_at(w, 201, 2001)
        self.assertEqual(self.start(w), 0)
        self.assertEqual(w.lines, ["açıldı"])
        self.assertEqual(w.spawns, [(self.argv, str(self.rt))])
        self.assertEqual((w.slept, w.terminated(), w.errors), ([C.POLL, C.POLL], [], []))

    def test_poll_timeout_is_exit_5(self):
        w = World()
        self.assertEqual(self.start(w), 5)
        self.assertEqual((w.lines, len(w.spawns)), (["servis açılmadı"], 1))
        self.assertEqual(sum(w.slept), C.START_WAIT)

    def test_spawn_failure_is_exit_6(self):
        def boom(argv, cwd):
            raise OSError("x")
        for spawner in (lambda a, c: False, lambda a, c: None, boom):
            w = World()
            self.assertEqual(self.start(w, spawner=spawner), 6)
            self.assertEqual((w.lines, w.slept), (["başlatılamadı"], []))

    def test_invalid_registry_spawns_nothing(self):
        put(self.rt, "launch.json", b"{")
        w = World()
        self.assertEqual(self.start(w), 3)
        self.assertEqual((w.lines, w.spawns), (["kayıt geçersiz: launch.json: bad json"], []))
        self.rt = fresh(TURKISH)
        w = World()
        w.on_spawn = lambda: put(self.rt, "watch.json", R.BOM + body(self.rt, "watch", 102, 2002))
        self.assertEqual(self.start(w), 3)
        self.assertEqual((w.lines, len(w.spawns)), (["kayıt geçersiz: watch.json: bom"], 1))

    def test_clock_and_sleep_are_injected(self):
        # F24: no wall clock and no real sleep anywhere on the start path
        self.setUp("r s ")
        w = World()
        with mock.patch.object(C, "time", mock.NonCallableMock(spec=[])):
            self.assertEqual(self.start(w), 5)
        self.assertEqual(len(w.slept), int(C.START_WAIT / C.POLL))
        w = World()
        self.up_at(w, 201, 2001, t=3.0)
        with mock.patch.object(C, "time", mock.NonCallableMock(spec=[])):
            self.assertEqual(self.start(w), 0)
        self.assertEqual(w.slept, [C.POLL] * 6)


class RestartStatusTests(unittest.TestCase):
    def setUp(self):
        self.rt = fresh(TURKISH)

    def cmd(self, name, w):
        return C.run([name, "--root", str(self.rt)], w.deps(), self_pid=SELF, parent_pid=PARENT)

    def test_restart_stops_then_starts(self):
        self.rt = fresh()
        rec(self.rt, "watch", 102, 2002)
        rec(self.rt, "service_host", 101, 1001)
        w = World({101: 1001, 102: 2002})

        def up():
            if 201 not in w.procs:
                w.procs[201] = [2001, True]
                rec(self.rt, "service_host", 201, 2001)
        w.on_sleep = up
        self.assertEqual(self.cmd("restart", w), 0)
        self.assertEqual(w.events, [("terminate", 101), ("terminate", 102), ("spawn",)])
        self.assertEqual(w.lines, ["durduruldu service_host 101", "durduruldu watch 102", "açıldı"])
        self.assertEqual(w.errors, [])

    def test_restart_with_a_survivor_spawns_nothing(self):
        self.rt = fresh()  # VXBACK1FIX3: restart asks the config first, and that of a TURKISH root is refused
        rec(self.rt, "service_host", 101, 1001)
        w = World({101: 1001}, stubborn={101})
        self.assertEqual(self.cmd("restart", w), 4)
        self.assertEqual((w.lines, w.spawns), (["kalan service_host 101"], []))

    def test_status_lines(self):
        rec(self.rt, "launch", 103, 3003)
        rec(self.rt, "watch", 102, 2002)
        rec(self.rt, "service_host", 101, 1001)
        w = World({101: 1001, 102: 9999})
        self.assertEqual(self.cmd("status", w), 0)
        self.assertEqual(w.lines, ["service_host 101 canlı", "watch 102 bayat", "launch 103 bayat"])
        self.assertEqual(w.opened, [(C.ALIVE_ACCESS, 101), (C.ALIVE_ACCESS, 102), (C.ALIVE_ACCESS, 103)])
        self.assertEqual((w.terminated(), w.spawns, w.errors), ([], [], []))
        self.assertTrue(all(h.closed for h in w.handles))

    def test_status_invalid_and_empty(self):
        w = World()
        self.assertEqual(self.cmd("status", w), 0)
        self.assertEqual(w.lines, ["kayıt yok"])
        put(self.rt, "watch.json", body(self.rt, "launch", 102, 2002))
        w = World({102: 2002})
        self.assertEqual(self.cmd("status", w), 3)
        self.assertEqual((w.lines, w.opened), (["kayıt geçersiz: watch.json: kind/stem"], []))


def lock(root, data):
    """SVCCTL4: the lock text local_service.InstanceLock writes, under a temp root only."""
    folder = Path(os.path.realpath(root)) / "talk" / "state"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "local_service.lock").write_bytes(data)


class UnrecordedPortHolderTests(unittest.TestCase):
    """SVCCTL4: the port answers but no live recorded service_host holds it (18 Dec)."""

    def setUp(self):  # service_config refuses a path part ending in a space, as fresh()'s "r s " does
        self.rt = make_root(Path(tempfile.mkdtemp(prefix="svcctl4-", dir=TMP)).name)
        self.probed = []

    def up(self, port):
        self.probed.append(port)
        return True

    def cmd(self, name, w):
        return C.run([name, "--root", str(self.rt)], w.deps(port_up=self.up), self_pid=SELF, parent_pid=PARENT)

    def test_neg_unrecorded_port_holder_is_never_terminated(self):
        rec(self.rt, "service_host", 101, 1001)  # the loser's record: that process is gone
        lock(self.rt, b'{"pid": 4242, "boot": "x"}')
        w = World({4242: 4040})  # the winner, alive and unrecorded
        self.assertEqual(C.main(["restart", "--root", str(self.rt)], w.deps(port_up=self.up)), 7)  # main: the box
        self.assertEqual(w.lines[-1], "kayıtsız servis portu tutuyor (pid 4242)")
        self.assertEqual((w.terminated(), w.spawns, w.errors), ([], [], []))
        self.assertNotIn(4242, [pid for _, pid in w.opened])
        self.assertTrue(w.procs[4242][1])
        self.assertEqual(w.alerts, ["kayıtsız servis portu tutuyor (pid 4242)"])
        self.assertNotIn("servis açılmadı", w.lines)

    def test_unrecorded_port_holder_line_names_lock_pid(self):
        lock(self.rt, b'{"pid": 4242, "boot": "x"}')
        w = World({4242: 4040})
        self.assertEqual(self.cmd("start", w), 7)
        self.assertEqual(w.lines, ["kayıtsız servis portu tutuyor (pid 4242)"])
        self.assertEqual((w.terminated(), w.spawns, w.opened, w.slept), ([], [], [], []))
        self.assertEqual(self.probed, [48117])

    def test_unrecorded_port_holder_without_lock_pid_line(self):
        for data in (None, b"", b'{"boot": "x", "pid": 4242}', b'{"pid": -1}', b'{"pid": 0}',
                     b'{"pid": 12345678901}', b'{"pid": 4242' + b" " * 5000, '{"pid": ٤}'.encode()):
            with self.subTest(data=data):
                self.setUp()
                if data is not None:
                    lock(self.rt, data)
                w = World()
                self.assertEqual(self.cmd("start", w), 7)
                self.assertEqual(w.lines, ["kayıtsız servis portu tutuyor"])
                self.assertEqual((w.terminated(), w.spawns), ([], []))

    def test_status_reports_unrecorded_port_holder(self):
        rec(self.rt, "watch", 102, 2002)
        lock(self.rt, b'{"pid": 4242, "boot": "x"}')
        w = World({4242: 4040})
        self.assertEqual(self.cmd("status", w), 7)
        self.assertEqual(w.lines, ["watch 102 bayat", "kayıtsız servis portu tutuyor (pid 4242)"])
        self.assertEqual((w.terminated(), w.spawns), ([], []))
        rec(self.rt, "service_host", 4242, 4040)  # recorded and alive: the port holder is known
        w = World({4242: 4040})
        self.assertEqual(self.cmd("status", w), 0)
        self.assertEqual(w.lines, ["service_host 4242 canlı", "watch 102 bayat"])

    def test_spawned_service_that_answers_without_a_record_is_named_not_called_down(self):
        # SVCCTL4RLFIX F3: the spawned service won the lock and answers, its registration failed
        for name, before in (("start", 0), ("restart", 1)):
            for text, line in ((b'{"pid": 4242, "boot": "x"}', "kayıtsız servis portu tutuyor (pid 4242)"),
                               (b"", "kayıtsız servis portu tutuyor")):
                with self.subTest(name=name, text=text):
                    self.setUp()
                    w = World({4242: 4040})
                    if before:
                        rec(self.rt, "service_host", 101, 1001)
                        w.procs[101] = [1001, True]
                    w.on_spawn = lambda: lock(self.rt, text)
                    deps = w.deps(port_up=lambda _port: bool(w.spawns))
                    self.assertEqual(C.run([name, "--root", str(self.rt)], deps, self_pid=SELF, parent_pid=PARENT), 7)
                    self.assertEqual((w.lines[-1], w.lines.count(line), len(w.spawns)), (line, 1, 1))
                    self.assertNotIn("servis açılmadı", w.lines)
                    self.assertEqual((w.terminated(), w.errors), ([101] if before else [], []))
                    self.assertGreaterEqual(w.t, C.START_WAIT)  # named only at the end of the wait
                    self.assertTrue(w.procs[4242][1])

    def test_lock_file_is_a_required_parameter(self):
        # DECISION B: the reader is handed the file and has no default; it does not look for one under root
        for func in (C.lock_pid, C.unrecorded_line):
            with self.subTest(func=func.__name__):
                self.assertIs(inspect.signature(func).parameters["lock"].default, inspect.Parameter.empty)
                with self.assertRaises(TypeError):
                    func()
        path = self.rt / "any.name"
        path.write_bytes(b'{"pid": 4242}')
        self.assertEqual((C.lock_pid(path), C.unrecorded_line(path)),
                         (4242, "kayıtsız servis portu tutuyor (pid 4242)"))

    def test_lock_text_is_strict_and_capped(self):
        ok, path = b'{"pid": 4242}', self.rt / "x.lock"
        for raw, pid in ((ok, 4242), (ok.ljust(C.LOCK_CAP), 4242), (ok.ljust(C.LOCK_CAP + 1), None),
                         (b"", None), (b" " + ok, None), (b'{"boot": "x", "pid": 4242}', None),
                         (b'{"pid": 0}', None), (b'{"pid": -1}', None), (b'{"pid": 1234567890}', 1234567890),
                         (b'{"pid": 12345678901}', None), (ok + b"\xff", None), (ok + "ş".encode(), None),
                         ('{"pid": ٤}'.encode(), None), (b"\xef\xbb\xbf" + ok, None)):
            with self.subTest(raw=raw[:40], size=len(raw)):
                path.write_bytes(raw)
                self.assertEqual(C.lock_pid(path), pid)
        path.write_bytes(ok)
        self.assertEqual(C.lock_pid(str(path)), 4242)
        for bad in (None, 7, "", "a\x00b", self.rt, self.rt / "absent"):
            with self.subTest(bad=bad):
                self.assertIsNone(C.lock_pid(bad))

    def test_cut_off_lock_text_names_no_pid(self):
        # SVCCTL4RLFIX F5: without the closing sign the digits can be the first part of a longer pid
        path = self.rt / "x.lock"
        for raw in (b'{"pid": 4242', b'{"pid": 4242 ', b'{"pid": 4242 }', b'{"pid": 42 42}', b'{"pid": 4242\n',
                    b'{"pid": 4242]', b'{"pid": 4242.0}', b'{"pid": 4242\x00}', b'{"pid": 42e1}', b'{"pid": ',
                    b'{"pid": }', b'{"pid": ,'):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                self.assertEqual((C.lock_pid(path), C.unrecorded_line(path)), (None, "kayıtsız servis portu tutuyor"))
        for raw in (b'{"pid": 4242}', b'{"pid": 4242,'):
            path.write_bytes(raw)
            self.assertEqual(C.lock_pid(path), 4242)

    def test_lock_that_grows_or_is_big_is_read_only_to_the_cap(self):
        # SVCCTL4RLFIX F4: no size is trusted; whatever the file holds, one byte over the cap is the most read
        path, asked, real = self.rt / "x.lock", [], open
        path.write_bytes(b'{"pid": 4242}'.ljust(100_000))

        class Src:
            def __init__(self, *args, **kw):
                self.src = real(*args, **kw)

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                self.src.close()

            def read(self, size=-1):
                got = self.src.read(size)
                asked.append((size, len(got), getattr(self.src, "raw", self.src).tell()))
                return got

        with mock.patch.object(C, "open", Src, create=True):
            self.assertIsNone(C.lock_pid(path))
        self.assertEqual(asked, [(C.LOCK_CAP + 1,) * 3])  # the third: how far the file itself was read

    def test_pid_of_a_held_real_lock_is_read(self):
        from jarvis.face import local_service
        held = local_service.InstanceLock.take(self.rt / "talk" / "state", "b" * 32)
        self.assertIs(type(held), local_service.InstanceLock)
        try:
            self.assertEqual(C.lock_pid(self.rt / C.LOCK), os.getpid())
        finally:
            held.release()

    def test_port_down_keeps_cold_start(self):
        lock(self.rt, b'{"pid": 4242, "boot": "x"}')  # a dead holder's text survives: not evidence alone
        w = World()
        self.assertEqual(C.run(["start", "--root", str(self.rt)], w.deps()), 5)
        self.assertEqual((w.lines, len(w.spawns)), (["servis açılmadı"], 1))

    def test_probe_that_raises_or_is_not_true_is_no_port_holder(self):
        lock(self.rt, b'{"pid": 4242, "boot": "x"}')
        for probe in (mock.Mock(side_effect=OSError("probe")), lambda _port: 1, lambda _port: None):
            w = World()
            self.assertEqual(C.run(["start", "--root", str(self.rt)], w.deps(port_up=probe)), 5)
            self.assertEqual((w.lines, len(w.spawns)), (["servis açılmadı"], 1))


class AmbiguousTests(unittest.TestCase):
    """SVCCTL3FIX: only ERROR_INVALID_PARAMETER on open or another creation time is stale; any other probe
    failure is belirsiz and refuses with exit 3 before anything is terminated or spawned."""

    def setUp(self):
        self.rt = fresh(TURKISH)

    def cmd(self, name, w, **kw):
        return C.run([name, "--root", str(self.rt)], w.deps(**kw), self_pid=SELF, parent_pid=PARENT)

    def nothing_done(self, w):
        self.assertEqual((w.terminated(), w.spawns, w.errors), ([], [], []))
        self.assertTrue(all(h.closed for h in w.handles))

    def test_stop_refuses_access_denied_record(self):
        rec(self.rt, "watch", 102, 2002)
        rec(self.rt, "service_host", 101, 1001)
        w = World({101: 1001, 102: 2002}, denied={102})  # the live service is opened first, then 102 is denied
        self.assertEqual(self.cmd("stop", w), 3)
        self.assertEqual(w.lines, ["belirsiz watch 102: açılamadı 5"])
        self.nothing_done(w)

    def test_stop_refuses_when_last_error_is_unreadable(self):
        rec(self.rt, "watch", 102, 2002)
        for last_error in (lambda: None, lambda: True, lambda: "87", self.fail_call):
            w = World({102: 2002}, denied={102})
            self.assertEqual(self.cmd("stop", w, last_error=last_error), 3)
            self.assertEqual(w.lines, ["belirsiz watch 102: hata okunamadı"])
            self.nothing_done(w)
        w = World()
        self.assertEqual(self.cmd("stop", w, last_error=None), 3)  # no reader at all is not proof of absence
        self.assertEqual(w.lines, ["belirsiz watch 102: hata okunamadı"])

    @staticmethod
    def fail_call():
        raise OSError("x")

    def test_stop_refuses_when_process_times_fail(self):
        rec(self.rt, "service_host", 101, 1001)
        for times in (self.fail_call, lambda h: None, lambda h: True, lambda h: 1001.0, lambda h: "1001"):
            w = World({101: 1001})
            self.assertEqual(self.cmd("stop", w, process_times=times), 3)
            self.assertEqual(w.lines, ["belirsiz service_host 101: zaman okunamadı"])
            self.nothing_done(w)
            self.assertEqual(len(w.handles), 1)

    def test_stop_refuses_odd_wait_after_terminate(self):
        rec(self.rt, "service_host", 101, 1001)
        w = World({101: 1001})
        self.assertEqual(self.cmd("stop", w, wait=lambda h, ms: 0xFFFFFFFF), 3)  # WAIT_FAILED
        self.assertEqual(w.lines, ["belirsiz service_host 101: bekleme 4294967295"])
        self.assertTrue(all(h.closed for h in w.handles))

    def test_start_refuses_ambiguous_record_and_spawns_nothing(self):
        rec(self.rt, "watch", 102, 2002)
        rec(self.rt, "service_host", 101, 1001)  # stale: gone, so only 102 decides
        w = World({102: 2002}, denied={102})
        self.assertEqual(self.cmd("start", w), 3)
        self.assertEqual((w.lines, w.slept), (["belirsiz watch 102: açılamadı 5"], []))
        self.nothing_done(w)

    def test_start_refuses_ambiguous_record_that_appears_while_polling(self):
        w = World()

        def denied_host():
            if 201 not in w.denied:
                w.denied.add(201)
                rec(self.rt, "service_host", 201, 2001)
        w.on_sleep = denied_host
        self.assertEqual(self.cmd("start", w), 3)
        self.assertEqual((w.lines, len(w.spawns), w.slept), (["belirsiz service_host 201: açılamadı 5"], 1, [C.POLL]))

    def test_restart_refuses_ambiguous_record_and_never_starts(self):
        rec(self.rt, "watch", 102, 2002)
        rec(self.rt, "service_host", 101, 1001)
        w = World({101: 1001, 102: 2002}, denied={102})
        self.assertEqual(self.cmd("restart", w), 3)
        self.assertEqual(w.lines, ["belirsiz watch 102: açılamadı 5"])
        self.nothing_done(w)
        self.assertEqual(w.slept, [])

    def test_not_found_pid_is_still_stale(self):
        rec(self.rt, "watch", 102, 2002)
        w = World()
        self.assertEqual(self.cmd("stop", w), 0)
        self.assertEqual((w.lines, w.err), (["bayat watch 102"], C.ERROR_INVALID_PARAMETER))
        self.nothing_done(w)
        w = World()
        self.assertEqual(self.cmd("status", w), 0)
        self.assertEqual(w.lines, ["watch 102 bayat"])

    def test_reused_pid_is_still_stale(self):
        rec(self.rt, "service_host", 101, 1001)
        w = World({101: 7777})
        self.assertEqual(self.cmd("stop", w), 0)
        self.assertEqual(w.lines, ["bayat service_host 101"])
        self.nothing_done(w)
        w = World({101: 7777})
        self.assertEqual(self.cmd("status", w), 0)
        self.assertEqual(w.lines, ["service_host 101 bayat"])
        self.nothing_done(w)

    def test_status_prints_belirsiz_for_access_denied(self):
        rec(self.rt, "watch", 102, 2002)
        rec(self.rt, "service_host", 101, 1001)
        w = World({101: 1001, 102: 2002}, denied={102})
        self.assertEqual(self.cmd("status", w), 3)
        self.assertEqual(w.lines, ["belirsiz watch 102: açılamadı 5"])
        self.nothing_done(w)

    def test_status_refuses_odd_wait(self):
        rec(self.rt, "service_host", 101, 1001)
        w = World({101: 1001})
        self.assertEqual(self.cmd("status", w, wait=lambda h, ms: None), 3)
        self.assertEqual(w.lines, ["belirsiz service_host 101: bekleme None"])
        self.nothing_done(w)


class EnvSourceTests(unittest.TestCase):
    def test_child_env_is_an_allow_list(self):
        # F25
        env = {"PATH": "p", "SystemRoot": "s", "JARVIS_X": "1", "GIT_DIR": "g", "GIT_INDEX_FILE": "i",
               "GIT_WORK_TREE": "w", "PYTHONPATH": "pp", "VIRTUAL_ENV": "v", "OPENAI_API_KEY": "k"}
        got = C.child_env(env)
        self.assertEqual(set(got), {"PATH", "SystemRoot", "JARVIS_X"})
        self.assertEqual(got["PATH"], "p")

    def test_spawn_passes_only_the_allow_list(self):
        fake = mock.MagicMock()
        with mock.patch.object(C, "subprocess", fake), mock.patch.dict(os.environ, {"GIT_DIR": "g", "JARVIS_X": "1"}):
            self.assertIs(C.spawn(["py", "-m", "jarvis.face.launch"], "C:\\r"), True)
        (argv,), kw = fake.Popen.call_args
        self.assertEqual((argv, kw["cwd"], kw["shell"]), (["py", "-m", "jarvis.face.launch"], "C:\\r", False))
        self.assertNotIn("GIT_DIR", kw["env"])
        self.assertEqual(kw["env"].get("JARVIS_X"), "1")

    def test_neg_the_copy_gets_the_environment_of_the_release(self):
        """What the release adds reaches the real child, also over a value of the parent."""
        fake, extra = mock.MagicMock(), dict(app_release.ENV)
        self.assertTrue(extra)
        with mock.patch.object(C, "subprocess", fake), mock.patch.dict(os.environ, dict.fromkeys(extra, "parent")):
            self.assertIs(C.spawn(["py"], "C:\\r", app_release.ENV), True)
        env = fake.Popen.call_args.kwargs["env"]
        self.assertEqual({key: env.get(key) for key in extra}, extra)

    def test_source_names_no_process_lister(self):
        text = (ROOT / "scripts" / "jarvis_ctl.py").read_text(encoding="utf-8")
        for bad in ("CommandLine", "Win32_Process", "wmic", "taskkill"):
            self.assertNotIn(bad.lower(), text.lower())
        for bad in ('"/T"', "shell=True", "Get-CimInstance", "psutil", "CreateToolhelp32Snapshot", "EnumProcesses"):
            self.assertNotIn(bad, text)


class ArgvTests(unittest.TestCase):
    def test_parse_argv(self):
        rt = str(make_root())
        for argv in ([], ["bogus"], ["start", "--root"], ["start", "-x", rt], "start", ["start", "--root", ""],
                     ["start", "--root", rt + "\x00"], ["start", "--root", rt, "x"], [b"start"], None):
            with self.subTest(argv=argv):
                self.assertEqual(C.parse_argv(argv), C.Refused("argv"))
        self.assertEqual(C.parse_argv(["start", "--root", str(Path(TMP) / "missing")]), C.Refused("root"))
        self.assertEqual(C.parse_argv(["status", "--root", rt]), ("status", Path(rt)))
        self.assertEqual(C.parse_argv(["start"]), ("start", C.REPO))
        asked = ["geri", "--root", rt, "--from-window", "7", "--commit", "a" * 40]
        self.assertEqual(C.parse_argv(asked), ("geri", Path(rt), 7, "a" * 40))
        self.assertEqual(C.parse_argv(["geri", *asked[3:]]), ("geri", C.REPO, 7, "a" * 40))
        for bad in (["restart", *asked[1:]], [*asked[:-1], "a" * 39], [*asked[:-1], "A" * 40], asked[:-1],
                    [*asked[:3], *asked[5:]], [*asked[:-1], b"a" * 40]):
            with self.subTest(bad=bad):
                self.assertEqual(C.parse_argv(bad), C.Refused("argv"))
        self.assertTrue((C.REPO / "jarvis" / "face" / "launch.py").is_file())

    def test_hostile_roots_never_raise(self):
        def check(value):
            got = C.parse_argv(["stop", "--root", TMP + "\\" + value])
            self.assertTrue(type(got) is C.Refused or got[0] == "stop")
        each(self, HOSTILE_PATH_PARTS + HOSTILE_TEXT, check)

    def test_unreadable_root_is_refused(self):
        rt = str(make_root())
        with mock.patch.object(C.Path, "is_file", side_effect=OSError("x")):
            self.assertEqual(C.parse_argv(["status", "--root", rt]), C.Refused("root"))

    def test_script_entry_exits_with_main_code(self):
        # argv refusal only: exits before any registry read, open or spawn
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["jarvis_ctl.py", "bogus"]), contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as cm:
                runpy.run_path(str(Path(C.__file__)), run_name="__main__")
        self.assertEqual((cm.exception.code, out.getvalue().strip()), (2, C.USAGE))

    def test_run_refusals_are_exit_2(self):
        w = World()
        self.assertEqual((C.run(["bogus"], w.deps()), w.lines), (2, [C.USAGE]))
        w = World()
        self.assertEqual((C.run(["stop", "--root", TMP], w.deps()), w.lines), (2, ["kök geçersiz"]))
        self.assertEqual((w.terminated(), w.spawns, w.opened), ([], [], []))


def link_out(other=()):
    names = [n for n, _ in C.LINKS]
    text = "".join(f"SHORTCUT C:\\D\\{n}\r\n" for n in names) + "".join(f"OTHER {o}\r\n" for o in other)
    return text.encode("utf-8")


class InstallTests(unittest.TestCase):
    RT = "C:\\Users\\Şı\\my jarvis"

    def test_script_text(self):
        s = C.shortcut_script(self.RT, "C:\\Py\\pythonw.exe")
        for name, cmd in C.LINKS:
            at = "$d" if cmd == "start" else "$m"                      # WINCTL1: the others in the Start menu
            self.assertIn(f"$f=Join-Path {at} '{name}'; $t=Join-Path {at} ('j-'+", s)
            self.assertIn(f"$s.Arguments='\"{self.RT}\\scripts\\jarvis_ctl.py\" {cmd} --root \"{self.RT}\"'", s)
        self.assertEqual([n for n, _ in C.LINKS], ["JARVIS Başlat.lnk", "JARVIS Kapat.lnk", "JARVIS Yeniden Başlat.lnk",
                                                 "JARVIS Önceki Sürüm.lnk"])
        self.assertEqual(re.findall(r"\.CreateShortcut\((.*)\)", s), ["$t"] * 4)   # WScript.Shell: only the ASCII name
        self.assertEqual(s.count("$s.Save()"), 4)
        self.assertEqual(s.count(f"$s.WorkingDirectory='{self.RT}'"), 4)
        self.assertEqual(s.count("$s.TargetPath='C:\\Py\\pythonw.exe'"), 4)
        self.assertIn("WScript.Shell", s)
        self.assertIn("[Environment]::GetFolderPath('Desktop')", s)
        self.assertEqual(re.findall(r"Join-Path \$d '([^']*)'", s), [n for n, _ in C.LINKS])
        self.assertNotIn(RELEASE_LINK, s)
        self.assertNotIn("IconLocation", s)
        ico = C.shortcut_script(self.RT, "C:\\Py\\pythonw.exe", self.RT + "\\a.ico")
        self.assertEqual(ico.count(f"$s.IconLocation='{self.RT}\\a.ico,0'"), 4)

    def test_every_link_main_writes_carries_the_app_id(self):
        s = C.shortcut_script(self.RT, "C:\\Py\\pythonw.exe")
        self.assertEqual([cmd for _, cmd in C.LINKS], ["start", "stop", "restart", "geri"])
        want = [("$d" if cmd == "start" else "$m", name, "Salih.JARVIS") for name, cmd in C.LINKS]
        # link by link: the temporary file is saved, then gets the id, then takes the real name
        got = re.findall(r"\$f=Join-Path (\$\w) '([^']*)'; \$t=(?:(?!\$f=).)*?\$s\.Save\(\)\n"
                         r"try \{ \[JarvisLinkId\]::Set\(\$t, '([^']*)'\) \} catch \{ 'NOID' \}\n"
                         r"for[^\n]*?\[Microsoft\.VisualBasic\.FileIO\.FileSystem\]::MoveFile\(\$t,\$f,\$true\); break", s, re.S)
        self.assertEqual(got, want)
        self.assertEqual((s.count("[JarvisLinkId]::Set"), s.count("Add-Type")), (len(C.LINKS), 1))
        self.assertEqual(s.count("$s.Save()"), len(C.LINKS))
        self.assertLess(s.index("Add-Type"), s.index("[JarvisLinkId]::Set"))

    def test_a_failed_id_keeps_the_links_and_says_so_once(self):
        for failed in range(1, len(C.LINKS) + 1):
            with self.subTest(failed=failed):
                w = World()
                out = link_out(["C:\\D\\old.lnk"]).replace(b"\r\n", b"\r\n" + b"NOID\r\n" * failed, 1)
                self.assertEqual(C.install(make_root(), w.deps(shortcut_runner=lambda s: (0, out))), 0)
                self.assertEqual(w.lines, [f"kısayol: C:\\D\\{n}" for n, _ in C.LINKS]
                                 + ["kısayola görev çubuğu kimliği yazılamadı; sabitlenen simge pencereyle birleşmez",
                                    "R'yi açan başka kısayol: C:\\D\\old.lnk"])

    def test_the_script_fits_the_windows_command_line(self):
        # run_ps hands it over base64-encoded; Windows cuts a command line at 32767 characters
        deep = "C:\\" + "d" * 240
        s = C.shortcut_script(deep, deep + "\\pythonw.exe", deep + "\\app.ico")
        self.assertLess(len(base64.b64encode(s.encode("utf-16-le"))), 32000)

    def test_quotes_and_trailing_backslash(self):
        s = C.shortcut_script("C:\\it's ’x", "C:\\p.exe")
        self.assertIn("$s.WorkingDirectory='C:\\it''s ’’x'", s)
        self.assertEqual(C.link_args("C:\\x\\", "stop"), '"C:\\x\\scripts\\jarvis_ctl.py" stop --root "C:\\x\\\\"')

    def test_refusals_and_hostile_text(self):
        for bad in ('a"b', "a\x00b", "a\rb", "a\nb", "a\ud800b", "", None, 5):
            with self.subTest(bad=bad):
                self.assertEqual(C.shortcut_script(bad, "C:\\p.exe"), C.Refused("shortcut"))
                self.assertEqual(C.shortcut_script("C:\\r", bad), C.Refused("shortcut"))
                if bad is not None:
                    self.assertEqual(C.shortcut_script("C:\\r", "C:\\p.exe", bad), C.Refused("shortcut"))

        def check(value):
            got = C.shortcut_script(value, value, value)
            self.assertTrue(type(got) is C.Refused or got.count("$s.Save()") == 4)
        each(self, HOSTILE_TEXT + HOSTILE_PATH_PARTS, check)

    def test_install_with_a_fake_runner(self):
        seen = []

        def runner(script):
            seen.append(script)
            return (0, b"\xef\xbb\xbf" + link_out(["C:\\D\\old.lnk"]))
        rt = make_root("ico root ı", ico=True)
        w = World()
        self.assertEqual(C.run(["install-shortcuts", "--root", str(rt)], w.deps(shortcut_runner=runner)), 0)
        self.assertEqual(w.lines, [f"kısayol: C:\\D\\{n}" for n, _ in C.LINKS]
                         + ["R'yi açan başka kısayol: C:\\D\\old.lnk"])
        self.assertIn(f"$s.IconLocation='{rt}\\jarvis\\ui\\qml\\assets\\app.ico,0'", seen[0])
        self.assertIn(f"--root \"{rt}\"", seen[0])
        seen.clear()
        self.assertEqual(C.install(make_root(), World().deps(shortcut_runner=runner)), 0)
        self.assertNotIn("IconLocation", seen[0])
        self.assertEqual((w.opened, w.spawns), ([], []))

    def test_install_failures_are_exit_6(self):
        rt = make_root()
        cut = link_out().split(b"\r\n", 1)[1]

        def boom(script):
            raise OSError("x")
        for res in ((0, cut), (1, link_out()), (0, b"\xff"), (0, "text"), [0, link_out()], None, (0,)):
            with self.subTest(res=res):
                w = World()
                self.assertEqual(C.install(rt, w.deps(shortcut_runner=lambda s, r=res: r)), 6)
                self.assertEqual(w.lines, ["kısayollar kurulamadı"])
        w = World()
        self.assertEqual(C.install(rt, w.deps(shortcut_runner=boom)), 6)
        with mock.patch.object(C, "OUT_CAP", 4):
            self.assertEqual(C.install(rt, World().deps(shortcut_runner=lambda s: (0, link_out()))), 6)
        with mock.patch.object(C, "shortcut_script", return_value=C.Refused("shortcut")):
            self.assertEqual(C.install(rt, World().deps()), 6)

    def test_source_never_names_the_release_link(self):
        text = (ROOT / "scripts" / "jarvis_ctl.py").read_text(encoding="utf-8")
        for bad in (RELEASE_LINK, "shell=True", "tests." + "test_", "brain_" + "fs", "talk_" + "card"):
            self.assertNotIn(bad, text)


class MainTests(unittest.TestCase):
    """main() never raises; a non-zero exit reaches the alert (the pythonw box) with the last line."""

    def test_box_on_non_zero_exit_only(self):
        rt = fresh(TURKISH)
        put(rt, "watch.json", R.BOM + body(rt, "watch", 102, 2002))
        w = World({102: 2002})
        self.assertEqual(C.main(["stop", "--root", str(rt)], w.deps()), 3)
        self.assertEqual((w.alerts, w.opened, w.terminated()), (["kayıt geçersiz: watch.json: bom"], [], []))
        rt = str(fresh(TURKISH))
        w = World()
        self.assertEqual(C.main(["status", "--root", rt], w.deps()), 0)
        self.assertEqual((w.lines, w.alerts), (["kayıt yok"], []))
        w = World()
        self.assertEqual(C.main(["stop", "--root", rt], w.deps()), 0)
        self.assertEqual((w.lines, w.alerts), (["kayıt yok"], []))
        w = World()
        self.assertEqual(C.main(["x"], w.deps()), 2)
        self.assertEqual(w.alerts, [C.USAGE])
        w = World()
        self.assertEqual(C.main(["status", "--root", rt], w.deps(alert=None)), 0)  # no alert set: nothing to show

    def test_unexpected_errors_are_exit_1(self):
        w = World()
        with mock.patch.object(C, "run", side_effect=RuntimeError("x")):
            self.assertEqual(C.main(["status"], w.deps()), 1)
        self.assertEqual(w.alerts, ["beklenmeyen hata"])
        w = World()
        with mock.patch.object(C, "run", return_value=7):
            self.assertEqual(C.main(["status"], w.deps()), 7)
        self.assertEqual(w.alerts, ["çıkış 7"])

        def boom(line):
            raise OSError(line)
        self.assertEqual(C.main(["x"], World().deps(alert=boom, out=boom)), 2)
        with mock.patch.object(C, "default_deps", side_effect=OSError("x")):
            self.assertEqual(C.main(["status"]), 1)

    def test_narrow_console_still_gets_a_line(self):
        with narrow_stdout() as stream:
            C._out("liste alınamadı")
            stream.flush()
            self.assertTrue(stream.buffer.getvalue().startswith(b"liste al?namad?"))


if __name__ == "__main__":
    unittest.main()
