"""JOBCANARY1: a brain turn job is stopped from both windows at once, then recovered once at restart.

A fake runner starts a real child with one grandchild the way the brain runner starts its process;
the local window (loopback, local key) and a remote window (paired key) stop the job through the
net server at the same time. Temp dirs and fakes only: no real brain, no phone, no real talk folder.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_port, job_sources, talk_tg_out, turn_jobs
from jarvis import brain_runtime as br
from jarvis import job_registry as jr
from jarvis import job_stop as js
from jarvis.face import net_server, service_host, wire
from jarvis.face.local_service import LOG_NAME, Inbox, KeyedFile, LocalService
from jarvis.face.port import Command
from tests.adversarial import HOSTILE_TEXT, each
from tests.test_brain_runtime import CHILD, gone
from tests.test_face_jobs_stop import Spy
from tests.test_face_local_service import Brain, Tick, until
from tests.test_face_net_server import TAIL, Harness, cmd, req
from tests.test_face_service_host import config, fakes

ROOT = Path(__file__).resolve().parents[1]
TURN = "in:pc:c1-1"
CONTROL = "in:pc:c1-2"  # unlinked and unanswered: the restart must requeue it, proving the path runs


SKIP_DIRS = (".git", "build", "__pycache__", ".venv", "node_modules")
CI_OUTPUTS = ("shard-summary.txt", "shard-report.json")  # the test runner rewrites these at the repo root


def ours(rel, name, is_dir):
    """False for what other processes legitimately write during a run; names compare case-blind (Windows)."""
    low = name.lower()
    if not is_dir:
        return not (rel == "." and low in CI_OUTPUTS)
    if low in SKIP_DIRS or low.endswith("_cache"):
        return False
    return not (rel == "." and low == "data") and (rel.lower(), low) != (".claude", "worktrees")


def snapshot(root=ROOT):
    """(rel path, size, mtime_ns) of each file we own, (rel path, -1, 0) of each dir we own."""
    out = set()
    for top, dirs, files in os.walk(root):
        rel = os.path.relpath(top, root)
        dirs[:] = [d for d in dirs if ours(rel, d, True)]
        out.update((os.path.join(rel, d), -1, 0) for d in dirs)
        for name in files:
            if not ours(rel, name, False):
                continue
            try:
                st = os.stat(os.path.join(top, name))
            except OSError:
                continue
            out.add((os.path.join(rel, name), st.st_size, st.st_mtime_ns))
    return out


class FakeRunner:
    """Popen like brain_runtime's runner (argv list, cwd, env, three pipes, no shell); cancel mirrors its guard."""

    def __init__(self, tmp):
        self.tmp, self.pidfile = tmp, os.path.join(tmp, "pids")
        self.calls, self.cancels, self.procs, self.stdins = 0, 0, [], []
        self.entered, self.gate = threading.Event(), threading.Event()
        self._lock, self._proc, self._cancelled = threading.Lock(), None, False
        self.hold = True  # False: a call answers at once without a child (the restarted brain)

    def __call__(self, argv, stdin=b"", timeout=None, **_kw):
        if not self.hold:
            with self._lock:
                self.calls += 1
                self.stdins.append(stdin)
            return 1, b"", None, False
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH") if k in os.environ}
        proc = subprocess.Popen([sys.executable, "-I", "-c", CHILD, self.pidfile], cwd=self.tmp, env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False)
        with self._lock:
            self.calls += 1
            self._proc, self._cancelled = proc, False
            self.procs.append(proc)
        try:
            proc.communicate(input=stdin if type(stdin) is bytes else b"", timeout=timeout)
        except subprocess.TimeoutExpired:
            br._end_tree(proc)
            proc.communicate()
        with self._lock:
            cancelled, self._proc = self._cancelled, None
        return br.CANCELLED if cancelled else (1, b"", None, False)

    def cancel(self):
        with self._lock:
            proc = self._proc
            if proc is None or self._cancelled or proc.returncode is not None:
                return False
            self._cancelled, self.cancels = True, self.cancels + 1
        self.entered.set()
        self.gate.wait(30)  # bounded: holds the first stop so the second window joins it
        br._end_tree(proc)
        return True

    def pids(self):
        with open(self.pidfile, encoding="ascii") as handle:
            return [int(p) for p in handle.read().split()]


class FakeClient:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append((name, a, k))


@unittest.skipUnless(os.name == "nt", "the grandchild check waits on a Windows process handle")
class JobCanaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.state = self.tmp / "talk" / "state"  # the host's layout: a restart reads the same folder
        self.state.mkdir(parents=True)
        self.log = KeyedFile(self.tmp / "talk" / LOG_NAME)
        for i, (turn, text) in enumerate(((TURN, "selam"), (CONTROL, "kontrol"))):
            self.log.append(turn, {"key": turn, "kind": "text", "text": text, "time": i + 1})
        self.runner = FakeRunner(str(self.tmp))
        self.addCleanup(self.reap)
        self.addCleanup(self.runner.gate.set)
        self.spy = Spy(js.make_engine(jr.FileStopMarkStore(self.state), 5.0, clock=lambda: 1.0))
        self.sources = job_sources.Sources(self.spy, lambda: 1000.0)
        self.sources._links = turn_jobs.FileTurnLinks(self.state)
        port = brain_port.BrainPort(self.runner, lambda *a: ["fake"], None, {}, lambda: 0.0, 120, 10**6)
        self.turns = job_sources.BrainTurns(port, self.sources)
        self.phone = FakeClient()
        job_sources.PhoneSends(self.phone, self.sources)
        self.svc = LocalService(Inbox(), self.log, Brain(), Tick(), jobs=self.sources)
        self.addCleanup(self.svc.stop)
        self.h = Harness(self, local=True, service=self.svc)
        self.remote = self.h.pair()[1]

    def reap(self):
        for proc in self.runner.procs:
            if proc.poll() is None:
                br._end_tree(proc)

    def rebuild(self):
        self.assertIsInstance(self.svc.send({"name": "resize", "size": "small"}), Command)

    def ids(self, part):
        return [i["id"] for i in (self.svc.view().jobs or {}).get(part, ())]

    def window_job(self, key, peer, job_id):
        status, body = self.h.ask(req("GET", "/view?since=0", key=key), peer)
        self.assertEqual(status, 200)
        jobs = wire.decode_view(body)[2].jobs or {}
        return [i for part in ("running", "done") for i in jobs.get(part, ()) if i["id"] == job_id]

    @staticmethod
    def notes(log):
        return [line for line in log.read() if line.get("note") == "recover"]

    def stop_from_both_windows(self):
        """Run the turn, stop it from both windows at once; (job id, ask result, child pids, stop answers)."""
        asked = []
        worker = threading.Thread(target=lambda: asked.append(self.turns.ask("selam", entry=TURN)))
        worker.start()
        self.assertTrue(until(lambda: os.path.exists(self.runner.pidfile)))
        pids = self.runner.pids()
        self.assertEqual(len(pids), 2)
        self.rebuild()
        running = self.ids("running")
        self.assertEqual(len(running), 1)
        job_id = running[0]
        waits, lock, got = [], threading.Lock(), [None, None]

        class Done(threading.Event):
            def wait(self, timeout=None):
                with lock:
                    waits.append(1)
                return super().wait(timeout)

        class Flight(js._Flight):
            def __init__(self):
                super().__init__()
                self.done = Done()

        origins = ((self.h.local[1], net_server.LOOPBACK), (self.remote, TAIL))
        body = cmd("stop_job", job_id=job_id)

        def window(i):
            got[i] = self.h.ask(req("POST", "/command", body, key=origins[i][0]), origins[i][1])

        with mock.patch.object(js, "_Flight", Flight):
            threads = [threading.Thread(target=window, args=(i,)) for i in (0, 1)]
            for t in threads:
                t.start()
            self.assertTrue(until(lambda: self.runner.entered.is_set() and len(waits) == 1))  # one owner, one joiner
            self.runner.gate.set()
            for t in threads:
                t.join(30)
        worker.join(30)
        self.assertFalse(any(t.is_alive() for t in threads + [worker]))
        return job_id, asked[0], pids, got

    def test_race_both_windows_stop_marks_the_root_once_and_the_tree_dies(self):
        job_id, asked, pids, got = self.stop_from_both_windows()
        for status, body in got:
            self.assertEqual(status, 200)
            self.assertEqual(wire.decode_command_response(body), (None, None))
        self.assertEqual((self.spy.calls, self.runner.cancels, self.runner.calls), (2, 1, 1))
        self.assertIs(self.spy.results[0], self.spy.results[1])  # one flight, the same answer for both windows
        self.assertEqual((self.state / jr.STOPS_FILE).read_text(encoding="utf-8").count(job_id), 1)
        self.assertEqual(turn_jobs.turn_state(self.state, TURN), turn_jobs.STOPPED)
        self.assertTrue(gone(pids[0]), "runner")  # acceptance 1
        self.assertTrue(gone(pids[1]), "grandchild")
        self.assertIsInstance(asked, brain_port.Failure)  # honest: a stopped turn is never a reply
        self.rebuild()
        local = self.window_job(self.h.local[1], net_server.LOOPBACK, job_id)
        remote = self.window_job(self.remote, TAIL, job_id)
        self.assertEqual(local, remote)  # acceptance 2
        self.assertEqual([(i["kind"], i["state"]) for i in local], [("brain_turn", "durduruldu")])
        self.assertNotIn(job_id, self.ids("running"))

    def restart(self):
        """A new service host over the same temp root, HostWireTest's build path, brain live on the same runner;
        (host, recover results, items recovery put into the box)."""
        got, puts, real = [], [], turn_jobs.recover_at_start

        class Rec:
            def __init__(self, box):
                self._box = box

            def put(self, item):
                puts.append(item)
                self._box.put(item)

        def recover(log, box, state, live):
            got.append(real(log, Rec(box), state, live))
            return got[-1]

        port = lambda: brain_port.BrainPort(self.runner, lambda *a: ["fake"], None, {}, lambda: 0.0, 120, 10**6)  # noqa: E731
        boxes = []

        def service(inbox, *a, **k):
            boxes.append(inbox)
            return LocalService(inbox, *a, **k)

        parts, _state = fakes([], brain=port, service=service, clock=lambda: 5.0, wall=lambda: 1_700_000_000)
        host = service_host.build(self.tmp, config(brain_live=True), parts)
        with mock.patch.object(turn_jobs, "recover_at_start", recover):
            self.assertIsNone(host.start())
        self.addCleanup(host.stop, 5)

        def stop():  # only ack removes an item: an empty inbox means every queued turn, a resend too, was handled
            self.assertTrue(until(lambda: not boxes[-1].take(1)))
            self.assertEqual(host.stop(5), "stopped")

        return stop, got, puts

    def test_restart_does_not_resend_and_keeps_one_stop_note(self):
        before, replies = snapshot(), talk_tg_out._replies(self.log.read())
        self.stop_from_both_windows()
        self.svc.stop()
        self.runner.hold = False
        stop, got, puts = self.restart()
        self.assertEqual(got, [[(TURN, "stopped")]])
        self.assertEqual(puts, [{"id": CONTROL[6:], "kind": "text", "text": "kontrol"}])  # the path did run
        self.assertTrue(until(lambda: self.runner.calls == 2))  # the restarted brain answers the requeued turn
        stop()
        stop, got, puts = self.restart()
        self.assertEqual((got, puts), ([[]], []))  # a second start writes and resends nothing
        stop()
        log = KeyedFile(self.tmp / "talk" / LOG_NAME)
        self.assertEqual([(n["turn"], n["result"]) for n in self.notes(log)], [(TURN, "stopped")])
        self.assertEqual(self.runner.calls, 2)  # acceptance 3: the stopped turn never reaches the brain again
        self.assertNotIn(b"selam", self.runner.stdins[0])
        self.assertIn(b"kontrol", self.runner.stdins[0])
        self.assertEqual(self.phone.calls, [])  # acceptance 5
        after = talk_tg_out._replies(log.read())
        self.assertEqual({k: after[k] for k in replies}, replies)
        self.assertEqual(set(after) - set(replies), {"reply:" + CONTROL[6:]})  # no reply for the stopped turn
        self.assertEqual(snapshot(), before)  # acceptance 6

    def test_restart_with_a_damaged_stop_file_is_unknown_and_not_resent(self):
        self.stop_from_both_windows()
        self.svc.stop()

        def garbage(path):
            path.write_bytes(b"{garbage\n")

        def huge(path):
            with open(path, "ab") as handle:
                handle.write(b"x" * (jr.FILE_CAP + 1))

        def directory(path):
            path.unlink()
            path.mkdir()

        for i, damage in enumerate((garbage, huge, directory)):
            with self.subTest(damage.__name__):
                state, talk = self.tmp / f"state{i}", self.tmp / f"talk{i}.jsonl"
                shutil.copytree(self.state, state)
                shutil.copyfile(self.tmp / "talk" / LOG_NAME, talk)
                damage(state / jr.STOPS_FILE)
                box, log = Box(), KeyedFile(talk)
                self.assertEqual(turn_jobs.turn_state(state, TURN), turn_jobs.UNKNOWN)
                self.assertEqual(turn_jobs.recover_at_start(log, box, state, True), [(TURN, "unknown")])
                self.assertNotIn(TURN[6:], [item["id"] for item in box.items])
                self.assertEqual(talk_tg_out._replies(log.read()), {})
        self.assertEqual((self.runner.calls, self.phone.calls), (1, []))

    def test_hostile_turn_ids_are_refused(self):
        each(self, HOSTILE_TEXT, lambda bad: self.assertIsInstance(turn_jobs.turn_state(self.state, bad), jr.Refused))


class Box:
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


class SnapshotTests(unittest.TestCase):
    """F1 (ORCH-JOBCANARY1): writes other processes own are not ours; a write into our tree is."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for rel in ("jarvis/a.py", "scripts/a.py", "tests/a.py", "dev/a.py", "talk/a.txt", "data/a", "shard-summary.txt"):
            self.write(rel)
        for rel in ("jarvis/sub", ".claude"):  # parents of excluded dirs are ours, so they exist before
            (self.root / rel).mkdir()

    def write(self, rel, text="x"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="ascii") as handle:
            handle.write(text)

    def check(self, rels, equal):
        for rel in rels:
            with self.subTest(rel):
                before = snapshot(self.root)
                self.write(rel, "grown")
                (self.assertEqual if equal else self.assertNotEqual)(snapshot(self.root), before)

    def test_ci_shard_outputs_at_the_root_are_not_ours(self):
        self.check(("shard-summary.txt", "shard-report.json", "Shard-Report.JSON"), True)

    def test_cache_dirs_at_any_depth_and_case_are_not_ours(self):
        self.check((".ruff_cache/0/x", ".pytest_cache/v/lastfailed", ".mypy_cache/x", "X_CACHE/y",
                    "tests/.pytest_cache/x", "jarvis/sub/foo_cache/x"), True)

    def test_data_and_the_kept_exclusions_are_not_ours(self):
        self.check(("data/talk/x.jsonl", "Data/y", "build/x", "jarvis/__pycache__/a.pyc", ".git/index",
                    ".venv/x", "node_modules/x", ".claude/worktrees/other/x"), True)

    def test_writes_into_our_tree_are_seen(self):
        self.check(("jarvis/a.py", "scripts/b.py", "tests/b.py", "dev/b.py", "talk/state/job_stops.jsonl"), False)

    def test_nested_shard_files_and_data_like_names_are_seen(self):
        self.check(("tests/shard-summary.txt", "jarvis/shard-report.json", "jarvis/data/x", "data2/x", "database/x",
                    "data.txt", "cache/x", "cachedir/x", "x_cache", ".claude/x", ".claude/worktreesx/y"), False)

    def test_a_new_top_level_entry_is_seen(self):
        self.check(("new.txt",), False)
        before = snapshot(self.root)
        (self.root / "newdir").mkdir()
        self.assertNotEqual(snapshot(self.root), before)


if __name__ == "__main__":
    unittest.main()
