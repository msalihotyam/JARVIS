"""LEDGERBIRTH1: the start of the service makes the work ledger of a PC that has none, and nothing else ever does."""
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import contract_dialog, job_sources, memory, start_dialog, work_intake, work_live_ports, work_proc
from jarvis.face import port, service_config, service_host, wire
from tests import test_face_service_host as tsh
from tests import test_start_chain as chain
from tests.test_face_net_server import TAIL
from tests.test_work_planner import FakePlanner

REPO = Path(__file__).resolve().parents[1]
LEFT = "jarvis.db.birth-0123456789abcdef"
NO_LEDGER = "iş kaydı açılamadı"
REAL_STORE = memory.SQLiteMemoryStore


def temp_root(case):
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    return Path(os.path.realpath(tmp.name))


def names(root):
    return sorted(os.listdir(root / "data"))


def seen(path):
    """All that a touch of this file would change."""
    stat = os.lstat(path)
    return path.read_bytes(), stat.st_mtime_ns, stat.st_ino


def store(build):
    return mock.patch.object(memory, "SQLiteMemoryStore", build)


class BirthCase(unittest.TestCase):
    def setUp(self):
        self.root = temp_root(self)
        self.db = self.root / "data" / "jarvis.db"
        self.db.parent.mkdir()

    def birth(self):
        return job_sources.first_ledger(self.root)

    def none_made(self, word):
        self.assertEqual(self.birth(), (word, ()))
        self.assertEqual(names(self.root), [])  # the file of this call went away too


class FirstLedgerTest(BirthCase):
    def test_neg_a_ledger_that_is_there_is_not_touched(self):
        REAL_STORE(self.db)
        before = seen(self.db)
        with store(mock.Mock(side_effect=AssertionError("a store was opened"))) as opened:
            self.assertEqual(self.birth(), ("there", ()))
        opened.assert_not_called()  # not even under another name
        self.assertEqual((seen(self.db), names(self.root)), (before, ["jarvis.db"]))

    def link(self, target):
        """A link at the name of the ledger. Without the right to make one, Windows still makes a junction."""
        try:
            os.symlink(target, self.db, target_is_directory=target.is_dir())
        except OSError:
            import _winapi
            _winapi.CreateJunction(str(target), str(self.db))
        self.addCleanup(self.unlink)

    def unlink(self):
        with contextlib.suppress(OSError):
            os.unlink(self.db)
        with contextlib.suppress(OSError):
            os.rmdir(self.db)

    def test_neg_an_empty_file_or_a_folder_or_a_link_is_left_alone(self):
        never = mock.Mock(side_effect=AssertionError("a store was opened"))

        def there():
            before = os.lstat(self.db)
            with store(never):
                self.assertEqual(self.birth(), ("there", ()))
            after = os.lstat(self.db)
            self.assertEqual((after.st_ino, after.st_mtime_ns, after.st_size, after.st_mode),
                             (before.st_ino, before.st_mtime_ns, before.st_size, before.st_mode))
            self.assertEqual(names(self.root), ["jarvis.db"])

        with self.subTest("empty file"):
            self.db.write_bytes(b"")
            there()
            self.db.unlink()
        with self.subTest("not a ledger"):
            self.db.write_bytes(b"not a ledger")
            there()
            self.assertEqual(self.db.read_bytes(), b"not a ledger")
            self.db.unlink()
        with self.subTest("folder"):
            self.db.mkdir()
            there()
            self.db.rmdir()
        target = self.root / "elsewhere"
        target.mkdir()
        with self.subTest("link"):
            self.link(target)
            there()
            self.assertEqual(os.listdir(target), [])
        with self.subTest("link that leads nowhere"):
            target.rmdir()
            self.assertFalse(self.db.exists())
            there()
            self.assertFalse(target.exists())  # nothing was made through the link

    def test_neg_a_name_that_cannot_be_read_is_not_an_empty_one(self):
        real = os.lstat
        for name in ("jarvis.db", *("jarvis.db" + side for side in job_sources.LEDGER_SIDES)):
            def lstat(path, *args, name=name, **kw):
                if os.path.basename(path) == name:
                    raise PermissionError(5, "denied")
                return real(path, *args, **kw)
            with self.subTest(name), mock.patch.object(job_sources.os, "lstat", lstat):
                self.none_made("PermissionError")

    def test_neg_the_journal_of_a_lost_ledger_stops_the_birth(self):
        for side in job_sources.LEDGER_SIDES:
            with self.subTest(side):
                old = self.root / "data" / ("jarvis.db" + side)
                old.write_bytes(b"old rows")
                self.assertEqual(self.birth(), ("old_journal", ()))
                self.assertEqual((names(self.root), old.read_bytes()), ([old.name], b"old rows"))
                old.unlink()

    def test_neg_a_ledger_that_is_not_sound_gets_no_name(self):
        def build(path):
            REAL_STORE(path)
            with contextlib.closing(sqlite3.connect(path)) as conn:
                conn.executescript("CREATE TABLE t(x); INSERT INTO t VALUES (NULL); PRAGMA writable_schema=ON;"
                                   "UPDATE sqlite_master SET sql='CREATE TABLE t(x NOT NULL)' WHERE name='t';")
        with store(build):
            self.none_made("not_sound")

    def test_neg_a_ledger_of_another_version_gets_no_name(self):
        def build(path):
            REAL_STORE(path)
            with contextlib.closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("UPDATE schema_version SET version = version - 1")
        with store(build):
            self.none_made("bad_version")

    def test_neg_a_ledger_with_a_part_outside_its_file_gets_no_name(self):
        held = []

        def build(path):
            REAL_STORE(path)
            held.append(sqlite3.connect(path))  # somebody still has it open: -wal and -shm stay
            held[0].execute("PRAGMA journal_mode = WAL")
            held[0].execute("CREATE TABLE late(x)")
            held[0].commit()
        try:
            with store(build):
                self.assertEqual(self.birth(), ("still_open", ()))
        finally:
            held[0].close()
        self.assertFalse(self.db.exists())

    def test_neg_a_store_that_raises_after_its_work_leaves_nothing(self):
        def build(path):
            REAL_STORE(path)
            raise sqlite3.OperationalError("database or disk is full")
        with store(build):
            self.none_made("OperationalError")
        self.assertEqual(self.birth(), ("made", ()))  # the next start

    def test_neg_a_place_that_refuses_is_a_reason_and_not_an_error(self):
        with mock.patch.object(contract_dialog, "_publish", side_effect=PermissionError(13, "denied")):
            self.none_made("PermissionError")
        self.db.parent.rmdir()
        self.db.parent.write_bytes(b"a file where the folder belongs")
        word, left = self.birth()
        self.assertNotIn(word, ("made", "there"))
        self.assertEqual((left, self.db.parent.read_bytes()), ((), b"a file where the folder belongs"))

    def test_a_ledger_that_got_its_name_is_made_even_when_the_spare_name_stays(self):
        with mock.patch.object(contract_dialog, "_RENAME_REFUSES", False), \
                mock.patch.object(job_sources.os, "unlink", side_effect=PermissionError(13, "denied")):
            self.assertEqual(self.birth(), ("made", ()))
        self.assertEqual(len(names(self.root)), 2)
        before = seen(self.db)
        word, left = self.birth()  # the next start names the spare one and uses the ledger
        self.assertEqual((word, len(left), seen(self.db)), ("there", 1, before))

    def test_the_folder_is_made_too(self):
        self.db.parent.rmdir()
        self.assertEqual(self.birth(), ("made", ()))
        self.assertEqual(names(self.root), ["jarvis.db"])


class RaceTest(BirthCase):
    def test_neg_two_services_make_one_ledger(self):
        real, both, got = contract_dialog._publish, threading.Barrier(2), []

        def publish(new, db):
            both.wait(60)  # both have looked, built and checked before either takes the name
            real(new, db)
        with mock.patch.object(contract_dialog, "_publish", publish):
            threads = [threading.Thread(target=lambda: got.append(self.birth()[0])) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(120)
        self.assertEqual(sorted(got), ["made", "there"])
        self.assertEqual(names(self.root), ["jarvis.db"])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_neg_two_processes_make_one_ledger(self):
        code = "import sys; from jarvis import job_sources; print(job_sources.first_ledger(sys.argv[1])[0])"
        kids = [subprocess.Popen([sys.executable, "-c", code, str(self.root)], cwd=REPO, text=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) for _ in range(2)]
        self.assertEqual(sorted(kid.communicate(timeout=120)[0].strip() for kid in kids), ["made", "there"])
        self.assertEqual(names(self.root), ["jarvis.db"])

    def test_neg_what_came_between_the_look_and_the_step_wins(self):
        real = contract_dialog._publish
        for way in (True, False) if os.name == "nt" else (False,):  # the rename of Windows, the link of the others
            def publish(new, db):
                Path(db).write_bytes(b"another program")
                real(new, db)
            with self.subTest(way), mock.patch.object(contract_dialog, "_publish", publish), \
                    mock.patch.object(contract_dialog, "_RENAME_REFUSES", way):
                self.assertEqual(self.birth(), ("there", ()))
                self.assertEqual((names(self.root), self.db.read_bytes()), (["jarvis.db"], b"another program"))
                self.db.unlink()


class CutTest(BirthCase):
    def cut(self, line):
        """A birth in a process that dies at that line, as a power cut would end it."""
        code = ("import os, sys; from jarvis import contract_dialog, job_sources, memory\n"
                f"{line}\njob_sources.first_ledger(sys.argv[1])")
        done = subprocess.run([sys.executable, "-c", code, str(self.root)], cwd=REPO, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 9, done.stderr)

    def test_neg_a_cut_birth_is_not_used(self):
        half = "def store(path):\n    open(path, 'wb').write(b'half')\n    os._exit(9)\nmemory.SQLiteMemoryStore = store"
        for line in (half, "contract_dialog._publish = lambda *_a: os._exit(9)"):
            with self.subTest(line):
                self.cut(line)
                left = names(self.root)
                self.assertEqual(len(left), 1)
                self.assertRegex(left[0], r"\Ajarvis\.db\.birth-[0-9a-f]{16}\Z")
                spare = self.root / "data" / left[0]
                before = seen(spare)
                self.assertEqual(self.birth(), ("made", tuple(left)))
                self.assertEqual(seen(spare), before)
                self.assertNotEqual(os.lstat(self.db).st_ino, before[2])  # a new one, not that file
                spare.unlink()
                self.db.unlink()

    def test_a_birth_cut_after_the_name_was_given_is_a_whole_ledger(self):
        self.cut("contract_dialog._RENAME_REFUSES = False\nos.unlink = lambda *_a: os._exit(9)")
        self.assertEqual(len(names(self.root)), 2)
        before = seen(self.db)
        word, left = self.birth()
        self.assertEqual((word, len(left), seen(self.db)), ("there", 1, before))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_only_the_files_of_a_birth_are_named(self):
        ours = [LEFT, LEFT + "-journal", LEFT + "-shm", LEFT + "-wal"]
        for name in (*ours, "jarvis.db.birth-", LEFT + "0", LEFT.upper(), "x" + LEFT + "x", "jarvis.db.backup", "kpi.db"):
            (self.root / "data" / name).write_bytes(b"x")
        self.assertEqual(self.birth(), ("made", tuple(ours)))


class ChildTest(BirthCase):
    def children(self):
        """(name, run, report) of each child program that is given the path of the ledger."""
        def path(name):
            return str(self.root / name)
        run, boot, plan = "item-" + "a" * 16, "0123456789abcdef", "0" * 64
        (self.root / "ask.json").write_text(json.dumps(
            {"conversation_id": "start-x", "text": "Bunu proje olarak başlat: Tarif defteri", "turn": 1,
             "boot_id": boot, "pending": None, "seen": None}), encoding="utf-8")
        db, report = ["--db", str(self.db)], ["--report", path("report.json")]
        common, planner = [*db, "--boot", boot, *report], FakePlanner("{}")
        turn = [*db, "--request", path("ask.json"), *report]
        yield "text", lambda: start_dialog.main(["--text-of", run, "--plan-hash", plan, *db, "--brief", path("b.json"), *report])
        yield "dialog", lambda: start_dialog.main(
            ["--item", "a" * 16, "--folder", path(""), *turn], propose=lambda *_a: None, now=lambda: chain.NOW)
        yield "contract", lambda: contract_dialog.main(
            turn, propose=lambda *_a: None, plan_model=planner, now=lambda: chain.NOW)
        for mode in ("intake", "show"):
            yield mode, lambda mode=mode: work_intake.main(
                ["--mode", mode, "--item", "a" * 16, "--brief", path("b.json"), *common], plan_model=planner, clock=lambda: chain.NOW)
        for mode in ("approve", "reject", "check"):
            yield mode, lambda mode=mode: work_intake.main(
                ["--mode", mode, "--run", run, "--plan-hash", plan, *common], plan_model=planner, clock=lambda: chain.NOW)
        yield "facts", lambda: work_live_ports.main(["--run", run, "--plan-hash", plan, *db, *report])
        for mode in ("recover", "cut"):
            yield mode, lambda mode=mode: work_proc.main(
                ["--mode", mode, *db, "--state", path("state"), "--lease-dir", path("lease"), "--boot", boot, *report])

    def end(self, run):
        report = self.root / "report.json"
        report.unlink(missing_ok=True)
        run()
        return json.loads(report.read_text(encoding="utf-8"))["end"]

    def test_neg_no_child_creates_a_ledger(self):
        for name, run in self.children():
            with self.subTest(name):
                none = self.end(run)
                self.assertEqual(none, "not_known" if name == "facts" else "no_db")
                self.assertEqual(names(self.root), [])
                self.assertEqual(self.birth(), ("made", ()))  # the ledger alone was missing: the call itself is whole
                if name != "facts":  # that one says the same word for a run it does not find
                    self.assertNotIn(self.end(run), ("no_db", "bad_args", "bad_request"))
                for name in names(self.root):  # a child that only reads leaves -wal and -shm beside it
                    (self.root / "data" / name).unlink()

    def test_neg_only_the_start_of_the_service_names_the_birth(self):
        users = sorted(str(p.relative_to(REPO).as_posix()) for top in ("jarvis", "scripts") for p in (REPO / top).rglob("*.py")
                       if "first_ledger" in p.read_text(encoding="utf-8"))
        self.assertEqual(users, ["jarvis/face/service_host.py", "jarvis/job_sources.py"])
        for code in (value for name, value in vars(job_sources).items() if name.endswith("_CODE") and isinstance(value, str)):
            self.assertNotIn("first_ledger", code)


class StartTest(unittest.TestCase):
    """The real host over an empty folder; the children run their real code in this process with fake models."""
    boot, view, press = (getattr(tsh.StartHostTest, name) for name in ("boot", "view", "press"))

    def setUp(self):
        tsh.known_usage(self)
        parts = tsh.start_parts  # without its stand-in for the ledger: the production default makes it here
        patcher = mock.patch.object(tsh, "start_parts", lambda *a: {k: v for k, v in parts(*a).items() if k != "ledger"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.home = temp_root(self)
        self.db = self.home / "data" / "jarvis.db"

    def start(self, **more):
        self.kids = chain.Children()
        self.kids.root = self.home
        self.boot(root=self.home, intake=self.kids, own={}, **more)

    def ledger_lines(self):
        return [line for line in self.said if "iş kaydı" in line]

    def texts(self):
        return [row.text for row in self.view().rows]

    def click_says_why(self):
        self.assertTrue(tsh.until(lambda: getattr(self.view(), "remaining_ids", ())), self.texts())
        item = self.view().remaining_ids[0]
        tsh.put_brief(self.home, item)
        self.assertNotIsInstance(self.press("remaining_start", item_id=item), port.Refusal)
        self.assertTrue(tsh.until(lambda: any(NO_LEDGER in t for t in self.texts())), self.texts())

    def list_of_rows(self):
        state = self.home / "talk" / "state"
        state.mkdir(parents=True, exist_ok=True)
        (state / "remaining.json").write_text(json.dumps({"v": 1, "title": "Kalanlar", "updated": tsh.START_NOW, "rows": [
            {"part": "Beyin", "work": "Tarif defteri", "status": "sürüyor", "tone": "normal"}]}), encoding="utf-8")

    def ledgers(self):
        return sorted(p.name for p in self.db.parent.glob("jarvis.db*"))

    def test_the_first_start_on_a_new_pc_makes_the_ledger(self):
        at_serve = []

        def ready(*_a, **_k):
            at_serve.append(self.ledgers())
            return tsh._no_tts(*_a, **_k)
        self.start(tts=ready)
        self.assertEqual((self.ledgers(), self.ledger_lines()), (["jarvis.db"], []))
        self.assertEqual(at_serve[:1], [["jarvis.db"]])  # before the parts that come later in the start
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT version FROM schema_version").fetchall(), [(10,)])
        before = seen(self.db)
        self.host.stop(5.0)
        self.start()  # the second start finds it
        self.assertEqual((seen(self.db), self.ledgers(), self.ledger_lines()), (before, ["jarvis.db"], []))

    def test_neg_only_the_start_that_made_the_ledger_leaves_the_recovery_out(self):
        for index, more in enumerate(({}, {}, {"ledger": lambda _root: ("OSError", ())})):
            work = tsh.WorkLaunch()
            self.start(work=work, **more)
            self.host.stop(5.0)
            modes = [argv[argv.index("--mode") + 1] for argv in work.calls]
            self.assertEqual(modes, [] if index == 0 else ["recover"], index)

    def test_neg_no_view_and_no_click_makes_one_from_this_pc_or_from_far(self):
        self.list_of_rows()
        self.start()
        self.db.unlink()  # lost while the service runs
        self.click_says_why()
        registry = self.host._registry
        paired = registry.pair(registry.issue_code(tsh.START_NOW), "phone", tsh.START_NOW)
        conn = tsh.FakeConn(tsh.req("GET", "/view?since=0", key=paired.key))
        self.own["server"].handle_connection(conn, TAIL)
        far = wire.decode_view(conn.sent.partition(b"\r\n\r\n")[2])[2]
        self.assertTrue(any(NO_LEDGER in row.text for row in far.rows))
        self.assertEqual(self.ledgers(), [])

    def test_neg_a_second_service_on_the_same_folder_makes_none(self):
        self.start()
        self.db.unlink()
        second = service_host.build(self.home, service_config.ServiceConfig(port=47123), {
            "store": lambda: self.fail("the second service went on"), "serve": lambda *_a, **_k: self.fail("it listens")})
        self.assertEqual(second.start(lambda _line: None).step, "lock")
        self.assertEqual(self.ledgers(), [])

    def test_neg_an_empty_file_is_kept_and_the_click_says_why(self):
        self.list_of_rows()
        self.db.parent.mkdir()
        self.db.write_bytes(b"")
        self.start()
        self.click_says_why()
        self.assertEqual((self.ledgers(), self.db.read_bytes(), self.ledger_lines()), (["jarvis.db"], b"", []))

    def test_neg_a_ledger_that_cannot_be_made_is_one_line_and_the_click_says_why(self):
        self.list_of_rows()
        with store(mock.Mock(side_effect=sqlite3.OperationalError("database or disk is full"))):
            self.start()
        self.assertEqual(self.ledger_lines(), ["iş kaydı oluşturulamadı: OperationalError"])
        self.click_says_why()
        self.assertEqual(self.ledgers(), [])

    def test_neg_a_birth_that_raises_does_not_stop_the_service(self):
        self.start(ledger=mock.Mock(side_effect=MemoryError()))
        self.assertEqual(self.ledger_lines(), ["iş kaydı oluşturulamadı: raised"])
        self.assertIsNotNone(self.view())

    def test_neg_a_leftover_is_named_in_the_log_and_kept(self):
        self.db.parent.mkdir()
        spare = self.db.with_name(LEFT)
        spare.write_bytes(b"half")
        self.start()
        self.assertEqual(self.ledger_lines(), ["iş kaydı: yarım kalmış dosya kullanılmadı: " + LEFT])
        self.assertEqual((self.ledgers(), spare.read_bytes()), (["jarvis.db", LEFT], b"half"))


if __name__ == "__main__":
    unittest.main()
