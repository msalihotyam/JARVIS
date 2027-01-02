"""E7FRESH1: the running service records its commit; start and status of jarvis_ctl name an older one.

Fakes only: the World of test_jarvis_ctl stands for every Win32 call, the parts of test_face_service_host
for the service, and each test owns a temp root whose .git is two small files (no git, no process).
"""
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import app_version, run_registry
from jarvis.face import port, service_host
from tests.adversarial import narrow_stdout
from tests.test_face_service_host import fakes
from tests.test_jarvis_ctl import PARENT, SELF, C, World, rec

A, B = "a1" * 20, "b2" * 20
SERVICE, CT = 101, 1001
REGISTER = run_registry.register
SHORT_A, SHORT_B = A[:12], B[:12]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="e7fresh1 ")
        self.addCleanup(shutil.rmtree, tmp)
        self.rt = Path(tmp).resolve() / "app"
        (self.rt / "jarvis" / "face").mkdir(parents=True)
        (self.rt / "jarvis" / "face" / "launch.py").write_bytes(b"")
        self.record = self.rt / "build" / "app" / "running.json"
        self.checkout(A)
        for patch in (mock.patch.object(service_host, "CODE", self.rt),
                      mock.patch.object(run_registry, "register", side_effect=self.register)):
            patch.start()
            self.addCleanup(patch.stop)
        self.pid, self.ct = SERVICE, CT

    def register(self, root, kind, pid=None, create_time=None):
        """The real record under the temp root, for a made-up process."""
        return REGISTER(root, kind, pid=pid or self.pid, create_time=create_time or self.ct)

    def checkout(self, sha):
        heads = self.rt / ".git" / "refs" / "heads"
        heads.mkdir(parents=True, exist_ok=True)
        (self.rt / ".git" / "HEAD").write_bytes(b"ref: refs/heads/main\n")
        (heads / "main").write_bytes(sha.encode("ascii") + b"\n")

    def serve(self, **kw):
        """service_host.main from start to its normal end -> (exit code, printed lines); its records stay."""
        quit = threading.Event()
        quit.set()
        with narrow_stdout() as out:
            code = service_host.main(["--root", str(self.rt)], parts=fakes([], **kw)[0], quit=quit)
            out.flush()
        return code, out.buffer.getvalue().decode("cp1252").splitlines()

    def cmd(self, name, w, **kw):
        code = C.run([name, "--root", str(self.rt)], w.deps(**kw), self_pid=SELF, parent_pid=PARENT)
        self.assertEqual(w.errors, [])
        return code

    def only_the_window(self, w, lines):
        """start on a live service: these lines, one launcher, one look at the process and nothing ended."""
        self.assertEqual(self.cmd("start", w), 0)
        self.assertEqual(w.lines, lines)
        self.assertEqual([s[0][1:] for s in w.spawns], [["-m", "jarvis.face.launch", "--root", str(self.rt)]])
        self.assertEqual((w.terminated(), w.opened), ([], [(C.ALIVE_ACCESS, SERVICE)]))

    def status(self, w=None):
        w = w or World({SERVICE: CT})
        self.assertEqual(self.cmd("status", w), 0)
        self.assertEqual((w.terminated(), w.spawns), ([], []))
        return w.lines


class CtlTests(Base):
    def test_neg_unknown_version_never_stops_a_service(self):
        """No record, a broken one, another process's, or a checkout without a commit: as before this slice."""
        def other():
            app_version.record(self.rt, app_version.Commit(B), SERVICE, CT + 1)

        def no_commit():
            app_version.record(self.rt, app_version.Commit(B), SERVICE, CT)
            (self.rt / ".git" / "HEAD").write_bytes(b"")
        rec(self.rt, "service_host", SERVICE, CT)
        for name, before in (("none", lambda: None), ("broken", lambda: self.record.write_bytes(b"\xff{")),
                             ("huge", lambda: self.record.write_bytes(b" " * 1_000_000)), ("other", other),
                             ("no commit", no_commit)):
            with self.subTest(name=name):
                self.record.parent.mkdir(parents=True, exist_ok=True)
                before()
                self.only_the_window(World({SERVICE: CT}), ["zaten çalışıyor"])
                want = f" sürüm {SHORT_B} karşılaştırılamadı" if name == "no commit" else ""
                self.assertEqual(self.status(), [f"service_host {SERVICE} canlı{want}"])

    def test_neg_busy_service_is_not_stopped_and_says_so(self):
        """Whether a turn runs is known only inside the service, so start treats every old one as busy."""
        self.assertEqual(self.serve()[0], 0)
        self.checkout(B)
        self.only_the_window(World({SERVICE: CT}), ["zaten çalışıyor", C.OLD_LINE])
        self.assertTrue(C.OLD_LINE.startswith("eski sürüm çalışıyor"))
        self.assertIn("JARVIS Yeniden Başlat", C.OLD_LINE)

    def test_neg_only_recorded_processes_are_stopped(self):
        """running.json names a process too, but no command opens or ends a process because of it."""
        rec(self.rt, "watch", 102, 2002)
        self.assertEqual(type(app_version.record(self.rt, app_version.Commit(A), 555, 5005)), app_version.Ok)
        self.checkout(B)
        for name in ("status", "stop"):
            w = World({102: 2002, 555: 5005})
            self.assertEqual(self.cmd(name, w), 0)
            self.assertEqual({pid for _, pid in w.opened}, {102})
            self.assertEqual(w.terminated(), [102] if name == "stop" else [])

    def test_neg_a_stale_service_gets_no_version(self):
        self.assertEqual(self.serve()[0], 0)
        self.checkout(B)
        self.assertEqual(self.status(World()), [f"service_host {SERVICE} bayat"])

    def test_neg_only_the_service_line_gets_a_version(self):
        rec(self.rt, "watch", 102, 2002)
        app_version.record(self.rt, app_version.Commit(A), 102, 2002)
        self.assertEqual(self.status(World({102: 2002})), ["watch 102 canlı"])

    def test_same_version_opens_only_the_window(self):
        self.assertEqual(self.serve()[0], 0)
        self.only_the_window(World({SERVICE: CT}), ["zaten çalışıyor"])
        self.assertEqual(self.status(), [f"service_host {SERVICE} canlı sürüm {SHORT_A}"])

    def test_old_version_restarts_once(self):
        """"JARVIS Yeniden Başlat" ends the old service once; the new one runs the checkout's commit."""
        self.assertEqual(self.serve()[0], 0)
        self.checkout(B)
        self.assertEqual(self.status(), [f"service_host {SERVICE} canlı sürüm {SHORT_A} eski"])
        w = World({SERVICE: CT})

        def new_service():
            self.pid, self.ct = 201, 2001
            w.procs[201] = [2001, True]
            self.assertEqual(self.serve()[0], 0)
        w.on_spawn = new_service
        self.assertEqual(self.cmd("restart", w), 0)
        self.assertEqual((w.terminated(), len(w.spawns)), ([SERVICE], 1))
        w.lines.clear()
        self.assertEqual(self.cmd("status", w), 0)
        self.assertEqual(w.lines, [f"service_host 201 canlı sürüm {SHORT_B}"])
        w.lines.clear()
        self.assertEqual(self.cmd("start", w), 0)
        self.assertEqual((w.lines, w.terminated()), (["zaten çalışıyor"], [SERVICE]))

    def test_neg_a_live_watch_alone_is_not_a_running_service(self):
        """start counts only a live service_host as the service; the watcher does not stand in for it."""
        rec(self.rt, "watch", 102, 2002)
        w = World({102: 2002})

        def new_service():
            rec(self.rt, "service_host", 201, 2001)
            w.procs[201] = [2001, True]
        w.on_spawn = new_service
        self.assertEqual(self.cmd("start", w), 0)
        # E7CTL1: the .git of this root is played, so no version can be stored and the start says so
        said = "yeni sürüm hazırlanamadı (copy_failed); ana klasördeki kod açılıyor"
        self.assertEqual((w.lines, w.terminated()), ([said, "açıldı"], []))

    def test_neg_between_the_two_records_the_new_service_is_not_called_old(self):
        """CK10: the new process is registered, the version file still holds the process before it."""
        self.assertEqual(self.serve()[0], 0)
        self.checkout(B)
        rec(self.rt, "service_host", 201, 2001)
        self.assertEqual(self.status(World({201: 2001})), ["service_host 201 canlı"])


class HostTests(Base):
    def saved(self):
        return json.loads(self.record.read_bytes())

    def test_neg_failed_version_write_does_not_stop_the_service(self):
        def boom(*_a):
            raise RuntimeError("private words")
        for name, target, value, line in (
                ("refused", app_version, mock.Mock(return_value=app_version.Refused("link")), "app_version: link"),
                ("raises", app_version, boom, "app_version: RuntimeError")):
            with self.subTest(name=name), mock.patch.object(target, "record", value):
                code, lines = self.serve()
                self.assertEqual((code, lines[-1]), (0, "stopped"))
                self.assertIn("running", lines)
                self.assertEqual([x for x in lines if x.startswith("app_version")], [line])
                self.assertFalse(self.record.exists())
                self.assertTrue((self.rt / "build" / "run" / "service_host.json").exists())

    def test_neg_a_checkout_without_a_commit_still_starts(self):
        (self.rt / ".git" / "HEAD").write_bytes(b"")
        code, lines = self.serve()
        self.assertEqual((code, lines[-1]), (0, "stopped"))
        self.assertIn("app_version: commit", lines)
        self.assertFalse(self.record.exists())

    def test_neg_no_identity_record_writes_no_version(self):
        """Without its own registry record the process has no identity to tie the commit to."""
        for name, got, said in (("refused", run_registry.Refused("io"), []), ("no path", run_registry.Ok(), []),
                                ("not found", run_registry.Ok("x"), ["app_version: no record"])):
            with self.subTest(name=name):
                run_registry.register.side_effect = lambda _root, _kind, got=got: got
                code, lines = self.serve()
                self.assertEqual((code, lines[-1]), (0, "stopped"))
                self.assertEqual([x for x in lines if x.startswith("app_version")], said)
                self.assertFalse(self.record.exists())

    def test_neg_another_kinds_record_is_not_the_service(self):
        rec(self.rt, "launch", 103, 3003)
        rec(self.rt, "watch", 102, 2002)
        self.assertEqual(self.serve()[0], 0)
        self.assertEqual((self.saved()["pid"], self.saved()["create_time"]), (SERVICE, CT))

    def test_neg_the_lock_loser_leaves_the_winners_version(self):
        self.assertEqual(self.serve()[0], 0)
        before = self.record.read_bytes()
        self.checkout(B)
        self.pid, self.ct = 201, 2001
        self.assertEqual(self.serve(lock=lambda *_a: port.Refusal("busy"))[0], 2)
        self.assertEqual(self.record.read_bytes(), before)

    def test_the_commit_is_read_before_the_start(self):
        """The checkout moves on while the service starts: it runs the old code and says so."""
        lock = fakes([])[0]["lock"]

        def moving(*a):
            self.checkout(B)
            return lock(*a)
        self.assertEqual(self.serve(lock=moving)[0], 0)
        self.assertEqual(self.saved()["commit"], A)
        self.assertEqual(self.status(), [f"service_host {SERVICE} canlı sürüm {SHORT_A} eski"])

    def test_the_commit_is_the_loaded_codes_not_the_roots(self):
        code = self.rt.parent / "code"
        shutil.copytree(self.rt / ".git", code / ".git")
        self.checkout(B)
        with mock.patch.object(service_host, "CODE", code):
            self.assertEqual(self.serve()[0], 0)
        self.assertEqual(self.saved()["commit"], A)


if __name__ == "__main__":
    unittest.main()
