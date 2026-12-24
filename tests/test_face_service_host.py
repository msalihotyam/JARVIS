"""FACEHOST1: the service host process - start order, unwind, phone-copy loop, stop, status, CLI."""
import ast
import functools
import http.client
import socket
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

from unittest import mock

from jarvis import brain_choice, brain_port, brain_standby, day_summary, job_day, job_sources, run_registry, talk_tg_wire, talk_tts, tts_engine
from jarvis.face import dictation, local_service, port, service_config, service_host, wire
from tests import test_jarvis_ctl as ctl
from tests.adversarial import each, narrow_stdout
from tests.test_job_sources import deny_list

DEVICE = NS(device_id="a" * 16)
REMOTE = "100.64.0.1"
REGISTER = run_registry.register  # the real one: HostTest replaces the module attribute by a fake


class Server:
    def __init__(self, log, name, listening=True, result="stopped"):
        self.log, self.name, self.result, self.listening = log, name, result, threading.Event()
        if listening:
            self.listening.set()

    def stop(self, _timeout):
        self.log.append("stop " + self.name)
        self.listening.clear()
        return self.result


class Lock:
    def __init__(self, log):
        self.log, self.released = log, False

    def release(self):
        self.released = True
        self.log.append("release lock")


class Service:
    def __init__(self, log, lock, result):
        self.log, self.lock, self.result = log, lock, result
        log.append("service")

    def counters(self):
        return {"steps": 0, "errors": 0, "last_error": "never shown"}

    def stop(self, _timeout):
        self.log.append("stop service")
        self.lock.release()
        return self.result


def _no_home_dictation(talk):
    """The real dictation part, but its engines.json is looked up under the temp root, never the real ~/.jarvis."""
    return dictation.default_transcriber(talk, home=str(Path(talk).parent))


def _no_tts():
    """SPEAKPORT1U: no speech engine, and the real ~/.jarvis is never read."""
    return None, "no_engine"


def fakes(log, fault=(None, None), remote_listening=True, stop_result="stopped", **extra):
    where, how = fault
    state = {"lock": Lock(log), "serves": [], "servers": [], "blobs": [], "options": []}

    def piece(name, value):
        if where == name and how == "raise":
            raise RuntimeError("boom")
        return port.Refusal("x") if where == name and how == "refuse" else value

    def take(_path, _boot):
        log.append("lock")
        return piece("lock", state["lock"])

    def serve(_service, _registry, bind, _port, _interfaces, _blob, local_device=None, **_options):
        name = "loopback" if bind == "127.0.0.1" else "remote"
        state["serves"].append((bind, local_device))
        state["blobs"].append(_blob)
        state["options"].append(_options)
        got = piece(name, None)
        if got is None:
            got = Server(log, name, listening=name == "remote" and remote_listening
                         or name == "loopback" and how != "deaf")
            state["servers"].append(got)
            log.append(name)
        return got

    parts = {"lock": take, "registry": lambda _root: NS(list=lambda: piece("registry", (NS(revoked=False),))),
             "store": lambda: piece("store", object()), "pair": lambda *_a: piece("pair", DEVICE),
             "service": lambda *_a, lock=None, **_k: piece("service", None) or Service(log, lock, stop_result),
             "serve": serve, "brain": object, "listen_wait": 0.05, "dictation": _no_home_dictation,
             "tts": _no_tts, **extra}
    return parts, state


def config(**kw):
    return service_config.ServiceConfig(**kw)


class HostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root, self.log = Path(self.tmp.name), []
        self.run_regs = []

        def _register(root, kind, **_kw):
            self.run_regs.append((root, kind))
            return run_registry.Ok()
        run_patch = mock.patch.object(run_registry, "register", side_effect=_register)
        self.run_reg = run_patch.start()
        self.addCleanup(run_patch.stop)

    def host(self, cfg=None, **kw):
        parts, state = fakes(self.log, **kw)
        return service_host.build(self.root, cfg or config(remote_bind=REMOTE), parts), state

    def test_without_a_redactor_the_work_runs_show_no_detail(self):
        from jarvis.job_sources import Refused
        engine = mock.Mock(register=lambda _kind, _stopper: None)
        for broken in ({"side_effect": RuntimeError("x")}, {"return_value": None}):
            with mock.patch.object(talk_tg_wire, "speech_redactor", **broken):
                runs = service_host.default_parts()["work"](job_sources.Sources(engine, lambda: 1.0), self.root,
                                                            self.root / "state", "0123456789abcdef")
            self.addCleanup(runs.close_all)
            self.assertEqual(runs.detail(), Refused("no_redactor"))

    def test_start_fault_matrix_unwinds_in_reverse(self):
        steps = {"lock": "lock", "registry": "registry", "store": "local_pair", "pair": "local_pair",
                 "service": "local_service", "loopback": "loopback", "remote": "remote"}
        cases = [(s, h) for s in steps for h in ("refuse", "raise") if (s, h) != ("service", "refuse")]

        def check(case):
            self.log.clear()
            host, state = self.host(fault=case)
            got = host.start()
            self.assertEqual(type(got), service_host.StartFailure)
            self.assertEqual(got.step, steps[case[0]])
            started = [e for e in self.log if e in ("service", "loopback", "remote")]
            stops = [e for e in self.log if e.startswith(("stop", "release"))]
            want = ["stop " + e for e in reversed(started)] + (["release lock"] if "lock" != case[0] else [])
            self.assertEqual(stops, want)
            self.assertFalse(any(s.listening.is_set() for s in state["servers"]))
            self.assertEqual(state["lock"].released, case[0] != "lock")
            self.assertEqual(host.status()["loopback"], "off")
        each(self, cases + [("loopback", "deaf")], check)

    def test_local_pair_refusal_fails_closed_before_any_server(self):
        host, state = self.host(fault=("pair", "refuse"))
        self.assertEqual(host.start(), service_host.StartFailure("local_pair", "x"))
        self.assertEqual(state["serves"], [])

    def test_order_binds_and_stop(self):
        host, state = self.host()
        self.assertIsNone(host.start())
        self.assertEqual(self.log, ["lock", "service", "loopback", "remote"])
        self.assertEqual(state["serves"], [("127.0.0.1", DEVICE.device_id), (REMOTE, None)])
        self.assertEqual(host.start(), service_host.StartFailure("lock", "already_running"))
        status = host.status()
        self.assertEqual((status["loopback"], status["remote"], status["telegram"], status["devices"]),
                         ("on", "on", "off", 1))
        self.assertNotIn("last_error", status["counters"])
        self.assertEqual(host.stop(1.0), "stopped")
        self.assertEqual(self.log[4:], ["stop remote", "stop loopback", "stop service", "release lock"])

    def test_loopback_only_without_remote_bind(self):
        host, state = self.host(cfg=config())
        self.assertIsNone(host.start())
        self.assertEqual(state["serves"], [("127.0.0.1", DEVICE.device_id)])
        self.assertEqual(host.status()["remote"], "off")
        self.assertEqual(host.stop(1.0), "stopped")

    def test_absent_remote_address_waits_and_does_not_block(self):
        host, _ = self.host(remote_listening=False)
        self.assertIsNone(host.start())
        self.assertEqual((host.status()["loopback"], host.status()["remote"]), ("on", "waiting"))
        self.assertEqual(host.stop(1.0), "stopped")

    def test_first_run_counts_the_device_ensure_just_paired(self):
        rows = []

        def pair(*_a):
            rows.extend([NS(revoked=False), NS(revoked=True)])
            return DEVICE
        host, _ = self.host(registry=lambda _root: NS(list=lambda: tuple(rows)), pair=pair)
        self.assertIsNone(host.start())
        self.assertEqual(host.status()["devices"], 1)
        self.assertEqual(host.stop(1.0), "stopped")

    def test_telegram_enabled_without_factory_is_off_and_counted(self):
        host, _ = self.host(cfg=config(telegram_enabled=True))
        self.assertIsNone(host.start())
        status = host.status()
        self.assertEqual((status["telegram"], status["counters"]["telegram_no_client"]), ("off", 1))
        self.assertEqual(status["counters"]["phone_steps"], 0)
        self.assertEqual(host.stop(1.0), "stopped")

    def test_blob_sink_refuses_every_blob(self):
        each(self, [(), (b"x",), (b"x", "image/png")],
             lambda a: self.assertEqual(service_host._no_blob(*a).reason, "not_available"))

    def test_both_gates_get_a_sink_that_takes_the_device(self):  # NETDEVICE1: net_server calls sink(..., device=found)
        host, state = self.host()
        self.assertIsNone(host.start())
        self.addCleanup(host.stop, 1.0)
        self.assertEqual(len(state["blobs"]), 2)
        for sink in state["blobs"]:
            for device in ("", "dev-a", DEVICE.device_id):
                self.assertEqual(sink("image", "a.png", b"x", device=device), port.Refusal("not_available"))

    def test_both_gates_share_one_file_store_keyed_by_device(self):  # FILEBLOB1: one store per process
        from jarvis.face.file_blobs import FileBlobs
        host, state = self.host()
        self.assertIsNone(host.start())
        self.addCleanup(host.stop, 1.0)
        store = host._service.files
        self.assertIs(type(store), FileBlobs)
        self.assertTrue(all(sink.files is store for sink in state["blobs"]))
        local, tail = state["blobs"]
        a, b = local("file", "a.txt", b"x", device="dev-a"), tail("file", "b.txt", b"y", device=DEVICE.device_id)
        self.assertEqual((store.take(a, DEVICE.device_id), store.take(b, "dev-a")), (None, None))
        self.assertEqual((store.take(a, "dev-a"), store.take(b, DEVICE.device_id)), (("a.txt", b"x"), ("b.txt", b"y")))
        self.assertEqual(host.stop(1.0), "stopped")
        again, _ = self.host()  # a restart builds a new, empty store
        self.assertIsNone(again.start())
        self.addCleanup(again.stop, 1.0)
        self.assertIsNot(again._service.files, store)
        self.assertEqual(repr(again._service.files), "FileBlobs(pending=0, bytes=0)")

    def test_the_host_builds_the_store_exactly_once(self):
        text = (Path(service_host.__file__)).read_text(encoding="utf-8")
        self.assertEqual(text.count("file_blobs.FileBlobs("), 1)
        self.assertEqual(text.count("FileBlobs"), 1)

    def test_stop_with_a_blocked_brain_is_still_running_after_servers_close(self):
        host, state = self.host(stop_result="still_running")
        self.assertIsNone(host.start())
        self.assertEqual(host.stop(0.2), "still_running")
        self.assertEqual(self.log[4:7], ["stop remote", "stop loopback", "stop service"])
        self.assertFalse(any(s.listening.is_set() for s in state["servers"]))

    def test_live_wiring_dictation_and_phone_send_are_jobs(self):
        """JOBSRC1FIX: the setup point wraps the transcription queue and the phone sender's client."""
        Ok = type("Ok", (), {})
        sent = threading.Event()

        def step(_lines, _log, client, *_a, **_k):
            if not sent.is_set():
                client.call("sendMessage", {"text": "secret"})
                sent.set()
            return None
        queue = NS(submit=lambda _body: "d" * 32, result=lambda _id: NS(status="done"))
        tg = dict.fromkeys(service_host.TELEGRAM_KEYS, object())
        tg["redact"], tg["client"] = None, NS(call=lambda _m, _b: Ok())
        host, _ = self.host(cfg=config(telegram_enabled=True), telegram=lambda *_a: tg,
                            phone_step=step, phone_interval=0.01, dictation=lambda _talk: queue)
        self.assertIsNone(host.start())
        self.assertTrue(sent.wait(5))
        self.assertIsInstance(host._service.sink.transcriber, job_sources.Dictations)
        self.assertEqual(host._service.sink("audio", "a.wav", b"x"), "d" * 32)
        host._service.view()
        jobs = {j.kind: (j.title, j.state) for j in host._jobs.jobs()}
        self.assertEqual(jobs["send_to_phone"], ("sendMessage", "done"))
        self.assertEqual(jobs["dictation"], ("dictation", "done"))
        self.assertEqual(host.stop(2.0), "stopped")

    def test_phone_step_gets_the_job_of_the_earlier_process(self):
        """AC9JOURNALWIRE1: the phone thread of a restarted host hands the phone step the journal's day summary."""
        deny_list(self, self.root)
        (self.root / "talk" / "state").mkdir(parents=True)  # the real lock step makes it; the fake one does not
        tr, real = timezone(timedelta(hours=3)), job_sources.make
        morning, evening = (datetime(2026, 12, 17, h, m, tzinfo=tr).timestamp() for h, m in ((9, 0), (21, 30)))

        def started(wall):
            seen, stepped = [], threading.Event()

            def step(lines, *_a, **_k):
                seen.extend(x["text"] for x in lines if x["key"].startswith("reply:daysum-"))
                stepped.set()
            tg = dict.fromkeys(service_host.TELEGRAM_KEYS, object())
            tg["redact"] = None
            host, _ = self.host(cfg=config(telegram_enabled=True), telegram=lambda *_a: tg, phone_step=step,
                                phone_interval=0.01, wall=lambda: wall, screen=lambda _t: (True, ""))
            with mock.patch.object(job_sources, "make", lambda state: real(state, clock=lambda: morning)):
                self.assertIsNone(host.start())
            self.addCleanup(host.stop, 5.0)
            self.assertTrue(stepped.wait(60))  # a hang guard; the tick runs before the step on the same thread
            return host, seen
        first, seen = started(morning)
        self.assertIsNone(first._jobs.end(first._jobs.begin("send_to_phone", "rapor", stoppable=True), True))
        self.assertEqual(first.stop(5.0), "stopped")
        self.assertEqual(seen, [])  # before 21:30: no summary
        host, seen = started(evening)
        self.assertEqual(host._jobs.jobs(), [])  # nothing in memory: the row can only come from the journal
        self.assertEqual(host.stop(5.0), "stopped")
        self.assertEqual(set(seen), {"Bugün 1 iş: 1 bitti\n• rapor — bitti"})
        self.assertEqual(host._counts["day_tick_errors"], 0)

    def test_jobs_kwarg_is_the_one_sources_or_none(self):
        """FACEJOBS1D F2: the service gets the host's one Sources, or None when job_sources.make refused."""
        for refused in (False, True):
            with self.subTest(refused=refused):
                got = []

                def service(*_a, lock=None, jobs="unset", **_k):
                    got.append(jobs)
                    return Service(self.log, lock, "stopped")
                with mock.patch.object(job_sources, "make", return_value=job_sources.Refused("marks_unreadable")) \
                        if refused else mock.patch.object(job_sources, "make", wraps=job_sources.make) as made:
                    host, _ = self.host(service=service)
                    self.assertIsNone(host.start())
                    try:
                        self.assertEqual(made.call_count, 1)
                        self.assertEqual(len(got), 1)
                        if refused:
                            self.assertIsNone(got[0])
                        else:
                            self.assertIsInstance(got[0], job_sources.Sources)
                            self.assertIs(got[0], host._jobs)
                    finally:
                        self.assertEqual(host.stop(2.0), "stopped")

    def test_phone_step_that_always_raises_is_counted_and_backed_off(self):
        hit = threading.Event()

        def boom(*_a, **_k):
            hit.set()
            raise RuntimeError("never shown")
        tg = dict.fromkeys(service_host.TELEGRAM_KEYS, object())
        tg["redact"] = None
        host, _ = self.host(cfg=config(telegram_enabled=True), telegram=lambda *_a: tg,
                            phone_step=boom, phone_interval=0.01)
        self.assertIsNone(host.start())
        self.assertTrue(hit.wait(5))
        for _ in range(200):
            if host.status()["counters"]["phone_errors"] >= 1:
                break
            threading.Event().wait(0.01)
        status = host.status()
        self.assertEqual((status["telegram"], status["loopback"]), ("on", "on"))
        self.assertGreaterEqual(status["counters"]["phone_errors"], 1)
        self.assertEqual((service_host.backoff(0), service_host.backoff(1e9)), (0.5, 30.0))
        self.assertEqual(host.stop(2.0), "stopped")

    def run_main(self, **kw):
        parts, _ = fakes(self.log, **kw)
        quit = threading.Event()
        quit.set()
        with narrow_stdout() as out:
            code = service_host.main(["--root", str(self.root)], parts=parts, quit=quit)
            out.flush()
        return code, out.buffer.getvalue().decode("cp1252").splitlines()

    def test_main_exit_codes_and_lines(self):
        code, lines = self.run_main()
        self.assertEqual((code, lines[-1]), (0, "stopped"))
        self.assertIn("running", lines)
        code, lines = self.run_main(lock=lambda *_a: port.Refusal("busy"))
        self.assertEqual((code, lines[-1]), (2, "start_failure: lock already_running"))
        code, lines = self.run_main(stop_result="still_running")
        self.assertEqual((code, lines[-1]), (3, "still_running"))

    def test_run_registry_called_once_as_service_host(self):
        code, lines = self.run_main()
        self.assertEqual((code, lines[-1]), (0, "stopped"))
        self.assertEqual([k for _, k in self.run_regs], ["service_host"])
        self.assertEqual(Path(self.run_regs[0][0]).resolve(), Path(self.root).resolve())

    def test_run_registry_failure_keeps_main_running(self):
        self.run_reg.side_effect = lambda root, kind, **_kw: run_registry.Refused("io")
        code, lines = self.run_main()
        self.assertEqual((code, lines[-1], self.run_reg.call_count), (0, "stopped", 1))
        self.assertIn("run_registry: io", lines)

    def test_neg_lock_loser_never_writes_service_host_record(self):
        """SVCCTL4 (18 Dec): the service that lost the lock overwrote the winner's record."""
        code, lines = self.run_main(lock=lambda *_a: port.Refusal("busy"))
        self.assertEqual((code, lines[-1]), (2, "start_failure: lock already_running"))
        self.assertEqual((self.run_regs, self.run_reg.call_count), ([], 0))
        self.assertNotIn("running", lines)

    def test_neg_config_failure_writes_no_record(self):
        state = self.root / "talk" / "state"
        state.mkdir(parents=True)
        (state / "service.json").write_text("{not json", encoding="utf-8")
        code, lines = self.run_main()
        self.assertEqual((code, lines[-1]), (2, "start_failure: config"))
        self.assertEqual((self.run_regs, self.run_reg.call_count, self.log), ([], 0, []))

    def test_lock_winner_registers_right_after_the_lock(self):
        self.run_reg.side_effect = lambda root, kind, **_kw: (self.log.append(f"register {kind}"),
                                                             run_registry.Ok())[1]
        code, lines = self.run_main(store=lambda: self.log.append("store") or object())
        self.assertEqual((code, lines[-1], self.run_reg.call_count), (0, "stopped", 1))
        self.assertEqual(self.log[:4], ["lock", "register service_host", "store", "service"])
        self.assertEqual(self.log.count("register service_host"), 1)
        self.assertLess(lines.index("start: lock"), lines.index("running"))

    def real_registry(self, pid=101):
        """Real records under the temp root, for a made-up process."""
        self.run_reg.side_effect = lambda root, kind: REGISTER(root, kind, pid=pid, create_time=1001)
        return self.root / "build" / "run" / "service_host.json"

    def test_stop_during_a_slow_start_ends_the_service(self):
        """SVCCTL4RLFIX F1: jarvis_ctl stop runs while main is still inside a step after the lock."""
        (self.root / "jarvis" / "face").mkdir(parents=True)  # what jarvis_ctl takes as a root
        (self.root / "jarvis" / "face" / "launch.py").write_bytes(b"")
        for step in ("registry", "store", "pair"):
            with self.subTest(step=step):
                self.log.clear()
                record = self.real_registry()
                record.unlink(missing_ok=True)  # each step starts without a record of its own
                REGISTER(self.root, "watch", pid=102, create_time=1002)
                world, codes = ctl.World({101: 1001, 102: 1002}), []
                base = fakes([])[0][step]

                def slow(*args):
                    codes.append(ctl.C.run(["stop", "--root", str(self.root)], world.deps(), self_pid=ctl.SELF,
                                           parent_pid=ctl.PARENT))
                    return base(*args)
                self.run_main(**{step: slow})
                self.assertEqual((codes[0], sorted(world.terminated()), world.errors), (0, [101, 102], []))
                self.assertTrue(record.is_file())  # a normal end keeps the record, as before

    def test_start_that_fails_after_the_lock_leaves_no_record(self):
        record = self.real_registry()
        for step in ("registry", "store", "pair", "service", "loopback", "remote"):
            for how in ("refuse", "raise"):
                if (step, how) == ("service", "refuse"):
                    continue  # as in the fault matrix: that part returns no refusal
                with self.subTest(step=step, how=how):
                    self.log.clear()
                    self.run_reg.reset_mock()
                    cfg = config(remote_bind=REMOTE)
                    with mock.patch.object(service_config, "load", return_value=cfg):
                        code, lines = self.run_main(fault=(step, how))
                    self.assertEqual((code, self.run_reg.call_count), (2, 1), lines)
                    self.assertFalse(record.exists())
                    self.assertEqual(self.log[-1], "release lock")

    def test_undo_runs_before_the_lock_is_released_and_only_after_a_failure(self):
        def on_lock():
            self.log.append("record")
            return lambda: self.log.append("undo")
        host, _ = self.host(fault=("loopback", "refuse"))
        self.assertEqual(host.start(on_lock=on_lock).step, "loopback")
        self.assertEqual(self.log[:2], ["lock", "record"])
        self.assertLess(self.log.index("undo"), self.log.index("release lock"))
        self.log.clear()
        host, _ = self.host()
        self.assertIsNone(host.start(on_lock=on_lock))
        self.assertEqual(host.start(on_lock=on_lock), service_host.StartFailure("lock", "already_running"))
        self.assertEqual(host.stop(2.0), "stopped")
        self.assertEqual((self.log.count("record"), self.log.count("undo")), (1, 0))

    def test_callback_or_undo_that_raises_still_releases_the_lock(self):
        def boom():
            raise OSError("boom")
        host, state = self.host()
        self.assertEqual(host.start(on_lock=boom), service_host.StartFailure("lock", "raised"))
        self.assertEqual((self.log, state["lock"].released), (["lock", "release lock"], True))
        host, state = self.host(fault=("store", "raise"))
        self.assertEqual(host.start(on_lock=lambda: boom), service_host.StartFailure("local_pair", "raised"))
        self.assertTrue(state["lock"].released)
        for odd in (None, 7, "x"):  # no undo given back: the failure is reported as before
            with self.subTest(odd=odd):
                host, _ = self.host(fault=("store", "raise"))
                self.assertEqual(host.start(on_lock=lambda: odd), service_host.StartFailure("local_pair", "raised"))

    def test_undo_of_an_earlier_start_is_not_kept(self):
        undone = []
        host, _ = self.host(fault=("store", "raise"))
        host.start(on_lock=lambda: lambda: undone.append(1))
        host.start()  # no callback this time: the first undo must not run again
        self.assertEqual(undone, [1])

    def test_failed_registration_takes_nothing_away(self):
        record = self.real_registry()
        REGISTER(self.root, "service_host", pid=77, create_time=7)
        before = record.read_bytes()
        self.run_reg.side_effect = lambda root, kind: run_registry.Refused("io")
        code, lines = self.run_main(fault=("store", "raise"))
        self.assertEqual((code, lines[-1]), (2, "start_failure: local_pair raised"))
        self.assertIn("run_registry: io", lines)
        self.assertEqual(record.read_bytes(), before)
        self.run_reg.side_effect = lambda root, kind: run_registry.Ok()  # no path: nothing to take away
        code, lines = self.run_main(fault=("store", "raise"))
        self.assertEqual((code, [line for line in lines if line.startswith("run_registry")]), (2, []))
        self.assertEqual(record.read_bytes(), before)

    def test_record_that_cannot_be_removed_is_said_and_the_failure_stays(self):
        self.real_registry()
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("held")):
            code, lines = self.run_main(fault=("store", "raise"))
        self.assertEqual((code, lines[-2:]), (2, ["run_registry: undo", "start_failure: local_pair raised"]))
        self.assertEqual(self.log[-1], "release lock")

    def test_race_second_start_on_the_real_lock_keeps_the_winners_record(self):
        """Both setups: a second start while the winner is still in a slow step neither writes nor deletes."""
        record, take, seen = self.real_registry(), local_service.InstanceLock.take, []

        def slow():
            before = record.read_bytes()
            self.run_reg.side_effect = lambda root, kind: REGISTER(root, kind, pid=202, create_time=2002)
            seen.append(self.run_main(lock=take))
            seen.append(record.read_bytes() == before)
            return object()
        code, lines = self.run_main(lock=take, store=slow)
        self.assertEqual((code, lines[-1]), (0, "stopped"))
        self.assertEqual((seen[0][0], seen[0][1][-1], seen[1]), (2, "start_failure: lock already_running", True))
        self.assertEqual(run_registry.read_all(self.root).records[0].pid, 101)

    def test_stop_gives_the_work_runs_its_remaining_time_and_reports_a_live_watcher(self):
        given, answers = [], [job_sources.Refused("still_running: r1"), True]
        host = self.host()[0]
        self.assertIsNone(host.start())
        host._work = NS(close_all=lambda timeout: given.append(timeout) or answers.pop(0))
        self.assertEqual(host.stop(1.0), "still_running")
        self.assertEqual(host.stop(1.0), "stopped")
        self.assertTrue(all(0.0 <= t <= 1.0 for t in given) and len(given) == 2, given)
        self.assertGreater(given[0], 0.0)  # what is left of the stop, not a constant

    def unsaved_host(self, *titles):
        """A started host whose job journal refused the ends of titles; the disk works again."""
        host = self.host()[0]
        self.assertIsNone(host.start())
        host._jobs._clock = lambda: 1_700_000_000  # the day journal() reads
        (self.root / "talk" / "state").mkdir()  # the real local service makes it at start; this one is a fake
        with mock.patch.object(job_day, "_write", side_effect=OSError("disk")):
            for title in titles:
                self.end_job(host, title)
        self.assertEqual(self.journal(), [])
        return host

    def end_job(self, host, title):
        job_id = host._jobs.begin("send_to_phone", title, stoppable=True)
        self.assertIsInstance(job_id, str)
        self.assertIsNone(host._jobs.end(job_id, True))

    def journal(self):
        got = job_day.load(self.root / "talk" / "state", 1_700_000_000)
        self.assertIsInstance(got, list)
        return [row[:2] for row in got]

    def test_host_stop_writes_the_unsaved_jobs(self):
        host = self.unsaved_host("ilk", "ikinci")
        self.assertEqual(host.stop(30.0), "stopped")
        self.assertEqual(self.journal(), [("ilk", "done"), ("ikinci", "done")])

    def test_neg_host_stop_writes_the_unsaved_jobs_before_it_waits_for_a_sender(self):
        host, given = self.unsaved_host("ilk"), []
        self.addCleanup(host.stop, 30.0)  # after a failed assert: before the folder goes
        self.addCleanup(setattr, host, "_thread", host._thread)
        host._thread = NS(join=lambda timeout: given.append(self.journal()), is_alive=lambda: True)
        self.assertEqual(host.stop(30.0), "still_running")
        self.assertEqual(given, [[("ilk", "done")]])

    def test_neg_host_stop_writes_the_job_its_own_service_stop_ended(self):
        host = self.unsaved_host()
        stop = host._service.stop

        def ends_one(*args, **kw):
            with mock.patch.object(job_day, "_write", side_effect=OSError("disk")):
                self.end_job(host, "son")
            return stop(*args, **kw)
        host._service = NS(stop=ends_one)
        self.assertEqual(host.stop(30.0), "stopped")
        self.assertEqual(self.journal(), [("son", "done")])

    def test_neg_host_stop_goes_on_when_the_unsaved_write_raises(self):
        host, stopped = self.unsaved_host("ilk"), []
        stop = host._service.stop
        host._service = NS(stop=lambda *args, **kw: stopped.append(1) or stop(*args, **kw))
        with mock.patch.object(host._jobs, "write_unsaved", side_effect=RuntimeError("x")) as write:
            self.assertEqual(host.stop(30.0), "stopped")
        self.assertEqual((stopped, write.call_count), ([1], 2))

    def test_neg_host_stop_without_job_sources_is_still_a_stop(self):
        host = self.host()[0]
        self.assertIsNone(host.start())
        host._jobs = job_sources.Refused("io")
        self.assertEqual(host.stop(30.0), "stopped")


class Brain:
    def ask(self, *_a, **_k):
        return brain_port.Reply("pong", False, brain_port.Counters(0, 0.0, 0, 0))


class EndToEndTest(unittest.TestCase):
    def test_real_loopback_round_trip_with_fake_brain_and_store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free = probe.getsockname()[1]
        keys, ticks = [], [1000.0]

        def clock():
            ticks[0] += 0.01
            return ticks[0]
        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda key: keys.append(key), save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": Brain, "clock": clock, "wall": lambda: 1_700_000_000,
                 "server_options": {"auth_delay": 0}, "dictation": _no_home_dictation, "tts": _no_tts}
        host = service_host.build(Path(tmp.name), service_config.ServiceConfig(port=free), parts)
        self.assertIsNone(host.start())
        self.addCleanup(host.stop, 5.0)

        def call(method, path, key, body=None):
            conn = http.client.HTTPConnection("127.0.0.1", free, timeout=5)
            try:
                head = {"Authorization": "Bearer " + key}
                if body is not None:
                    head["Content-Type"] = "application/json"
                conn.request(method, path, body=body, headers=head)
                reply = conn.getresponse()
                return reply.status, reply.read()
            finally:
                conn.close()
        self.assertEqual(len(keys), 1)
        status, _ = call("POST", "/command", keys[0], wire.encode_command(port.Command(name="send_text", text="hi")))
        self.assertEqual(status, 200)
        texts = []
        for _ in range(200):
            status, body = call("GET", "/view?since=0", keys[0])
            texts = [row.text for row in wire.decode_view(body)[2].rows]
            if "pong" in texts:
                break
            threading.Event().wait(0.05)
        self.assertIn("pong", texts)
        self.assertEqual(call("GET", "/view?since=0", "A" * 52)[0], 401)
        self.assertEqual(host.stop(5.0), "stopped")


class TailnetSocket:
    """A socket whose bind succeeds only for addresses in up; no real socket is opened."""

    def __init__(self, binds, up):
        self.binds, self.up, self.address = binds, up, None

    def bind(self, address):
        self.binds.append(address[0])
        if address[0] not in self.up:
            raise OSError("address not up")
        self.address = address

    def listen(self, _n):
        pass

    def settimeout(self, _t):
        pass

    def getsockname(self):
        return self.address

    def accept(self):
        threading.Event().wait(0.02)
        raise socket.timeout

    def close(self):
        pass


def until(check):
    for _ in range(500):
        if check():
            return True
        threading.Event().wait(0.01)
    return False


class RemoteServeTest(unittest.TestCase):
    """The default parts with the real net_server.serve: a set remote_bind can listen (F1)."""

    def host(self, bind, up, **extra):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        binds = []
        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": Brain, "wall": lambda: 1_700_000_000,
                 "server_options": {"auth_delay": 0, "socket_factory": lambda: TailnetSocket(binds, up)},
                 "dictation": _no_home_dictation, "tts": _no_tts, **extra}
        return service_host.build(Path(tmp.name), service_config.ServiceConfig(remote_bind=bind), parts), binds

    def test_tailnet_address_that_is_up_listens(self):
        host, binds = self.host(REMOTE, {"127.0.0.1", REMOTE})
        self.assertIsNone(host.start())
        self.addCleanup(host.stop, 5.0)
        self.assertTrue(until(lambda: host.status()["remote"] == "on"))
        self.assertIn(REMOTE, binds)
        self.assertEqual(host.stop(5.0), "stopped")

    def test_tailnet_address_not_up_yet_retries_the_bind(self):
        host, binds = self.host(REMOTE, {"127.0.0.1"})
        self.assertIsNone(host.start())
        self.addCleanup(host.stop, 5.0)
        self.assertTrue(until(lambda: REMOTE in binds))  # tried at the socket, not refused as absent
        self.assertEqual(host.status()["remote"], "waiting")
        self.assertEqual(host.stop(5.0), "stopped")

    def test_explicit_interfaces_part_is_still_honoured(self):
        host, binds = self.host(REMOTE, {"127.0.0.1", REMOTE}, interfaces=())
        self.assertIsNone(host.start())
        self.addCleanup(host.stop, 5.0)
        self.assertEqual(host.status()["remote"], "waiting")
        self.assertNotIn(REMOTE, binds)
        self.assertEqual(host.stop(5.0), "stopped")

    def test_outside_the_tailnet_is_refused_and_never_bound(self):
        def check(bind):
            host, binds = self.host(bind, {"127.0.0.1", bind})
            got = host.start()
            self.assertEqual((type(got), got.step, got.reason), (service_host.StartFailure, "remote", "bind"))
            self.assertNotIn(bind, binds)
            self.assertEqual(host.status()["loopback"], "off")
        each(self, ["192.168.1.5", "10.0.0.1", "100.128.0.1", "100.63.255.255", "100.064.0.1", " 100.64.0.1",
                    "::1", "::ffff:100.64.0.1", "host.ts.net", "0.0.0.0"], check)  # nosec B104


class PickRaceTest(unittest.TestCase):
    """BRAINPICK1 (CK10): one _Pick is reached from both port setups; begin() and current() race a writer."""

    def test_readers_see_only_whole_picks(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        picks = (("opus", "max"), ("haiku", "low"))
        brain_choice.save(root, *picks[0])
        pick, seen, stop = service_host._Pick(root), [], threading.Event()
        start = threading.Barrier(3)

        def writer():
            start.wait()
            for i in range(200):
                try:
                    brain_choice.save(root, *picks[i % 2])
                except PermissionError:  # Windows: a reader holds the file open; the old pick stays
                    pass
            stop.set()

        def reader(read):
            start.wait()
            while not stop.is_set():
                seen.append(read())
        threads = [threading.Thread(target=writer), threading.Thread(target=reader, args=(pick.begin,)),
                   threading.Thread(target=reader, args=(pick.current,))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertTrue(seen)
        self.assertLessEqual(set(seen), {None, *picks})  # None: a read lost to the replace keeps the default


class BrainWireTest(unittest.TestCase):
    """BRAINWIRE1C: make_brain behind brain_live, off by default; brain_runtime is always a fake here."""

    host = HostTest.host

    def setUp(self):
        HostTest.setUp(self)
        self.calls, self.ran = [], []
        self.ports = iter(())  # replaced below once both ports exist
        self.port = brain_port.BrainPort(lambda *a: self.ran.append("runner"),
                                         lambda *a: self.ran.append("argv_for"), "tool", {}, lambda: 0.0, 1, 100)
        self.standby = brain_port.BrainPort(lambda *a: self.ran.append("runner"),  # BRAINSTANDBY1: the second port
                                            lambda *a: self.ran.append("argv_for"), "tool", {}, lambda: 0.0, 1, 100)
        self.fake(lambda settings, root: NS(model="fake"), lambda config, root: next(self.ports, self.standby))

    def fake(self, production_config, build_port):
        def config(settings, root):
            self.calls.append(("production_config", settings, root))
            return production_config(settings, root)

        def build(cfg, root, **kw):  # TGMEDIAINDEX1: make_brain now hands the host's one index as attachments=
            self.calls.append(("build_port", cfg, root))
            self.kw = kw
            return build_port(cfg, root)
        for name, value in (("production_config", config), ("build_port", build)):
            patcher = mock.patch.object(service_host.brain_runtime, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def settings(self, text):
        got = service_config.parse(text.encode("utf-8"))
        self.assertIsInstance(got, service_config.ServiceConfig)
        return got

    def test_settings_matrix_only_json_true_is_on(self):
        for text in ("{}", '{"brain_live": "true"}', '{"brain_live": 1}', '{"brain_live": null}',
                     '{"brain_live": {"on": true}}', '{"brain_live": [true]}', '{"brain_live": false}'):
            with self.subTest(text=text):
                brain, state = service_host.make_brain(self.root, self.settings(text))
                self.assertEqual((type(brain), state), (service_host._NoBrain, "off"))
        for odd in (None, NS(brain_live=1), NS(brain_live="true"), object()):
            self.assertEqual(service_host.make_brain(self.root, odd)[1], "off")
        self.assertEqual(self.calls, [])
        self.ports = iter((self.port,))  # first build: the primary; the next: self.standby
        brain, state = service_host.make_brain(self.root, self.settings('{"brain_live": true}'))
        self.assertEqual((type(brain), state), (brain_standby.BrainStandby, "on"))
        self.assertEqual((brain.primary, brain.standby), (self.port, self.standby))  # BRAINSTANDBY1: built, never asked
        self.assertEqual([c[0] for c in self.calls], ["production_config", "build_port", "build_port"])
        self.assertEqual(self.calls[0][1:], ({}, self.root))  # no brain_root ever reaches the runtime
        self.assertEqual(self.ran, [])  # built, never asked: no session

    def test_choice_change_drops_standby(self):
        """BRAINPICK1: the primary reads the pick at each turn boundary; the standby answers with that turn's pick."""
        choices = []

        def build_port(_cfg, _root):
            choices.append(self.kw["choice"])
            return next(self.ports, self.standby)
        self.fake(lambda settings, root: NS(model="fake"), build_port)
        self.ports = iter((self.port,))
        brain, state = service_host.make_brain(self.root, self.settings('{"brain_live": true}'))
        self.assertEqual((type(brain), state), (brain_standby.BrainStandby, "on"))
        primary, standby = choices
        self.assertEqual((primary(), standby()), (None, None))  # no file: the config's Fable / high stay
        self.assertEqual(brain_choice.save(self.root, "opus", "max"), ("opus", "max"))
        self.assertIsNone(standby())  # no new turn yet: the old pick holds
        self.assertEqual(primary(), ("opus", "max"))  # the next turn boundary reads the file
        self.assertEqual(standby(), ("opus", "max"))  # a standby answer in that turn: never the stale pick
        brain_choice.save(self.root, "haiku", None)
        self.assertEqual(standby(), ("opus", "max"))  # a change mid-turn waits for the next boundary
        self.assertEqual(primary(), ("haiku", None))
        brain_choice.path(self.root).write_bytes(b"{garbage")
        self.assertEqual((primary(), standby()), (None, None))  # a bad file: back to the default, not the last pick
        with mock.patch.object(service_host.brain_choice, "load", side_effect=RuntimeError("boom")):
            self.assertIsNone(primary())
        self.assertEqual(self.ran, [])  # nothing asked, no session

    def test_a_failed_second_build_leaves_the_bare_primary(self):  # BRAINSTANDBY1: no standby, never no brain
        def second_fails(_config, _root):
            if next(self.ports, None) is not None:
                return self.port
            raise RuntimeError("boom")
        self.ports = iter((1,))
        self.fake(lambda settings, root: NS(model="fake"), second_fails)
        brain, state = service_host.make_brain(self.root, self.settings('{"brain_live": true}'))
        self.assertEqual((brain, state), (self.port, "on"))
        self.assertEqual(self.ran, [])

    def test_refusals_and_raises_are_config_or_unavailable(self):
        def boom(*_a):
            raise RuntimeError("boom")
        ok = lambda *_a: NS(model="fake")  # noqa: E731
        cases = [(lambda *_a: NS(code="unavailable"), ok, "unavailable"),
                 (lambda *_a: NS(code="config_invalid"), ok, "config"),
                 (ok, lambda *_a: NS(code="service_root_invalid"), "config"),
                 (ok, lambda *_a: object(), "config"), (boom, ok, "config"), (ok, boom, "config")]
        on = config(brain_live=True)

        def check(case):
            self.fake(case[0], case[1])
            brain, state = service_host.make_brain(self.root, on)
            self.assertEqual((type(brain), state), (service_host._NoBrain, case[2]))
        each(self, cases, check)

    def test_host_logs_the_state_once_and_still_serves(self):
        def boom(*_a):
            raise RuntimeError("boom")
        for cfg, fake, want in ((config(remote_bind=REMOTE), None, "beyin: off"),
                                (config(brain_live=True), None, "beyin: on"),
                                (config(brain_live=True), boom, "beyin: config")):  # last: the patch stays on
            with self.subTest(want=want):
                if fake:
                    self.fake(fake, fake)
                self.log.clear()
                lines = []
                host, _state = self.host(cfg, brain=None)
                self.addCleanup(host.stop)
                self.assertIsNone(host.start(say=lines.append))
                self.assertEqual([x for x in lines if x.startswith("beyin")], [want])
                self.assertIn("service", self.log)
        self.assertEqual(self.ran, [])

    def test_an_ignored_brain_live_is_counted_once(self):  # BRAINWIRE1CFIX F1
        for text, want in (('{"brain_live": "true"}', 1), ('{"brain_live": 1}', 1), ('{"brain_live": null}', 1),
                           ('{"brain_live": {}}', 1), ("{}", 0), ('{"brain_live": false}', 0),
                           ('{"brain_live": true}', 0)):
            with self.subTest(text=text):
                lines = []
                host, _state = self.host(self.settings(text), brain=None)
                self.addCleanup(host.stop)
                self.assertEqual(host.status()["counters"]["brain_live_ignored"], want)
                self.assertIsNone(host.start(say=lines.append))
                self.assertEqual(host.status()["counters"]["brain_live_ignored"], want)  # once, not per start
                self.assertEqual(len([x for x in lines if x.startswith("beyin")]), 1)
                self.assertEqual(host.stop(), "stopped")
        for odd in (NS(brain_live_ignored=1), NS(brain_live_ignored="yes"), NS()):
            self.assertEqual(service_host.Host(self.root, odd, {})._counts["brain_live_ignored"], 0)
        self.assertEqual(self.ran, [])

    def test_an_injected_brain_part_skips_make_brain(self):
        lines = []
        host, _state = self.host(config(brain_live=True))
        self.addCleanup(host.stop)
        self.assertIsNone(host.start(say=lines.append))
        self.assertEqual(([x for x in lines if x.startswith("beyin")], self.calls), ([], []))

    def test_one_construction_site_and_shell_untouched(self):
        source = Path(service_host.__file__).read_text(encoding="utf-8")
        body = ast.get_source_segment(source, next(n for n in ast.walk(ast.parse(source))
                                                   if isinstance(n, ast.FunctionDef) and n.name == "make_brain"))
        self.assertEqual(source.count("_NoBrain("), body.count("_NoBrain("))
        self.assertEqual(source.count("make_brain("), 2)  # its def and the one call in _make_service
        each(self, ["BrainPort", "brain_port", "brain_" + "session", "brain_" + "fs", "import socket", "http",
                    "urllib", "subprocess"], lambda word: self.assertNotIn(word, source))
        shell = Path(service_host.__file__).with_name("shell.py").read_text(encoding="utf-8")
        # shell.py keeps its own pre-existing _NoBrain for its LocalService fallback; it never reaches this one
        each(self, ["BrainPort", "brain_runtime", "make_brain", "brain_" + "session", "service_host._NoBrain"],
             lambda word: self.assertNotIn(word, shell))


class PhoneVoiceTest(unittest.TestCase):
    """TGVOICEDEC1: the phone gets the dictation queue behind the decoder - one shared instance."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.log, self.closed, self.voice, self.made = Path(tmp.name), [], [], [], []
        self.stt = NS(close=lambda: self.closed.append(1))

    def start(self, wrapped, **kw):
        def voice(stt, talk):
            self.voice.append((stt, talk))
            return wrapped

        def dictation(talk):
            self.made.append(talk)
            return self.stt
        parts, _ = fakes(self.log, telegram=None, dictation=dictation, voice=voice, **kw)
        host = service_host.build(self.root, config(remote_bind=REMOTE, telegram_enabled=True), parts)
        with mock.patch.object(service_host.talk_tg_wire, "build", return_value=port.Refusal("off")) as build:
            got = host.start()
        return host, got, build

    def test_the_wire_gets_the_wrapped_shared_queue(self):
        wrapped = object()
        host, got, build = self.start(wrapped)
        self.assertIsNone(got)
        self.addCleanup(host.stop, 1.0)
        self.assertIs(build.call_args.kwargs["transcriber"], wrapped)
        self.assertEqual(self.voice, [(self.stt, self.root / "talk")])
        self.assertEqual(self.made, [self.root / "talk"])  # one queue, made once
        self.assertIs(host._service.sink.transcriber, self.stt)  # the PC side holds the same instance
        self.assertIs(self.voice[0][0], host._service.sink.transcriber)
        self.assertEqual(service_host.default_parts()["voice"].__module__, "jarvis.voice_decode")

    def test_no_decoder_gives_the_wire_no_transcriber(self):
        host, got, build = self.start(None)
        self.assertIsNone(got)
        self.addCleanup(host.stop, 1.0)
        self.assertIsNone(build.call_args.kwargs["transcriber"])

    def test_a_failed_service_closes_the_queue(self):
        _host, got, _build = self.start(None, fault=("service", "raise"))
        self.assertIsNotNone(got)
        self.assertEqual(self.closed, [1])

    def test_the_wire_and_the_service_get_the_one_sources(self):
        """SPEAKPORT1T F1 / K41-b: job_sources.make runs once, before the phone wire; the same Sources reaches
        talk_tg_wire.build(jobs=) and the service's jobs=, and a refused make gives both None (never the Refused)."""
        for refused in (False, True):
            with self.subTest(refused=refused):
                got = []

                def service(*_a, lock=None, jobs="unset", **_k):
                    got.append(jobs)
                    return Service(self.log, lock, "stopped")
                answer = {"return_value": job_sources.Refused("marks_unreadable")} if refused \
                    else {"wraps": job_sources.make}
                with mock.patch.object(job_sources, "make", **answer) as made:
                    host, started, build = self.start(None, service=service)
                try:
                    self.assertIsNone(started)
                    self.assertEqual(made.call_count, 1)
                    self.assertEqual(len(got), 1)
                    self.assertIs(build.call_args.kwargs["jobs"], got[0])
                    if refused:
                        self.assertIsNone(got[0])
                    else:
                        self.assertIsInstance(got[0], job_sources.Sources)
                        self.assertIs(got[0], host._jobs)
                finally:
                    self.assertEqual(host.stop(1.0), "stopped")


class SpeakerHostTest(unittest.TestCase):
    """SPEAKPORT1U F1 / K41-b: the host builds the one PC Speaker and hands it to the service."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.log, self.lines, self.kw, self.svcs = Path(tmp.name), [], [], [], []
        self.gate, self.boom = threading.Event(), False
        self.addCleanup(self.gate.set)

    def start(self, tts=None):
        def speak(_text):
            return b"RIFF" if self.gate.wait(5) else b""

        def service(*_a, lock=None, **kw):
            self.kw.append(kw)
            if self.boom:
                raise RuntimeError("boom")
            svc = Service(self.log, lock, "stopped")
            svc.outbox = object()
            self.svcs.append(svc)
            return svc

        ticks = [1000.0]

        def clock():  # CK12: injected, never read for timing asserts
            ticks[0] += 0.001
            return ticks[0]

        parts, state = fakes(self.log, service=service, clock=clock, tts=tts or (lambda: (NS(speak=speak), "")))
        host = service_host.build(self.root, config(remote_bind=REMOTE), parts)
        self.addCleanup(host.stop)
        return host, host.start(self.lines.append), state

    def ses(self):
        return [line for line in self.lines if str(line).startswith("ses:")]

    def test_one_speaker_reads_said_uses_the_phone_redactor_the_one_sources_and_the_outbox(self):
        _host, started, state = self.start()
        self.assertIsNone(started)
        kw = self.kw[-1]
        speaker = kw["speaker"]
        self.assertIsInstance(speaker, talk_tts.Speaker)
        self.assertIs(speaker._read(), kw["said"])
        self.assertIs(speaker._redact, talk_tg_wire.speech_redactor())
        self.assertIsInstance(kw["jobs"], job_sources.Sources)
        self.assertIs(speaker._src, kw["jobs"])
        self.assertEqual(self.ses(), [])
        self.assertTrue(state["options"])
        for options in state["options"]:
            self.assertIs(options["outbox"], self.svcs[-1].outbox)

    def test_the_jobs_panel_stops_speech_while_the_service_starts_it(self):
        """CK10: the one Speaker is reached from the service path and the jobs stopper path at once."""
        host, _started, _state = self.start()
        kw = self.kw[-1]
        speaker, jobs = kw["speaker"], kw["jobs"]
        kw["said"][:] = [{"id": 0, "who": "jarvis", "kind": "text", "text": "merhaba"}]
        self.assertNotIsInstance(speaker.start("a" * 16, 0), talk_tts.Refusal)
        speech = [j for j in jobs.jobs() if j.kind == "speech"]
        self.assertEqual(len(speech), 1)
        self.assertNotIsInstance(jobs.stop(speech[0].id), job_sources.Refused)
        errors, barrier = [], threading.Barrier(2)

        def run(work):
            try:
                barrier.wait(5)
                work()
            except Exception as exc:
                errors.append(exc)

        def starts():
            for device in ("b" * 16, "c" * 16):
                speaker.start(device, 0)

        def stops():
            for _ in range(20):
                for job in jobs.jobs():
                    if job.kind == "speech":
                        jobs.stop(job.id)

        threads = [threading.Thread(target=run, args=(work,)) for work in (starts, stops)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.gate.set()
        self.assertEqual(errors, [])
        host.stop()
        self.assertEqual(speaker.start("a" * 16, 0).reason, "closed")

    def test_no_engine_starts_the_service_with_one_ses_line(self):
        _host, started, _state = self.start(tts=lambda: (None, "no_engine"))
        self.assertIsNone(started)
        self.assertIsNone(self.kw[-1]["speaker"])
        self.assertEqual(self.ses(), ["ses: no_engine"])

    def test_the_default_part_reads_only_the_given_home(self):
        _host, started, _state = self.start(tts=functools.partial(tts_engine.make_tts, home=str(self.root)))
        self.assertIsNone(started)
        self.assertIsNone(self.kw[-1]["speaker"])
        self.assertEqual(len(self.ses()), 1)
        self.assertTrue(self.ses()[0].startswith("ses: no_engine"))

    def test_a_broken_redactor_accessor_builds_no_speaker(self):
        for broken in (None, lambda: "not callable"):
            with self.subTest(broken=broken):
                self.kw.clear()
                self.lines.clear()
                with mock.patch.object(service_host.talk_tg_wire, "speech_redactor", new=broken):
                    host, started, _state = self.start()
                    self.assertIsNone(started)
                    self.assertIsNone(self.kw[-1]["speaker"])
                    self.assertEqual(self.ses(), ["ses: no_redactor"])
                    host.stop()

    def test_a_refused_speech_register_closes_the_built_speaker(self):
        real_register, real_close, closed = job_sources.Sources.register, talk_tts.Speaker.close, []

        def register(src, kind, *a, **k):
            return job_sources.Refused("taken") if kind == "speech" else real_register(src, kind, *a, **k)

        def close(speaker, *a, **k):
            closed.append(speaker)
            return real_close(speaker, *a, **k)

        with mock.patch.object(job_sources.Sources, "register", register), \
                mock.patch.object(talk_tts.Speaker, "close", close):
            _host, started, _state = self.start()
        self.assertIsNone(started)
        self.assertIsNone(self.kw[-1]["speaker"])
        self.assertEqual(self.ses(), ["ses: register"])
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].start("a" * 16, 0).reason, "closed")

    def test_stop_closes_the_speaker_and_a_restart_builds_a_new_one(self):
        host, _started, _state = self.start()
        first = self.kw[-1]["speaker"]
        host.stop()
        self.assertEqual(first.start("a" * 16, 0).reason, "closed")
        self.assertIsNone(host.start(self.lines.append))
        second = self.kw[-1]["speaker"]
        self.assertIsInstance(second, talk_tts.Speaker)
        self.assertIsNot(second, first)
        self.assertIs(second._src, self.kw[-1]["jobs"])
        self.assertEqual(self.ses(), [])

    def engines(self, close=None):
        """F16: a tts part that keeps its closable worker in .engine, as engine_proc.Tts does."""
        made, closed = [], []

        def tts():
            inner = NS()
            inner.close = close or (lambda: closed.append(inner))
            made.append(inner)
            return NS(speak=lambda _text: b"RIFF" if self.gate.wait(5) else b"", engine=inner), ""
        return tts, made, closed

    def test_stop_closes_the_tts_engine_once_and_a_restart_closes_the_new_one(self):  # F16
        tts, made, closed = self.engines()
        host, _started, _state = self.start(tts=tts)
        self.assertEqual(closed, [])
        self.assertEqual(host.stop(), "stopped")
        self.assertEqual(closed, made)
        self.assertEqual(host.stop(), "stopped")
        self.assertEqual(len(closed), 1)  # a second stop closes nothing again
        self.assertIsNone(host.start(self.lines.append))
        self.assertEqual(host.stop(), "stopped")
        self.assertEqual(len(made), 2)
        self.assertEqual(closed, made)

    def test_an_engine_no_speaker_keeps_is_closed(self):  # F16: refused or raising register, an unwound start
        real_register = job_sources.Sources.register

        def refused(src, kind, *a, **k):
            return job_sources.Refused("taken") if kind == "speech" else real_register(src, kind, *a, **k)

        def raising(src, kind, *a, **k):
            if kind == "speech":
                raise RuntimeError("x")
            return real_register(src, kind, *a, **k)
        for register in (refused, raising):
            with self.subTest(register=register.__name__):
                tts, made, closed = self.engines()
                with mock.patch.object(job_sources.Sources, "register", register):
                    host, started, _state = self.start(tts=tts)
                self.assertIsNone(started)
                self.assertIsNone(self.kw[-1]["speaker"])
                self.assertEqual((len(made), closed), (1, made))
                self.assertEqual(host.stop(), "stopped")
                self.assertEqual(len(closed), 1)  # the stop does not close it again
        self.boom = True
        tts, made, closed = self.engines()
        _host, started, _state = self.start(tts=tts)
        self.assertIsNotNone(started)  # the service raised: start unwinds
        self.assertEqual((len(made), closed), (1, made))
        self.assertEqual(self.kw[-1]["speaker"].start("a" * 16, 0).reason, "closed")

    def test_a_stuck_synthesis_keeps_the_stop_open_until_it_ends(self):  # F4: Speaker.close and Host stop
        entered = threading.Event()

        def speak(_text):
            entered.set()
            return b"RIFF" if self.gate.wait(5) else b""
        host, _started, _state = self.start(tts=lambda: (NS(speak=speak), ""))
        kw = self.kw[-1]
        speaker = kw["speaker"]
        kw["said"][:] = [{"id": 0, "who": "jarvis", "kind": "text", "text": "merhaba"}]
        self.assertNotIsInstance(speaker.start("a" * 16, 0), talk_tts.Refusal)
        self.assertTrue(entered.wait(5))
        self.assertEqual(speaker.close(0).reason, "still_running")  # running, inside engine.speak
        self.assertEqual(speaker.close(0).reason, "still_running")  # stopped but still inside: a retry is not done
        self.assertEqual(host.stop(0), "still_running")
        self.gate.set()
        self.assertIsNone(speaker.close(talk_tts.MAX_WAIT))
        self.assertEqual(host.stop(), "stopped")

    def test_a_slow_engine_close_is_waited_for_and_never_doubled(self):  # F16: one closer per engine
        release, calls, old = threading.Event(), [], set(threading.enumerate())

        def close():
            release.wait(30)
            calls.append(1)
        tts, _made, _closed = self.engines(close=close)
        host, _started, _state = self.start(tts=tts)
        self.addCleanup(release.set)  # LIFO: runs before start()'s host.stop cleanup
        self.assertEqual(host.stop(0), "still_running")
        self.assertEqual(host.stop(0), "still_running")
        closers = [t for t in threading.enumerate() if t.name == "tts-close" and t not in old]
        self.assertEqual((len(closers), calls), (1, []))
        release.set()
        self.assertEqual(host.stop(), "stopped")
        self.assertEqual(calls, [1])
        self.assertFalse(closers[0].is_alive())


LOCAL_NOW = 1_798_013_159.0  # 2026-12-23 08:05:59 UTC, a Wednesday; 11:05 at the +180 minutes of LOCAL_TZ
LOCAL_TZ = 180
SAAT, GUN = "Saat 11:05.", "Bugün 23 Aralık 2026, Çarşamba."
DAY_TEXT = "Bugün 1 iş: 1 bitti\n• rapor — bitti"


class LocalAnswerTest(unittest.TestCase):
    """E1LOCALWIRE1: on the service that service_host.build makes, reached over the real server (Nitro window) and
    in process (Predator window), the time and the date are answered without a brain turn."""

    def built(self, answer="Tamam.", **parts):
        from tests import test_face_host_parity as parity, test_face_local_service as local  # parity imports us
        self.calls = calls = []

        def runner(argv, stdin, timeout):
            calls.append(stdin.decode("utf-8"))
            return 0, answer.encode("utf-8"), "s-1", False

        def brain():
            return brain_port.BrainPort(runner, lambda *_: ("brain",), object(), {}, local.Tick().now, 30.0, 1000)
        with mock.patch.object(parity, "ROWS", ()):
            self.run_ = parity.ParityCase.start(self, brain=brain, wall=lambda: LOCAL_NOW,
                                                **{"tz": lambda _now: LOCAL_TZ, **parts})
        self.svc = self.run_.svc
        return self.run_

    def send(self, side, words, shown=True):
        """One typed turn of that side's window -> its reply text, read back in the same window."""
        from tests.test_face_net_server import req
        if side == "remote":
            command = wire.encode_command(port.Command("send_text", text=words))
            status, body = self.run_.ask(req("POST", "/command", command, self.run_.key))
            self.assertEqual(status, 200)
            entry = wire.decode_command_response(body, send_text=True)[1]["turn"]
        else:
            entry = self.run_.service.send({"name": "send_text", "text": words}, port.LOCAL_DEVICE).entry_id
        return self.reply(entry, side, shown)

    def reply(self, entry, side="local", shown=True):
        self.assertRegex(str(entry), r"^in:pc:")
        key = "reply:" + entry[6:]
        self.assertTrue(until(lambda: key in self.svc._core.lines), entry)
        if not shown:
            return self.svc._core.lines[key].text
        view = self.run_.remote_view if side == "remote" else self.run_.local_view
        self.assertTrue(until(lambda: any(r.entry_id == key for r in view().rows)), entry)
        return next(r.text for r in view().rows if r.entry_id == key)

    def test_time_question_is_answered_without_a_brain_start(self):
        self.built()
        self.assertEqual(self.send("remote", "saat kaç"), SAAT)
        self.assertEqual(self.send("local", "Saat kaç?"), SAAT)
        self.assertEqual(self.send("local", "bugün ayın kaçı"), GUN)
        self.assertEqual(self.calls, [])

    def test_spoken_date_question_is_answered_without_a_brain_start(self):
        """The dictated words of a window, then a voice message of the phone: both reach the same turn path."""
        spoken = NS(status="done", text="Bugün ayın kaçı?", truncated=False, reason="")
        from tests import test_face_host_parity as parity
        said = []
        run = self.built(tts=lambda: (NS(speak=lambda t: said.append(t) or b"RIFF"), ""))
        with mock.patch.object(parity.Transcriber, "result", lambda _self, _id: spoken):
            run.service.sink("audio", "a.wav", parity.AUDIO["local"].encode("ascii"))
            self.assertTrue(until(lambda: any(t.state == "done" for t in run.local_view().transcripts)))
            words = next(t.text for t in run.local_view().transcripts)
        self.assertEqual(self.send("local", words), GUN)
        self.svc._inbox.put({"id": "tg.7", "kind": "text", "text": words})  # a phone transcript's item
        self.assertEqual(self.reply("in:pc:tg.7"), GUN)
        self.assertEqual(self.calls, [])
        row = next(r.entry_id for r in run.local_view().rows if r.text == GUN)
        got = run.service.send({"name": "speak_request", "entry_id": row}, port.LOCAL_DEVICE)
        self.assertNotIsInstance(got, port.Refusal)
        self.assertTrue(until(lambda: said))  # read aloud like a brain reply
        self.assertIn("yirmi üç Aralık", said[0])

    def test_neg_greeting_and_thanks_go_to_the_brain(self):
        self.built()
        for n, words in enumerate(("merhaba", "günaydın", "teşekkürler", "tşk"), 1):
            self.assertEqual(self.send("remote" if n % 2 else "local", words), "Tamam.", words)
            self.assertEqual(len(self.calls), n, words)

    def test_neg_not_asked_while_a_question_waits(self):
        self.built("Hangi şehir için bakayım?")
        for side in ("remote", "local"):
            self.send(side, "hava nasıl")
            before = len(self.calls)
            self.assertEqual(self.send(side, "saat kaç"), "Hangi şehir için bakayım?", side)
            self.assertEqual(len(self.calls), before + 1, side)

    def test_neg_not_asked_with_an_open_card(self):
        self.built()
        card = {"id": "c1", "kind": "approval_card", "who": "jarvis", "ts": LOCAL_NOW, "text": "Onay",
                "card_id": "card-1", "state": "PENDING", "after": ""}
        self.svc._voice_rows = [card]  # the row a wired card would add to the conversation
        self.send("local", "merhaba")
        self.assertEqual(self.svc._view.open_cards, {"card-1"})
        for n, side in enumerate(("remote", "local"), 2):
            self.assertEqual(self.send(side, "saat kaç"), "Tamam.", side)
            self.assertEqual(len(self.calls), n, side)
        card["state"] = "APPROVED"  # settled: its buttons are gone
        self.send("local", "tamam mı")
        self.assertEqual(self.svc._view.open_cards, frozenset())
        self.assertEqual(self.send("local", "saat kaç"), SAAT)

    def test_neg_attachment_error_goes_to_the_brain(self):
        self.built()
        index = self.svc._attach
        self.assertIsNotNone(index)
        with mock.patch.object(index, "for_entry", side_effect=OSError("index")):
            sent = self.run_.service.send({"name": "send_text", "text": "saat kaç"}, port.LOCAL_DEVICE).entry_id
            self.assertTrue(until(lambda: "reply:" + sent[6:] in self.svc._core.lines))
        self.assertEqual(self.reply(sent), "Tamam.")
        with mock.patch.object(index, "bind", side_effect=OSError("index")):
            self.assertEqual(self.send("remote", "saat kaç"), "Tamam.")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.send("remote", "saat kaç"), SAAT)

    def test_next_brain_turn_sees_the_local_pair(self):
        self.built()
        self.assertEqual(self.send("local", "saat kaç"), SAAT)
        self.assertEqual(self.send("local", "peki yarın"), "Tamam.")
        self.assertEqual(len(self.calls), 1)
        self.assertRegex(self.calls[0], r"(?s)user:\n[^\n]*\nsaat kaç.*jarvis:\n[^\n]*\nSaat 11:05\..*peki yarın")

    def test_neg_dora_refused_text_gets_no_local_answer(self):
        self.built()
        with mock.patch.object(brain_port.dora_screen, "screen", lambda text, _deny=None: ("saat" not in text, "deny")):
            for side in ("remote", "local"):
                self.send(side, "saat kaç", shown=False)
        self.assertEqual({line.text for line in self.svc._core.lines.values()}, {local_service.DORA_NOTE})  # note and reply
        self.assertFalse([k for k, line in self.svc._core.lines.items() if "saat" in line.text.casefold()])
        self.assertEqual(self.send("local", "saat kaç"), SAAT)  # the same words, once the screen passes them

    def test_local_answer_is_logged_and_acked_once(self):
        """CK10: both windows ask at the same moment; each turn has one reply line and leaves the inbox once."""
        run, acks = self.built(), []
        real = self.svc._inbox.ack
        self.svc._inbox.ack = lambda item: acks.append(item) or real(item)
        barrier, got = threading.Barrier(2), {}

        def ask(side):
            barrier.wait(10)
            got[side] = self.send(side, "saat kaç")
        threads = [threading.Thread(target=ask, args=(side,)) for side in ("remote", "local")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(got, {"remote": SAAT, "local": SAAT})
        lines = self.svc._core.lines
        turns = [k for k in lines if k.startswith("in:pc:")]
        self.assertEqual(len(turns), 2)
        self.assertTrue(until(lambda: len(acks) >= 2))
        self.assertEqual(sorted(acks), sorted(k[6:] for k in turns))
        self.assertEqual(sum(k.startswith("reply:") for k in lines), 2)
        self.assertEqual(sum(r.text == SAAT for r in run.local_view().rows), 2)
        self.assertEqual(self.calls, [])


class DayAskTest(LocalAnswerTest.__base__):
    """AC9ASK1: "Bugün ne yaptın?" on the service that service_host.build makes, from the Nitro window (the real
    server) and the Predator window (in process), is answered by the host's own day text."""

    make = LocalAnswerTest.built

    def built(self, **parts):
        """The built host; one job ended by an earlier process is in today's journal and in no memory."""
        run = self.make(**parts)
        self.root = Path(run.host._root)
        deny_list(self, self.root)
        self.state = self.root / "talk" / "state"
        self.state.mkdir(parents=True, exist_ok=True)
        self.job("rapor")
        self.assertEqual(run.host._jobs.jobs(), [])
        return run

    def job(self, title):
        old = job_sources.make(self.state, clock=lambda: LOCAL_NOW - 3600)
        self.assertIsInstance(old, job_sources.Sources)
        self.assertIsNone(old.end(old.begin("send_to_phone", title, stoppable=True), True))

    def ask(self, side, words="Bugün ne yaptın?"):
        """The text of the one new row in that side's own window; the receipt names no turn to wait for."""
        from tests.test_face_net_server import req
        run = self.run_
        view = run.remote_view if side == "remote" else run.local_view

        def rows():
            return {r.entry_id: r.text for r in view().rows if str(r.entry_id).startswith("voice:")}
        before = rows()
        if side == "remote":
            status, body = run.ask(req("POST", "/command", wire.encode_command(port.Command("send_text", text=words)),
                                       run.key))
            self.assertEqual((status, wire.decode_command_response(body)), (200, (None, None)))
        else:
            self.assertIsNone(run.service.send({"name": "send_text", "text": words}, port.LOCAL_DEVICE).entry_id)
        new = [text for key, text in rows().items() if key not in before]
        self.assertEqual(len(new), 1, new)
        return new[0]

    def daysum(self):
        return [x["key"] for x in self.run_.host._log.read() if str(x.get("key")).startswith("reply:daysum-")]

    def test_neg_screen_refusal_gives_fixed_line(self):
        def fault(_text):
            raise RuntimeError("x")
        for name, screen in (("refused", lambda _t: (False, "deny")), ("raises", fault), ("odd", lambda _t: 1)):
            self.built(screen=screen)
            for side in ("remote", "local"):
                with self.subTest(screen=name, side=side):
                    self.assertEqual(self.ask(side), day_summary.REFUSED)
            self.assertEqual(self.calls, [])

    def test_neg_a_denied_title_of_the_journal_never_reaches_a_window(self):
        self.built()  # the real screen over a temp list
        self.job("yasakkelime")  # denied when it is written: the journal keeps no title
        for side in ("remote", "local"):
            self.assertEqual(self.ask(side), "Bugün 2 iş: 2 bitti\n• (başlıksız) — bitti\n• rapor — bitti", side)
        deny = self.root / "deny.json"  # "rapor" is denied only now, after it was written
        deny.write_text(deny.read_text(encoding="utf-8").replace("yasakkelime", "rapor"), encoding="utf-8")
        for side in ("remote", "local"):
            self.assertEqual(self.ask(side), day_summary.REFUSED, side)
        self.assertEqual(self.calls, [])

    def test_neg_unreadable_journal_gives_fixed_line(self):
        self.built()
        path, = self.state.glob("job_day-*.jsonl")
        with open(path, "ab") as f:
            f.write(b"{broken\n")
        for side in ("remote", "local"):
            self.assertEqual(self.ask(side), day_summary.REFUSED, side)
        self.assertEqual(self.calls, [])

    def test_neg_asking_does_not_mark_2130_as_sent(self):
        now = [LOCAL_NOW + 11 * 3600]  # 22:05 local, after the 21:30 minute
        run = self.built()
        run.host._p["wall"] = self.svc._wall = lambda: now[0]
        for side in ("remote", "local"):
            self.assertEqual(self.ask(side), DAY_TEXT, side)
        self.assertFalse((self.state / "day_tick.txt").exists())
        self.assertEqual(self.daysum(), [])
        run.host._day_tick()  # the evening text still goes out, once, and asking after it changes nothing
        self.assertEqual(self.daysum(), ["reply:daysum-2026-12-23"])
        self.assertEqual(self.ask("local"), DAY_TEXT)
        run.host._day_tick()
        self.assertEqual((self.daysum(), run.host._counts["day_tick_errors"]), (["reply:daysum-2026-12-23"], 0))
        self.assertEqual((self.state / "day_tick.txt").read_text(encoding="ascii"), "2026-12-23")

    def test_neg_question_does_not_reach_model(self):
        self.built()
        for side in ("remote", "local"):
            for words in ("Bugün ne yaptın?", "Jarvis, bugün neler yaptın", "günün özeti"):
                self.assertEqual(self.ask(side, words), DAY_TEXT, (side, words))
        self.assertEqual(self.calls, [])
        self.assertEqual([i for i in self.svc._inbox.take(10) if i.get("kind") == "text"], [])

    def test_today_question_answers_from_journal(self):
        run = self.built()
        for side in ("remote", "local"):
            self.assertEqual(self.ask(side), DAY_TEXT, side)
        self.assertEqual(run.host.day_text(LOCAL_NOW), DAY_TEXT)  # the same text as the 21:30 one
        self.job("tablo")  # a later answer reads the journal again
        self.assertEqual(self.ask("local"), "Bugün 2 iş: 2 bitti\n• rapor — bitti\n• tablo — bitti")
        self.assertEqual(self.calls, [])

    def test_spoken_today_question_answers_from_journal(self):
        """The dictated words of a window, sent as that window sends them."""
        from tests import test_face_host_parity as parity
        run = self.built()
        spoken = NS(status="done", text="Bugün ne yaptın?", truncated=False, reason="")
        with mock.patch.object(parity.Transcriber, "result", lambda _self, _id: spoken):
            run.service.sink("audio", "a.wav", parity.AUDIO["local"].encode("ascii"))
            self.assertTrue(until(lambda: any(t.state == "done" for t in run.local_view().transcripts)))
            words = next(t.text for t in run.local_view().transcripts)
        self.assertEqual(self.ask("local", words), DAY_TEXT)
        self.assertEqual(self.calls, [])

    def test_phone_text_is_not_answered_here_and_stays_a_turn(self):
        """Windows only: a Telegram text goes from the inbox to the brain and never through the voice path."""
        self.built()
        self.svc._inbox.put({"id": "tg.7", "kind": "text", "text": "Bugün ne yaptın?"})
        self.assertTrue(until(lambda: "reply:tg.7" in self.svc._core.lines))
        self.assertEqual((len(self.calls), self.svc._voice_n), (1, 0))

    def test_two_windows_asking_at_once_get_one_answer_each(self):
        run = self.built()
        start, errors = threading.Barrier(3), []

        def work(call):
            try:
                start.wait(5)
                call()
            except Exception as error:  # noqa: BLE001 - a thread's failure must fail the test
                errors.append(error)
        words = {"name": "send_text", "text": "bugün ne yaptın"}
        calls = [lambda d=d: run.service.send(dict(words), d) for d in (port.LOCAL_DEVICE, run.device)]
        calls.append(lambda: run.host.day_text(LOCAL_NOW))  # the 21:30 thread reads the same journal
        threads = [threading.Thread(target=work, args=(c,)) for c in calls]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual((errors, [t.is_alive() for t in threads]), ([], [False] * 3))
        self.assertEqual([r["text"] for r in self.svc._voice_rows], [DAY_TEXT] * 2)
        self.assertEqual(self.calls, [])


class StaticTest(unittest.TestCase):
    def test_imports_and_forbidden_text(self):
        source = Path(service_host.__file__).read_text(encoding="utf-8")
        used = {}
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                used.update({a.name: used.get(a.name, set()) | {a.name} for a in node.names})
            elif isinstance(node, ast.ImportFrom):
                used[node.module] = used.get(node.module, set()) | {a.name for a in node.names}
        self.assertEqual(set(used), {"__future__", "argparse", "signal", "sys", "threading", "time",
                                     "dataclasses", "pathlib", "jarvis", "jarvis.face"})
        self.assertEqual(used["jarvis"], {"app_version", "brain_choice", "brain_runtime", "brain_standby", "conv_job_source", "conv_request", "day_summary", "dora_screen", "job_sources", "run_registry",
                                          "talk_attach_index", "talk_boundary", "talk_tg_in", "talk_tg_out", "talk_tg_wire", "talk_topics", "talk_tts", "tts_engine",
                                          "voice_decode"})
        self.assertEqual(used["jarvis.face"], {"devices", "dictation", "file_blobs", "keystore", "local_pair",
                                               "local_service", "net_server", "service_config"})
        each(self, ["subprocess", "os.system", "environ", "getenv", "token", "credential", "jarvis.face.port"],
             lambda word: self.assertNotIn(word, source))
        self.assertIsNotNone(local_service.LocalService)
