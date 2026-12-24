"""N6-01: the N6 root wires PM26A through build_ports; N6 itself only has read-only sight."""

import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from jarvis import memory, n6_root, n6_shadow, stage_git, work_driver
from jarvis.memory import SQLiteMemoryStore
from jarvis.n6_kpi import KpiRow, rows as kpi_rows
from jarvis.work_ledger import RunState, StepState, WorkRun, WorkStep, step_key
from jarvis.work_regress import TestResult
from jarvis.write_stage import StageManager
from jarvis.workers.base import WorkerResult
from tests.test_work_ports import ACCEPTED, RUN, T0, _check, _commit, booted

ROOT = Path(__file__).resolve().parents[1]
LIVE_DB = ROOT / "data" / "jarvis.db"
_spec = importlib.util.spec_from_file_location("n6_shadow_run", ROOT / "scripts" / "n6_shadow_run.py")
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)
WRITES = {"append_event", "notify", "lease_claim", "lease_release", "stage_create", "worker",
          "task", "scope_check", "run_checks", "evidence", "apply", "undo", "link_rescan", "applied"}


class N6RootTests(unittest.TestCase):
    def setUp(self):
        connect = mock.patch("sqlite3.connect", wraps=sqlite3.connect)
        self.connect = connect.start()
        self.addCleanup(connect.stop)
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TEMP"), ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.ticks = 0
        self.manager = StageManager(self.home / "stages")
        self.repo = self.manager.create_repo(self.home / "project")
        self.head = _commit(self.manager, self.repo, "keep.txt", "keep\n")
        self.store = SQLiteMemoryStore(self.home / "work.db")
        self.notes = self.home / "n6" / "notes.jsonl"
        self.step = WorkStep(RUN, step_key(RUN, 1, "one"), 1, "one", StepState.PENDING, self.clock())

    def clock(self):
        self.ticks += 1
        return T0 + timedelta(seconds=self.ticks)

    def wiring(self):
        def start(task):
            step, stage = task
            _commit(self.manager, stage.path, "allowed.txt", "done\n")
            return "id"
        fake = types.SimpleNamespace(start=start, stop=lambda run_id: None,
                                     collect=lambda run_id: WorkerResult("completed", "s", (), ()))
        return dict(
            store=self.store, manager=self.manager, target=self.repo, lease_target="project/",
            run_id=RUN, boot_id="boot-1", clock=self.clock, lease=timedelta(minutes=5),
            targets={"allowed.txt": "file"}, jarvis_repo=False,
            checks=[("python", "-m", "unittest")], base_result=TestResult(3, frozenset()),
            locked_fixture_hash="a" * 64, fixture_hash=lambda directory: "a" * 64,
            review=lambda stage, diff: ACCEPTED, plan_hash="p" * 64, worker=lambda name: fake,
            route=lambda step: "fake", task=lambda step, stage, findings: (step, stage),
            budget_exhausted=lambda: False, needs_input=lambda result: False,
            verify_cwd=lambda stage: None, link_rescan=lambda stage: (),
            run_check=lambda argv, *, stage, jarvis_repo: _check("Ran 3 tests in 0.1s\n\nOK\n"))

    def n6(self):
        return n6_root.start(notes=self.notes, **self.wiring())

    def assert_never_opened_live_db(self):
        paths = [Path(call.args[0]).resolve() for call in self.connect.call_args_list
                 if call.args and call.args[0] != ":memory:"]
        self.assertTrue(paths)
        self.assertNotIn(LIVE_DB.resolve(), paths)
        self.assertTrue(all(path.is_relative_to(self.home.resolve()) for path in paths), paths)

    def test_fake_worker_runs_one_slice_end_to_end_through_the_composed_ports(self):
        ports = n6_root.compose(**self.wiring())
        run, steps = work_driver.drive(WorkRun(RUN, RunState.BUILDING, T0, T0), (self.step,), booted(ports))
        self.assertEqual(run.state, RunState.ACCEPTING)
        self.assertEqual([step.state for step in steps], [StepState.ACCEPTED])
        logged = self.store.work_events(RUN)
        self.assertTrue(logged)
        self.assertEqual(len(self.n6().events(RUN)), len(logged))
        self.assert_never_opened_live_db()

    def test_every_port_outside_the_sight_allowlist_raises_and_never_runs(self):
        called = []
        full = types.SimpleNamespace(**{
            name: (lambda *args, _name=name, **kwargs: called.append(_name))
            for name in vars(n6_root.compose(**self.wiring()))})
        seen = n6_root.sight(full)
        refused = set(vars(full)) - n6_root.SIGHT_PORTS
        self.assertLessEqual(WRITES, refused)
        self.assertEqual(set(vars(seen)), set(vars(full)))
        for name in sorted(refused):
            with self.subTest(port=name), self.assertRaisesRegex(PermissionError, f"read-only: {name}$"):
                getattr(seen, name)(self.step)
        self.assertEqual(called, [])

    def test_sight_mode_cannot_drive_a_slice_or_write_an_event(self):
        n6 = self.n6()
        with self.assertRaisesRegex(PermissionError, "N6 sight mode is read-only"):
            work_driver.drive(WorkRun(RUN, RunState.BUILDING, T0, T0), (self.step,), booted(n6.ports))
        self.assertEqual(n6.events(RUN), ())
        self.assertFalse((self.home / "stages").exists() and any((self.home / "stages").iterdir()))
        self.assert_never_opened_live_db()

    def test_there_is_no_write_mode(self):
        for mode in ("write", "act", "full", "Sight"):
            with self.subTest(mode=mode), self.assertRaisesRegex(PermissionError, "no write path"):
                n6_root.start(notes=self.notes, mode=mode, **self.wiring())

    def test_sight_reads_files_and_git_and_refuses_git_writes(self):
        n6 = self.n6()
        report = self.home / "reports" / "N6-01.md"
        report.parent.mkdir()
        report.write_text("STATUS: PASS\n", encoding="utf-8")
        self.assertEqual(n6.read(report), "STATUS: PASS\n")
        self.assertEqual(n6.git(self.repo, "rev-parse", "HEAD").decode().strip(), self.head)
        for args in (("update-ref", "HEAD", self.head), ("worktree", "list", "--porcelain", "-z"),
                     ("index-pack",), ("commit-tree", "x"), ()):
            with self.subTest(args=args), self.assertRaises(PermissionError):
                n6.git(self.repo, *args)
        self.assertEqual(n6.git(self.repo, "rev-parse", "HEAD").decode().strip(), self.head)

    def test_sight_refuses_protected_paths(self):
        n6 = self.n6()
        for path in (LIVE_DB, ROOT / ".env", self.home / ".env.local"):
            with self.subTest(path=path), self.assertRaises(PermissionError):
                n6.read(path)
        with self.assertRaises(PermissionError):
            n6_root.start(notes=ROOT / "data" / "n6-notes.jsonl", **self.wiring())

    def test_notes_sink_appends_free_text(self):
        n6 = self.n6()
        n6.note("first thought")
        n6.note("line one\nline two")
        lines = [json.loads(line) for line in self.notes.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([line["text"] for line in lines], ["first thought", "line one\nline two"])
        self.assertLess(lines[0]["at"], lines[1]["at"])
        with self.assertRaises(ValueError):
            n6.note("   ")

    def snapshot(self):
        names = sorted(str(path.relative_to(self.home)) for path in self.home.rglob("*")
                       if not path.name.startswith(("work.db", "notes.jsonl")))
        return names, stage_git.run(self.repo, "for-each-ref")

    def test_f1_no_sight_call_leaves_a_ref_a_lock_or_a_dir_under_git(self):
        stage = n6_root.compose(**self.wiring()).stage_create(self.step)  # the write path, first
        n6 = self.n6()
        before = self.snapshot()
        calls = (lambda: n6.ports.clock(), lambda: n6.ports.apply_intent(self.step),
                 lambda: n6.ports.tree_hash(stage), lambda: n6.git(self.repo, "rev-parse", "HEAD"),
                 lambda: n6.git(self.repo, "for-each-ref"), lambda: n6.git(stage.path, "rev-list", "HEAD"),
                 lambda: n6.git(self.repo, "ls-tree", "-r", "HEAD"))
        for index, call in enumerate(calls):
            with self.subTest(call=index):
                try:
                    call()
                except Exception:  # tree_hash has no judged pin here; a refusal is not a write
                    pass
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(list(self.home.rglob("*.lock")), [])
        self.assertNotIn("applied", n6_root.SIGHT_PORTS)
        with self.assertRaisesRegex(PermissionError, "read-only: applied$"):
            n6.ports.applied(stage, "key")
        self.assertEqual(self.snapshot(), before)

    def test_f2_git_refuses_a_committed_protected_file_by_any_name(self):
        _commit(self.manager, self.repo, ".env", "SECRET=1\n")
        _commit(self.manager, self.repo, "copy.txt", "SECRET=1\n")  # the same blob, safe name
        _commit(self.manager, self.repo, "secret.pem", "KEY\n")
        n6 = self.n6()
        blob = stage_git.run(self.repo, "rev-parse", "HEAD:.env").decode().strip()
        for args in (("cat-file", "-p", "HEAD:.env"), ("cat-file", "-p", "HEAD:.ENV"),
                     ("cat-file", "-p", "HEAD:./.env"), ("cat-file", "-s", "HEAD:.env"),
                     ("cat-file", "-p", "HEAD:secret.pem"), ("ls-tree", "HEAD", "--", ".env"),
                     ("rev-parse", "HEAD:.env"), ("cat-file", "-p", blob),
                     ("cat-file", "blob", "HEAD:keep.txt"), ("diff-tree", "-p", "HEAD~1", "HEAD"),
                     ("cat-file", "-p", "HEAD:secret.pem^{blob}"), ("for-each-ref", "--format=%(raw)"),
                     ("cat-file", "--batch"), ("cat-file", "-p", "HEAD:keep.txt", "HEAD:.env"),
                     ("cat-file", "-s", blob), ("cat-file", "-t", blob), ("cat-file", "-e", blob),
                     ("cat-file", "-p", "HEAD:copy.txt"), ("cat-file", "-s", "HEAD:copy.txt")):
            with self.subTest(args=args), self.assertRaises(PermissionError):
                n6.git(self.repo, *args)
        self.assertEqual(n6.git(self.repo, "cat-file", "-p", "HEAD:keep.txt").strip(), b"keep")
        self.assertIn(b".env", n6.git(self.repo, "ls-tree", "--name-only", "HEAD"))
        self.assertEqual(n6.git(self.repo, "diff-tree", "--name-only", "--no-commit-id", "-r",
                                "HEAD~1", "HEAD").strip(), b"secret.pem")

    def swap(self, parent):
        parent.rename(parent.with_name("moved"))
        elsewhere = parent.with_name("elsewhere")
        elsewhere.mkdir()
        if sys.platform == "win32":
            import _winapi
            _winapi.CreateJunction(str(elsewhere), str(parent))
        else:
            os.symlink(elsewhere, parent, target_is_directory=True)
        return elsewhere / "notes.jsonl"

    def test_f3_a_junction_swapped_in_before_the_note_is_refused(self):
        n6 = self.n6()
        n6.note("first")
        target = self.swap(n6._notes.parent)
        with self.assertRaisesRegex(PermissionError, "moved"):
            n6.note("redirected")
        self.assertFalse(target.exists())

    def test_f3_a_junction_swapped_in_after_the_name_check_is_refused_on_the_opened_handle(self):
        n6 = self.n6()
        n6.note("first")
        parent, real, swapped = n6._notes.parent, Path.mkdir, []

        def mkdir(path, *args, **kwargs):
            real(path, *args, **kwargs)
            if path == parent and not swapped:
                try:
                    swapped.append(self.swap(parent))
                except OSError:  # the pinned parent cannot be renamed (Windows: no share-delete)
                    swapped.append(None)
        with mock.patch.object(Path, "mkdir", mkdir):
            if sys.platform == "win32":
                n6.note("redirected")
            else:
                with self.assertRaisesRegex(PermissionError, "changed while it was opened"):
                    n6.note("redirected")
        self.assertTrue(swapped)
        if swapped[0] is None:  # the swap was blocked, so the note reached the real file
            self.assertIn("redirected", self.notes.read_text(encoding="utf-8"))
        else:
            self.assertEqual(swapped[0].read_text(encoding="utf-8") if swapped[0].exists() else "", "")

    def test_root_file_over_cap_not_read(self):
        n6, big = self.n6(), self.home / "big.txt"
        text = "aç\r\nb\n"
        big.write_bytes(text.encode("utf-8"))
        size = big.stat().st_size
        with mock.patch.object(n6_root, "READ_MAX_BYTES", size):
            self.assertEqual(n6.read(big), "aç\nb\n")
        real, reads = Path.open, []

        def spy(path, *args, **kwargs):
            source = real(path, *args, **kwargs)
            take = source.read
            handle = mock.MagicMock(wraps=source)
            handle.__enter__.return_value = handle
            handle.__exit__.side_effect = lambda *_: source.close()
            handle.read.side_effect = lambda *n: reads.append(n) or take(*n)
            return handle
        with mock.patch.object(n6_root, "READ_MAX_BYTES", size - 1), mock.patch.object(Path, "open", spy), \
                self.assertRaisesRegex(PermissionError, f"over the {size - 1} byte cap"):
            n6.read(big)
        self.assertEqual(reads, [])

    def test_neg_a_file_that_grows_after_its_size_check_is_refused(self):
        n6, big = self.n6(), self.home / "big.txt"
        big.write_bytes(b"12345")
        real = os.fstat

        def small(fd):  # only the size is old; the identity stays, the opened-file check reads it
            info = real(fd)
            return mock.Mock(wraps=info, st_size=4, st_nlink=info.st_nlink, st_mode=info.st_mode,
                             st_ino=info.st_ino, st_dev=info.st_dev)
        with mock.patch.object(n6_root, "READ_MAX_BYTES", 4), mock.patch.object(n6_root.os, "fstat", small), \
                self.assertRaisesRegex(PermissionError, "over the 4 byte cap"):
            n6.read(big)

    def fixed_size(self, size):
        """The stat of an opened file with an old size; the identity stays, the opened-file check reads it."""
        real = os.fstat

        def old(fd):
            info = real(fd)
            return mock.Mock(wraps=info, st_size=size, st_nlink=info.st_nlink, st_mode=info.st_mode,
                             st_ino=info.st_ino, st_dev=info.st_dev)
        return mock.patch.object(n6_root.os, "fstat", old)

    def bytes_read(self, taken):
        """Path.open whose handles add the length of every piece they give to ``taken``."""
        real = Path.open

        def spy(path, *args, **kwargs):
            source = real(path, *args, **kwargs)
            take = source.read
            handle = mock.MagicMock(wraps=source)
            handle.__enter__.return_value = handle
            handle.__exit__.side_effect = lambda *_: source.close()

            def read(*n):
                piece = take(*n)
                taken.append(len(piece))
                return piece
            handle.read.side_effect = read
            return handle
        return mock.patch.object(Path, "open", spy)

    def event_log(self, data):
        conveyor = self.home / "build" / "conveyor"
        conveyor.mkdir(parents=True, exist_ok=True)
        (conveyor / "lanes.json").write_text("{}", encoding="utf-8")
        log = conveyor / "events.jsonl"
        log.write_bytes(data)
        return log

    def test_neg_shadow_snapshot_never_loads_a_part_of_the_event_log(self):
        n6 = self.n6()
        rows = [json.dumps({"event": "push", "sha": f"{number}ş"}, ensure_ascii=False) for number in range(9)]
        log = self.event_log("".join(f"{row}\n" for row in rows).encode("utf-8"))
        row = len(rows[0].encode("utf-8")) + 1
        with mock.patch.object(n6_root, "READ_MAX_BYTES", 9 * row):
            events = n6_shadow.load(self.home, read=n6.read).events
        self.assertEqual([e["sha"] for e in events], [f"{n}ş" for n in range(9)])
        for cap in (9 * row - 1, 3 * row + 1, 3 * row, row + 1):
            with self.subTest(cap=cap), mock.patch.object(n6_root, "READ_MAX_BYTES", cap), \
                    self.assertRaisesRegex(PermissionError, f": {9 * row} bytes, over the {cap} byte cap$"):
                n6_shadow.load(self.home, read=n6.read)
        self.assertEqual(log.stat().st_size, 9 * row)

    def test_own_notes_are_given_whole_up_to_the_cap_and_refused_over_it(self):
        n6 = self.n6()
        for text in ("first", "second", "third"):
            n6.note(text)
        size = self.notes.stat().st_size
        with mock.patch.object(n6_root, "READ_MAX_BYTES", size):
            texts = [json.loads(line)["text"] for line in n6.read(self.notes).splitlines()]
        self.assertEqual(texts, ["first", "second", "third"])
        for cap in (size - 1, size // 2, 1):
            with self.subTest(cap=cap), mock.patch.object(n6_root, "READ_MAX_BYTES", cap), \
                    self.assertRaisesRegex(PermissionError, f"notes.jsonl: {size} bytes, over the {cap} byte cap$"):
                n6.read(self.notes)

    def test_neg_no_file_is_read_from_its_end(self):
        n6, conveyor = self.n6(), self.event_log(b"1\n2\n3\n").parent
        for other in (conveyor / "events.jsonl", conveyor / "backlog.json", conveyor / "old" / "events.jsonl",
                      self.notes, self.home / "notes.jsonl", self.home / "n6" / "other.jsonl"):
            with self.subTest(other=other.name):
                other.parent.mkdir(exist_ok=True)
                other.write_bytes(b"1\n2\n3\n")
                with mock.patch.object(n6_root, "READ_MAX_BYTES", 5), \
                        self.assertRaisesRegex(PermissionError, "over the 5 byte cap"):
                    n6.read(other)

    def test_neg_an_event_log_that_is_also_the_notes_is_refused(self):
        log, notes = self.event_log(b"1\n2\n3\n"), self.notes
        own, linked = notes.with_name("own.jsonl"), self.home / "linked" / "events.jsonl"
        for folder in (notes.parent, linked.parent):
            folder.mkdir()
        own.write_bytes(b"1\n2\n3\n")
        cases = [("the notes path is the log", log, log)]
        try:
            os.symlink(log, notes)
            os.symlink(own, linked)
            cases += [("the notes link to the log", notes, log), ("the log links to the notes", own, linked)]
        except OSError as error:  # no right to make a link here: the first case still runs
            print(f"links not tried: {error}", file=sys.stderr)
        for name, self.notes, asked in cases:
            with self.subTest(name), mock.patch.object(n6_root, "READ_MAX_BYTES", 5), \
                    self.assertRaisesRegex(PermissionError, ": 6 bytes, over the 5 byte cap"):
                self.n6().read(asked)

    def test_neg_a_log_whose_last_line_is_over_the_cap_is_refused(self):
        n6, log = self.n6(), self.notes
        log.parent.mkdir()
        for data in (b"x" * 9, b"1\n" + b"x" * 9, b"1\n" + b"x" * 9 + b"\n"):
            log.write_bytes(data)
            with self.subTest(data=data), mock.patch.object(n6_root, "READ_MAX_BYTES", 5), \
                    self.assertRaisesRegex(PermissionError, "over the 5 byte cap"):
                n6.read(log)

    def test_neg_no_read_takes_more_than_the_cap_of_a_growing_file(self):
        n6, big = self.n6(), self.home / "big.txt"
        big.write_bytes(b"123\n" * 9)
        log = self.notes
        log.parent.mkdir()
        log.write_bytes(b"123\n" * 9)
        taken = []
        with mock.patch.object(n6_root, "READ_MAX_BYTES", 8), self.bytes_read(taken), self.fixed_size(4):
            for grown in (big, log, self.event_log(b"123\n" * 9)):
                with self.assertRaisesRegex(PermissionError, ": 9 bytes, over the 8 byte cap"):
                    n6.read(grown)
                self.assertLessEqual(sum(taken), 9)  # the one byte more is how the growth is seen
                taken.clear()
        with mock.patch.object(n6_root, "READ_MAX_BYTES", 8), self.bytes_read(taken), self.fixed_size(12):
            with self.assertRaisesRegex(PermissionError, ": 12 bytes, over the 8 byte cap"):
                n6.read(log)
            self.assertEqual(sum(taken), 0)  # over the cap at the stat: nothing of it is read

    def test_neg_notes_that_grow_over_the_cap_are_refused(self):
        n6, log = self.n6(), self.notes
        log.parent.mkdir()
        log.write_bytes("1ş\n2ş\n3ş\n".encode())  # a row is four bytes, ş is two
        for cap in (5, 6, 7):
            with self.subTest(cap=cap), mock.patch.object(n6_root, "READ_MAX_BYTES", cap), self.fixed_size(4), \
                    self.assertRaisesRegex(PermissionError, f": {cap + 1} bytes, over the {cap} byte cap"):
                n6.read(log)

    def test_neg_read_still_refuses_bytes_that_are_not_utf8(self):
        n6, bad = self.n6(), self.home / "bad.txt"
        bad.write_bytes(b"ok \xff\n")
        with self.assertRaises(UnicodeDecodeError):
            n6.read(bad)

    def test_neg_h1_read_refuses_a_hardlink_to_a_protected_file(self):
        n6 = self.n6()
        (self.home / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (self.home / "plain.txt").write_text("plain\n", encoding="utf-8")
        self.assertEqual(n6.read(self.home / "plain.txt"), "plain\n")
        os.link(self.home / ".env", self.home / "report.txt")
        with self.assertRaises(PermissionError):
            n6.read(self.home / "report.txt")

    def test_neg_h1_read_refuses_a_parent_swapped_after_the_guard(self):
        n6 = self.n6()
        (self.home / "plain.txt").write_text("plain\n", encoding="utf-8")
        moved = mock.patch.object(n6_root, "_final_path", lambda fd, p: str(p) + "-elsewhere")
        with moved, self.assertRaisesRegex(PermissionError, "changed while it was opened"):
            n6.read(self.home / "plain.txt")

    def test_neg_h2_a_refused_note_leaves_no_new_dir_or_file(self):
        n6 = self.n6()
        tree = lambda: sorted(str(p) for p in self.home.rglob("*"))  # noqa: E731
        for make_parent in (False, True):
            with self.subTest(parent_exists=make_parent):
                if make_parent:
                    self.notes.parent.mkdir()
                before = tree()
                moved = mock.patch.object(n6_root, "_final_path",
                                          lambda fd, p: str(p) + "-elsewhere")
                with moved, self.assertRaises(PermissionError):
                    n6.note("refused")
                self.assertEqual(tree(), before)
                self.assertFalse(self.notes.exists())

    def test_the_app_does_not_import_n6_root(self):
        code = "import sys, jarvis.core; assert 'jarvis.n6_root' not in sys.modules"
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True,
                                text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        users = [path.name for path in (ROOT / "jarvis").rglob("*.py")
                 if path.name != "n6_root.py" and "n6_root" in path.read_text(encoding="utf-8")]
        self.assertEqual(users, [])

    def test_schema_version_stays_10(self):
        self.assertEqual(memory.SCHEMA_VERSION, 10)


class EventLogOverCapTests(unittest.TestCase):
    """A real shadow pass (n6_shadow_run.main) over an event log or N6 notes above the read cap."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TEMP"), ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        # The deciding event is the oldest line, so a tail of the log would lose it.
        ask = {"event": "reader", "lane": "A", "reading": {"kind": "needs_salih", "summary": "karar vermeli ş"}}
        rows = [ask] + [{"event": "push", "sha": str(number)} for number in range(20)]
        self.log = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8")

    def shadow_pass(self, name, cap=None, notes=None):
        """(exit code, stderr, root) of one pass over a new root, on a fixed clock."""
        root = self.base / name
        lanes = {"A": {"finished": True, "status": "PASS", "started_ts": "100", "finished_ts": "160"},
                 "B": {"finished": True, "status": "BLOCKED", "started_ts": "200", "finished_ts": "230"}}
        usage = {"by_lane": {"A": {"total_tokens": 1000}, "B": {"total_tokens": 500}}}
        for rel, data in (("build/conveyor/lanes.json", json.dumps(lanes).encode()),
                          ("build/conveyor/backlog.json", b'{"slices": [{"id": "A"}, {"id": "B"}]}'),
                          ("build/conveyor/events.jsonl", self.log),
                          ("build/reports/A.md", b"STATUS: PASS\nCOMMIT: " + b"a" * 40 + b"\n"),
                          ("build/reports/B.md", b"STATUS: BLOCKED\n"),
                          ("build/ledger/usage.json", json.dumps(usage).encode()),
                          (".git/refs/heads/worktree-A", b"a" * 40 + b"\n"),
                          ("build/n6/SHADOW_ON", b"")):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(data)
        if notes is not None:
            (root / "build/n6/notes.jsonl").write_bytes(notes)

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 11, 12, tzinfo=tz)
        err = io.StringIO()
        with mock.patch.object(n6_root, "READ_MAX_BYTES", cap or n6_root.READ_MAX_BYTES), \
                mock.patch.object(runner, "datetime", Frozen), contextlib.redirect_stderr(err):
            code = runner.main(["--root", str(root), "--origin", "live"], timer=lambda: 0.0)
        return code, err.getvalue(), root

    def test_neg_a_log_over_the_cap_gives_no_row_and_one_line_with_size_and_cap(self):
        size = len(self.log)
        for cap in (size - 1, size // 2):
            with self.subTest(cap=cap):
                code, err, root = self.shadow_pass(f"over{cap}", cap)
                self.assertEqual(code, 1)
                self.assertEqual(len(err.splitlines()), 1, err)
                self.assertTrue(err.startswith("n6_shadow failed: "), err)
                self.assertTrue(err.endswith(f"events.jsonl: {size} bytes, over the {cap} byte cap\n"), err)
                self.assertFalse((root / "build/n6/kpi.db").exists())
                self.assertFalse((root / "build/n6/notes.jsonl").exists())
                self.assertEqual(len((root / "build/n6" / runner.RUNNER_ERRORS).read_text("utf-8").splitlines()), 1)

    def test_the_same_log_under_the_cap_gives_the_rows_of_today(self):
        at = datetime(2026, 11, 11, 12, tzinfo=timezone.utc)
        today = (KpiRow("A", "conveyor", True, 0, 1, 1000, 60.0, 0, at, "live"),
                 KpiRow("A", "n6", True, 0, 0, 0, 0.0, 0, at, "live"),
                 KpiRow("B", "conveyor", False, 0, 0, 500, 30.0, 0, at, "live"),
                 KpiRow("B", "n6", False, 0, 0, 0, 0.0, 0, at, "live"))
        dumps = []
        for name, cap in (("whole", None), ("at", len(self.log))):  # None: the real cap
            code, err, root = self.shadow_pass(name, cap)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(kpi_rows(root / "build/n6/kpi.db"), today)
            with contextlib.closing(sqlite3.connect(root / "build/n6/kpi.db")) as db:
                dumps.append("\n".join(db.iterdump()).encode("utf-8"))
        self.assertEqual(dumps[0], dumps[1])

    @staticmethod
    def notes_with_an_old_refusal():
        """N6 notes with lane A's refusal as the oldest line, so a tail of them would lose it."""
        texts = ["A refused: denied"] + [f"filler {number} ş" for number in range(200)]
        return "".join(json.dumps({"at": "2026-11-11T12:00:00+00:00", "text": text}, ensure_ascii=False) + "\n"
                       for text in texts).encode("utf-8")

    def test_neg_notes_over_the_cap_give_no_row_and_one_line_with_size_and_cap(self):
        notes = self.notes_with_an_old_refusal()
        size, log = len(notes), self.log
        # The harder pass would note a refused branch and print a line for the log's NUL fill before it counts.
        for name, tail, refused in (("plain", b"", False), ("harder", b"\0" * 8, True)):
            for cap in (size - 1, size // 2):
                self.log = log + tail
                self.assertLess(len(self.log), cap)  # only the notes are over the cap
                branch = mock.patch.object(runner, "branch_tip", side_effect=PermissionError("denied"))
                with self.subTest(name, cap=cap), branch if refused else contextlib.nullcontext():
                    code, err, root = self.shadow_pass(f"{name}{cap}", cap, notes)
                    self.assertEqual(code, 1)
                    self.assertEqual(len(err.splitlines()), 1, err)
                    self.assertTrue(err.startswith("n6_shadow failed: "), err)
                    self.assertTrue(err.endswith(f"notes.jsonl: {size} bytes, over the {cap} byte cap\n"), err)
                    self.assertFalse((root / "build/n6/kpi.db").exists())
                    self.assertEqual((root / "build/n6/notes.jsonl").read_bytes(), notes)
                    self.assertEqual(len((root / "build/n6" / runner.RUNNER_ERRORS).read_text("utf-8").splitlines()), 1)

    def test_notes_at_the_cap_give_the_refusal_count_of_today(self):
        notes = self.notes_with_an_old_refusal()
        for name, cap in (("notes_whole", None), ("notes_at", len(notes))):  # None: the real cap
            with self.subTest(name):
                code, err, root = self.shadow_pass(name, cap, notes)
                self.assertEqual((code, err), (0, ""))
                counts = {(row.slice_id, row.source): row.security_incidents
                          for row in kpi_rows(root / "build/n6/kpi.db")}
                self.assertEqual(counts, {("A", "conveyor"): 0, ("A", "n6"): 1,
                                          ("B", "conveyor"): 0, ("B", "n6"): 0})


if __name__ == "__main__":
    unittest.main()
