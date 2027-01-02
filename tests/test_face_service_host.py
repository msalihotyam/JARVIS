"""FACEHOST1: the service host process - start order, unwind, phone-copy loop, stop, status, CLI."""
import ast
import dataclasses
import functools
import http.client
import contextlib
import json
import os
import socket
import sys
import re
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

from unittest import mock

from jarvis import (brain_choice, brain_menu, brain_port, brain_standby, card_command, card_flow, clarify, contract_dialog, day_summary, job_day, job_sources, phone_card_source, run_registry, start_dialog,
                    talk_card, talk_card_source, talk_card_store, talk_redact, talk_tg_wire, talk_tts, tts_engine,
                    work_intake, work_queue)
from jarvis import attn_ledger, push_ring
from jarvis.core import AgentCore
from jarvis.face import dictation, keystore, local_pair, local_service, net_server, port, service_config, service_host, wire
from jarvis.memory import SQLiteMemoryStore
from jarvis.n6_usage import Reading
from jarvis.registry import ToolRegistry
from jarvis.work_ledger import RunState
from jarvis.face import devices
from jarvis.face.keystore import DeviceKey
from jarvis.work_plan import Refusal
from tests import test_jarvis_ctl as ctl
from tests import test_shell_card
from tests.adversarial import each, narrow_stdout
from tests.test_brain_menu import ROWS, catalog_file
from tests.test_cmd_run import FakeChild
from tests.test_dora_screen import GH, SYNTH, write_list
from tests.test_face_net_server import FakeConn, Harness, TAIL, req
from tests.test_job_sources import deny_list
from tests.test_work_clarify_dialog import REST
from tests.test_work_plan import example
from tests.test_work_planner import FakePlanner, covering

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
             "tts": _no_tts, "out_root": lambda *_a: None, **extra}  # never the PC's real output folder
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
        self.assertEqual(state["serves"], [("127.0.0.1", DEVICE.device_id), (REMOTE, DEVICE.device_id)])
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
        self.assertEqual(jobs["send_to_phone"], ("Telefona mesaj", "done"))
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

    def test_neg_no_telegram_builds_no_documents_port(self):
        """TGDOCWIRE1: without Telegram the output folder is not asked for, no port and no folder is made."""
        asked, tg = [], dict.fromkeys(service_host.TELEGRAM_KEYS, object())
        for enabled, pieces in ((False, tg), (True, None)):
            with self.subTest(enabled=enabled), \
                    mock.patch.object(talk_tg_wire, "Documents", side_effect=AssertionError("built")) as made:
                host, _ = self.host(cfg=config(telegram_enabled=enabled), telegram=lambda *_a, pieces=pieces: pieces,
                                    out_root=lambda *_a: asked.append(_a) or str(self.root))
                self.assertIsNone(host.start())
                self.addCleanup(host.stop, 5.0)
                self.assertIsNone(host._documents)
                self.assertEqual(host.stop(5.0), "stopped")
                made.assert_not_called()
        self.assertEqual(asked, [])
        self.assertFalse((self.root / "data" / "talk_attachments" / "telegram_documents").exists())

    def test_one_documents_port_per_start_from_the_hosts_own_pieces(self):
        tg = dict.fromkeys(service_host.TELEGRAM_KEYS, object())
        tg["redact"], asked, stepped = None, [], threading.Event()

        def step(*_a, **kw):
            self.assertNotIn("documents", kw)  # a test double keeps its call
            stepped.set()
        with mock.patch.object(talk_tg_wire, "Documents", side_effect=lambda *a, **kw: (a, kw)) as made:
            host, _ = self.host(cfg=config(telegram_enabled=True), telegram=lambda *_a: tg, phone_step=step,
                                phone_interval=0.01, out_root=lambda *a: asked.append(a) or str(self.root / "out"))
            self.assertIsNone(host.start())
            self.addCleanup(host.stop, 5.0)
            self.assertTrue(stepped.wait(60))  # a hang guard
            self.assertEqual(host._documents, (
                (tg["client"], None, str(self.root / "out"),
                 self.root / "data" / "talk_attachments" / "telegram_documents", host._halt), {"jobs": host._jobs}))
            self.assertIsInstance(host._jobs, job_sources.Sources)
            self.assertEqual(host.stop(5.0), "stopped")
            self.assertIsNone(host._documents)
        self.assertEqual((made.call_count, asked), (1, [(self.root, self.root)]))

    def test_neg_a_failed_start_leaves_no_documents_port(self):
        tg = dict.fromkeys(service_host.TELEGRAM_KEYS, object())
        with mock.patch.object(talk_tg_wire, "Documents", return_value=object()) as made:
            host, _ = self.host(cfg=config(telegram_enabled=True), telegram=lambda *_a: tg,
                                fault=("loopback", "refuse"), out_root=lambda *_a: str(self.root))
            self.assertEqual(type(host.start()), service_host.StartFailure)
        made.assert_called_once()
        self.assertIsNone(host._documents)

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

    def paired_root(self):
        """A root whose real registry holds this window's device; its next start is due for a last_seen note."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free = probe.getsockname()[1]
        kept, ticks = {}, [1000.0]

        def clock():
            ticks[0] += 0.01
            return ticks[0]
        store = NS(load=lambda: DeviceKey(kept["key"]) if "key" in kept else port.Refusal("missing"),
                   load_address=lambda: kept.get("address", port.Refusal("missing")),
                   save=lambda key: kept.update(key=key), save_address=lambda ip, no: kept.update(address=(ip, no)))
        wall = [1_700_000_000]
        parts = {"store": lambda: store, "brain": Brain, "clock": clock, "wall": lambda: wall[0],
                 "server_options": {"auth_delay": 0}, "dictation": _no_home_dictation, "tts": _no_tts}
        root = Path(tmp.name)

        def build():
            return service_host.build(root, service_config.ServiceConfig(port=free), parts)
        host = build()
        self.assertIsNone(host.start())
        self.assertEqual(host.stop(5.0), "stopped")
        wall[0] += devices.SEEN_EVERY
        return root, build, free, kept

    def status(self, free, key):
        conn = http.client.HTTPConnection("127.0.0.1", free, timeout=5)
        try:
            conn.request("GET", "/view?since=0", headers={"Authorization": "Bearer " + key})
            return conn.getresponse().status
        finally:
            conn.close()

    def break_lock(self, root):
        (lock,) = root.rglob("devices.writer.lock")
        lock.unlink()
        lock.mkdir()  # os.open refuses a folder on every system

    def test_a_start_with_an_unusable_registry_lock_goes_on_with_the_same_device(self):
        """DEVREGFIX2RLFIX F1: only the last_seen note needs the lock here, and it is worth no exit 2."""
        root, build, free, kept = self.paired_root()
        (path,) = root.rglob("devices.json")
        before, key = path.read_bytes(), kept["key"]
        self.break_lock(root)
        with mock.patch.object(devices, "LOCK_WAIT", 0):
            host = build()
            self.addCleanup(host.stop, 5.0)
            self.assertIsNone(host.start())
            self.assertEqual((self.status(free, key), self.status(free, "A" * 52)), (200, 401))
            self.assertEqual(host.stop(5.0), "stopped")
        self.assertEqual((path.read_bytes(), kept["key"]), (before, key))

    def test_neg_a_broken_registry_still_refuses_the_start(self):
        for lock_too in (False, True):
            with self.subTest(lock_too=lock_too):
                root, build, _free, _kept = self.paired_root()
                (path,) = root.rglob("devices.json")
                path.write_bytes(b"{broken")
                if lock_too:
                    self.break_lock(root)
                with mock.patch.object(devices, "LOCK_WAIT", 0):
                    host = build()
                    self.addCleanup(host.stop, 5.0)
                    self.assertEqual(host.start(), service_host.StartFailure("registry", "unreadable"))
                self.assertEqual(path.read_bytes(), b"{broken")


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
        self.addCleanup(sys.setswitchinterval, sys.getswitchinterval())
        sys.setswitchinterval(1e-4)  # threads change places often: the two busy readers do not starve the writer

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


class PickReadTest(unittest.TestCase):
    """BRAINPICK4: what the window reads, and the catalog that production names."""

    LADDER = ("low", "medium", "high", "xhigh", "max")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.catalog = self.root / "provider-catalog.json"

    def test_neg_a_broken_catalog_still_offers_the_families(self):
        every = dict.fromkeys(("fable", "opus", "sonnet", "haiku"), self.LADDER)

        def old():
            catalog_file(self.catalog, ROWS)
            data = json.loads(self.catalog.read_text(encoding="utf-8"))
            data["version"] = 0
            self.catalog.write_text(json.dumps(data), encoding="utf-8")

        def huge():
            catalog_file(self.catalog, ROWS)
            with self.catalog.open("ab") as file:
                file.write(b" " * brain_menu.MAX_BYTES)
        cases = {"missing": lambda: None, "folder": self.catalog.mkdir, "garbage": lambda: self.catalog.write_bytes(b"{\xff"),
                 "empty": lambda: self.catalog.write_bytes(b""), "old": old, "huge": huge,
                 "no family": lambda: catalog_file(self.catalog, [{"id": "gpt", "efforts": ["high"]}])}
        for name, make in cases.items():
            with self.subTest(catalog=name):
                make()
                pick = service_host._Pick(self.root, self.catalog, ladder=True)
                self.assertEqual({"family": "fable", "effort": "high", "menu": every}, pick.read())
                self.assertEqual(("opus", "high"), pick.save("opus", "high"))
                self.assertEqual(("opus", "high"), pick.begin())
                self.assertEqual(("opus", "high"), (pick.read()["family"], pick.read()["effort"]))
                self.assertEqual(brain_menu.Refused("unknown_model"), pick.save("gpt", "high"))
                self.assertEqual(brain_menu.Refused("bad_effort"), pick.save("opus", "huge"))
                brain_choice.path(self.root).unlink()
                if self.catalog.is_dir():
                    self.catalog.rmdir()
                else:
                    self.catalog.unlink(missing_ok=True)

    def test_a_good_catalog_decides_alone(self):
        pick = service_host._Pick(self.root, catalog_file(self.catalog, ROWS), ladder=True)
        self.assertEqual({"fable": self.LADDER[:3], "opus": self.LADDER, "sonnet": self.LADDER[:3], "haiku": ()},
                         pick.read()["menu"])
        self.assertEqual(brain_menu.Refused("bad_effort"), pick.save("sonnet", "max"))
        self.assertEqual(("haiku", None), pick.save("haiku", ""))
        self.assertEqual(("haiku", ""), (pick.read()["family"], pick.read()["effort"]))

    def test_neg_a_read_is_not_a_turn(self):
        """The turn that runs keeps its pick while the window reads a newer one."""
        pick = service_host._Pick(self.root, catalog_file(self.catalog, ROWS), ladder=True)
        pick.save("opus", "max")
        self.assertEqual(("opus", "max"), pick.begin())
        pick.save("sonnet", "low")
        self.assertEqual("sonnet", pick.read()["family"])
        self.assertEqual(("opus", "max"), pick.current())

    def test_a_read_during_saves_sees_a_whole_pick(self):
        """CK10: two windows read while a third saves and turns start; no save fails, no read is lost or half.
        BRAINPICK4FIX F7: what a thread raises is told, and a reader that read nothing is not a pass."""
        pick = service_host._Pick(self.root, catalog_file(self.catalog, ROWS), ladder=True)
        picks = (("opus", "max"), ("sonnet", "low"))
        pick.save(*picks[0])
        saves, seen, more, turns, errors = [], [], [], [], []
        stop, start = threading.Event(), threading.Barrier(4)
        self.addCleanup(sys.setswitchinterval, sys.getswitchinterval())
        sys.setswitchinterval(1e-4)

        def told(work, *args):
            try:
                start.wait(60)
                work(*args)
            except Exception as exc:  # noqa: BLE001 - a thread's error would be lost
                errors.append(exc)

        def save():
            try:
                saves.extend(pick.save(*picks[i % 2]) for i in range(60))
            finally:
                stop.set()

        def loop(read, out):
            out.append(read())  # at least one, however late the thread runs
            while not stop.is_set():
                out.append(read())

        def pair():
            got = pick.read()
            return got["family"], got["effort"]
        threads = [threading.Thread(target=told, args=args) for args in
                   ((save,), (loop, pair, seen), (loop, pair, more), (loop, pick.begin, turns))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual([picks[i % 2] for i in range(60)], saves)
        for read in (seen, more, turns):
            self.assertTrue(read)
            self.assertLessEqual(set(read), set(picks))

    def test_production_parts_name_the_catalog(self):
        """The service names the file that the main app keeps; the paths are compared, no file is opened."""
        from jarvis import model_catalog
        from jarvis.ui import preferences
        app = model_catalog.default_catalog_path(preferences.default_preferences_path())
        self.assertIs(service_host._catalog, service_host.default_parts()["catalog"])
        self.assertEqual(app, service_host._catalog(service_host.CODE))
        self.assertEqual(app, service_host._catalog(str(service_host.CODE)))

    def test_neg_another_root_names_no_catalog(self):
        """A test's root never reaches the operator's own catalog; a machine without a home folder has none."""
        for root in (self.root, str(self.root), service_host.CODE / "tests", None, 5, "a\0b"):
            with self.subTest(root=root):
                self.assertIsNone(service_host._catalog(root))
        with mock.patch.object(service_host.Path, "home", side_effect=RuntimeError("no home")):
            self.assertIsNone(service_host._catalog(service_host.CODE))


class PickSaveTest(unittest.TestCase):
    """BRAINPICK3A: _Pick.save judges the pair against the catalog of now; begin() loads with the same rows."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.catalog = catalog_file(self.root / "catalog.json", ROWS)
        self.pick = service_host._Pick(self.root, self.catalog)
        self.assertEqual(("opus", "max"), self.pick.save("opus", "max"))
        self.before = brain_choice.path(self.root).read_bytes()

    def assertRefused(self, reason, family, effort, pick=None):
        self.assertEqual(brain_menu.Refused(reason), (pick or self.pick).save(family, effort))
        self.assertEqual(self.before, brain_choice.path(self.root).read_bytes())

    def test_neg_unknown_effort_for_family_refused(self):
        self.assertRefused("bad_effort", "sonnet", "max")  # this catalog gives sonnet low, medium and high
        self.assertRefused("bad_effort", "haiku", "low")  # and haiku no effort at all
        self.assertEqual(("sonnet", "high"), self.pick.save("sonnet", "high"))

    def test_neg_a_family_outside_the_menu_is_refused(self):
        for family in ("opus-next", "gpt", "", None, 5, ["opus"]):
            with self.subTest(family=family):
                self.assertRefused("unknown_model", family, "low")
        self.assertRefused("unknown_model", "opus", "max", service_host._Pick(self.root, self.root / "missing.json"))

    def test_neg_a_failing_write_is_save_failed(self):
        for error in (PermissionError("held"), OSError("full")):
            with mock.patch.object(brain_choice.os, "replace", side_effect=error):
                self.assertRefused("save_failed", "sonnet", "low")
        self.assertEqual(("opus", "max"), self.pick.begin())

    def test_an_empty_effort_is_the_default_of_the_cli(self):
        self.assertEqual(("haiku", None), self.pick.save("haiku", ""))
        self.assertEqual(("haiku", None), self.pick.begin())

    def test_catalog_alias_choice_loads(self):
        brain_choice.path(self.root).write_text('{"family": "opus-next", "effort": "high"}', encoding="utf-8")
        self.assertEqual(("opus-next", "high"), self.pick.begin())
        self.assertIsNone(service_host._Pick(self.root).begin())  # no catalog names it: the default stays

    def test_a_saved_effort_that_left_the_catalog_is_not_used(self):
        """FUWARM1 1: the CLI lists only full ids and none of them takes "max" any more."""
        catalog_file(self.root / "catalog.json", [{"id": "claude-opus-5-5", "efforts": ["low", "high"]}])
        self.assertRefused("bad_effort", "opus", "max")
        self.assertIsNone(self.pick.begin())
        self.assertIsNone(self.pick.current())
        self.assertEqual(("opus", "high"), self.pick.save("opus", "high"))
        self.assertEqual(("opus", "high"), self.pick.begin())

    def test_neg_a_broken_catalog_gives_no_pick(self):
        self.assertEqual(("opus", "max"), self.pick.begin())
        for raw in (b"{", b"", b"[]", b"\xff"):
            with self.subTest(raw=raw):
                (self.root / "catalog.json").write_bytes(raw)
                self.assertRefused("unknown_model", "opus", "max")
                self.assertIsNone(self.pick.begin())
        self.assertIsNone(service_host._Pick(self.root, self.root / "missing.json").begin())
        self.assertEqual(("opus", "max"), service_host._Pick(self.root).begin())  # no catalog is configured: as before

    def test_neg_an_effort_of_another_type_gives_no_pick(self):
        class Odd:
            def __eq__(self, _other):
                raise RuntimeError("compared before its type was known")
            __hash__ = None
        for effort in (Odd(), 5, b"high", ["high"], True):
            with self.subTest(effort=type(effort).__name__):
                self.assertRefused("bad_effort", "opus", effort)
        for effort in ("5", "true", '["high"]', '{"a": 1}'):
            with self.subTest(effort=effort):
                brain_choice.path(self.root).write_text('{"family": "opus", "effort": %s}' % effort, encoding="utf-8")
                self.assertIsNone(self.pick.begin())

    def test_a_turn_that_starts_during_a_save_reads_a_whole_pick(self):
        """CK10: the window saves while turns start; with one lock no read is lost and no save fails."""
        picks, saves, reads, stop = (("opus", "max"), ("sonnet", "low")), [], [], threading.Event()
        start = threading.Barrier(3)

        def save():
            start.wait()
            saves.extend(self.pick.save(*picks[i % 2]) for i in range(100))
            stop.set()

        def begin():
            start.wait()
            while not stop.is_set():
                reads.append(self.pick.begin())
        threads = [threading.Thread(target=save), *(threading.Thread(target=begin) for _ in range(2))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual([picks[i % 2] for i in range(100)], saves)
        self.assertLessEqual(set(reads), set(picks))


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

    def test_neg_only_the_primary_port_gets_the_warm_switch(self):
        """E1WIRE2: the standby always starts fresh, so his "sıcak tut" never reaches it."""
        got = []

        def build_port(_cfg, _root):
            got.append((self.kw.get("warm"), self.kw.get("wrote")))
            return next(self.ports, self.standby)
        self.fake(lambda settings, root: NS(model="fake"), build_port)
        self.ports = iter((self.port,))

        def is_open():
            return True

        def wrote(_id):
            pass
        brain, _state = service_host.make_brain(self.root, self.settings('{"brain_live": true}'), warm=is_open,
                                                wrote=wrote)
        self.assertEqual((brain.primary, brain.standby), (self.port, self.standby))
        self.assertEqual(got, [(is_open, wrote), (None, None)])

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

    def test_an_ignored_pushover_live_is_counted_once(self):  # PUSHRING2
        for text, want in (('{"pushover_live": "true"}', 1), ('{"pushover_live": 1}', 1), ('{"pushover_live": null}', 1),
                           ('{"pushover_live": {}}', 1), ("{}", 0), ('{"pushover_live": false}', 0),
                           ('{"pushover_live": true}', 0)):
            with self.subTest(text=text):
                host, _state = self.host(self.settings(text), brain=None)
                self.addCleanup(host.stop)
                self.assertEqual(host.status()["counters"]["pushover_live_ignored"], want)
                self.assertIsNone(host.start(say=lambda _line: None))
                self.assertEqual(host.status()["counters"]["pushover_live_ignored"], want)  # once, not per start
        self.assertEqual(service_host.Host(self.root, NS(pushover_live_ignored=1), {})._counts["pushover_live_ignored"], 0)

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


class WarmTest(unittest.TestCase):
    """E1WIRE2: the warm session of the current topic, on the service that service_host.build makes, reached over the
    real server (Nitro window), in process (Predator window) and through the phone's inbox."""

    OPEN, CLOSED = "Sıcak mod açık; yeni mesaj gelmezse 20 dakika sonra kapanır.", "sıcak mod kapandı"
    send, reply = LocalAnswerTest.send, LocalAnswerTest.reply

    def built(self, **parts):
        from tests import test_face_host_parity as parity, test_face_local_service as local  # parity imports us
        self.calls, self.now, self.broken, self.on_run, self.started = [], 1000.0, False, None, []
        names = iter(range(1, 100))
        self.folder = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))) / "projects" / "records"
        self.folder.mkdir(parents=True)
        parts.setdefault("record_place", lambda _root, one: self.folder / (one + ".jsonl"))

        def argv(session, _tools, _entry=None):
            return ("brain", "--resume", session) if session else ("brain",)
        argv.resumes = True

        def runner(argv, stdin, timeout):
            resumed = argv[2] if len(argv) > 1 else ""
            text = stdin.decode("utf-8")
            self.calls.append((resumed, text))
            warm = self.svc._warm.is_open()  # the CLI keeps a session only while warm is on (E1RUNTIME1)
            used = (resumed or "s-%d" % next(names)) if warm or resumed else None
            told = self.run_.host._records.wrote
            if used is not None and told(used) is not True:  # E1WIRE2RLFIX: the id is on disk before the CLI starts
                used = None
            self.started.append(used)
            try:
                if self.on_run is not None:
                    self.on_run(text)
                if self.broken and resumed:
                    return 1, b"", None, False
                if used is None:
                    return 0, b"Tamam.", None, False
                with open(self.folder / (used + ".jsonl"), "ab") as record:  # what the CLI leaves on disk
                    record.write(stdin)
                return 0, b"Tamam.", used, False
            finally:
                if used is not None:
                    told(used, True)

        def brain():
            return brain_port.BrainPort(runner, argv, object(), {}, local.Tick().now, 30.0, 100000)
        with mock.patch.object(parity, "ROWS", ()):
            self.run_ = parity.ParityCase.start(self, brain=brain, wall=lambda: LOCAL_NOW, clock=lambda: self.now,
                                                **{"tz": lambda _now: LOCAL_TZ, **parts})
        self.svc = self.run_.svc
        return self.run_

    def rows(self, text, side="local"):
        view = self.run_.remote_view if side == "remote" else self.run_.local_view
        return [r for r in view().rows if r.text == text]

    def shows(self, text, count=1):
        """text stands count times in both windows."""
        for side in ("local", "remote"):
            self.assertTrue(until(lambda: len(self.rows(text, side)) == count), (side, text, count))

    def say(self, words, answer, side="local", count=1):
        """A warm command typed in that side's window; both windows show its answer."""
        if side == "remote":
            from tests.test_face_net_server import req
            sent = wire.encode_command(port.Command("send_text", text=words))
            self.assertEqual(self.run_.ask(req("POST", "/command", sent, self.run_.key))[0], 200)
        else:
            self.run_.service.send({"name": "send_text", "text": words}, port.LOCAL_DEVICE)
        self.shows(answer, count)

    def warm(self, side="local"):
        self.say("sıcak tut", self.OPEN, side)

    def ended(self, count=1):
        self.shows(self.CLOSED, count)
        self.assertFalse(self.svc._warm.is_open())
        self.assertEqual(self.svc._brain.session(), "")

    def topics(self):
        """A second topic, then back to the first; -> its id as the windows get it."""
        from jarvis.talk_focus import Intent, Proposal
        focus = self.svc._focus
        focus.apply(Proposal(Intent.CHAT, topic="Vergi"), ())
        focus.apply(Proposal(Intent.CHAT, topic="Genel"), ())
        self.now += 60

        def ids():
            topics = self.run_.local_view().topics
            return {t["title"]: t["id"] for t in topics["topics"]} if topics else {}
        self.assertTrue(until(lambda: "Vergi" in ids()), ids())
        return ids()

    def steps(self, count=3):
        """count whole worker steps from now on."""
        done, tick = [], self.svc._warm.tick
        with mock.patch.object(self.svc._warm, "tick", lambda job: done.append(job) or tick(job)):
            self.assertTrue(until(lambda: self.svc._wake.set() or len(done) > count))
        return done

    def test_neg_first_turn_in_session_gets_past_turns(self):
        self.built()
        self.send("local", "Bir elma aldım")
        self.warm()
        self.send("remote", "Kaç elma var")
        session, text = self.calls[-1]
        self.assertEqual(session, "")
        self.assertIn("Bir elma aldım", text)
        self.assertIn("Kaç elma var", text)

    def test_open_session_sends_only_new_text(self):
        self.built()
        self.send("local", "Bir elma aldım")
        self.warm()
        self.send("local", "Kaç elma var")
        self.send("remote", "Peki armut")
        self.send("local", "Son olarak ayva")
        self.assertEqual([s for s, _ in self.calls], ["", "", "s-1", "s-1"])
        for text, new, old in ((self.calls[2][1], "Peki armut", ("Bir elma aldım", "Kaç elma var")),
                               (self.calls[3][1], "Son olarak ayva", ("Bir elma aldım", "Kaç elma var", "Peki armut"))):
            self.assertIn(new, text)
            for words in old:
                self.assertNotIn(words, text)

    def test_neg_cold_turns_resend_the_past_and_resume_nothing(self):
        self.built()
        for words in ("Bir elma aldım", "Kaç elma var", "Peki armut"):
            self.send("local", words)
        self.assertEqual([s for s, _ in self.calls], ["", "", ""])
        self.assertIn("Bir elma aldım", self.calls[2][1])
        self.assertIn("Kaç elma var", self.calls[2][1])

    def test_neg_turn_answered_outside_session_is_sent_next(self):
        self.built()
        self.warm()
        self.send("local", "Kaç elma var")
        self.assertEqual(self.send("remote", "saat kaç"), SAAT)  # answered on this PC: the session never saw it
        self.send("local", "Peki armut")
        session, text = self.calls[-1]
        self.assertEqual((session, len(self.calls)), ("s-1", 2))
        self.assertIn("saat kaç", text)
        self.assertIn(SAAT, text)
        self.assertNotIn("Kaç elma var", text)
        self.send("local", "Son olarak ayva")
        self.assertNotIn("saat kaç", self.calls[-1][1])  # sent once

    def test_neg_failed_resume_gets_past_turns(self):
        self.built()
        self.send("local", "Bir elma aldım")
        self.warm()
        self.send("local", "Kaç elma var")
        self.broken = True
        self.assertEqual(self.send("remote", "Peki armut"), "Tamam.")
        (tried, short), (fresh, full) = self.calls[-2:]
        self.assertEqual((tried, fresh), ("s-1", ""))
        self.assertNotIn("Kaç elma var", short)
        for words in ("Bir elma aldım", "Kaç elma var", "Peki armut"):
            self.assertIn(words, full)

    def test_neg_topic_switch_closes_session(self):
        for side in ("local", "remote"):
            with self.subTest(side=side):
                self.built()
                there = self.topics()["Vergi"]
                self.warm()
                self.send("local", "Kaç elma var")
                self.assertEqual(self.svc._brain.session(), "s-1")
                if side == "remote":
                    from tests.test_face_net_server import req
                    sent = wire.encode_command(port.Command("topic_open", topic_id=there))
                    self.assertEqual(self.run_.ask(req("POST", "/command", sent, self.run_.key))[0], 200)
                else:
                    self.run_.service.send({"name": "topic_open", "topic_id": there}, port.LOCAL_DEVICE)
                self.ended()
                self.send("local", "Peki armut")
                self.assertEqual(self.calls[-1][0], "")

    def test_neg_turn_in_another_topic_closes_session(self):
        """The topic moved without a click (the phone, a routed sentence): the next turn starts cold."""
        from jarvis.talk_focus import Intent, Proposal
        self.built()
        self.warm()
        self.send("local", "Kaç elma var")
        self.svc._focus.apply(Proposal(Intent.CHAT, topic="Vergi"), ())
        self.send("local", "Peki armut")
        self.assertEqual(self.calls[-1][0], "")
        self.ended()

    def test_neg_opening_the_current_topic_again_keeps_the_session(self):
        self.built()
        here = self.topics()["Genel"]
        self.warm()
        self.send("local", "Kaç elma var")
        self.run_.service.send({"name": "topic_open", "topic_id": here}, port.LOCAL_DEVICE)
        self.send("local", "Peki armut")
        self.assertEqual(self.calls[-1][0], "s-1")

    def test_warm_on_off_hold_commands(self):
        self.built()
        for n, side in enumerate(("local", "remote"), 1):
            self.say("sıcak tut", self.OPEN, side, n)
            self.assertTrue(until(lambda: self.run_.remote_view().warm == {"on": True, "minutes": 20}))
            self.assertEqual(self.run_.local_view().warm, {"on": True, "minutes": 20})
            self.say("sıcak modu kapat", self.CLOSED, side, n)
            self.assertFalse(self.svc._warm.is_open())
            self.assertTrue(until(lambda: self.run_.remote_view().warm is None))
        self.say("sıcak modu kapat", "Sıcak mod zaten kapalı.")
        self.assertEqual(self.calls, [])

    def test_warm_session_is_shared_by_both_windows_and_the_phone(self):
        self.built()
        self.warm("remote")
        self.send("remote", "Kaç elma var")
        self.send("local", "Peki armut")
        self.svc._inbox.put({"id": "tg.7", "kind": "text", "text": "Son olarak ayva"})
        self.assertEqual(self.reply("in:pc:tg.7"), "Tamam.")
        self.assertEqual([s for s, _ in self.calls], ["", "s-1", "s-1"])

    def test_two_windows_at_once_share_one_session_and_one_close(self):
        """CK10: both sides type at the same time, then both ask to close: one session, no lost text, one end."""
        self.built()
        self.warm()
        self.send("local", "Kaç elma var")
        gate, got, errors = threading.Barrier(2), {}, []

        def both(act):
            def one(side):
                try:
                    gate.wait(20)
                    got[side] = act(side)
                except Exception as exc:  # noqa: BLE001 - reported below
                    errors.append(exc)
            threads = [threading.Thread(target=one, args=(side,)) for side in ("local", "remote")]
            [t.start() for t in threads]
            [t.join(60) for t in threads]
            self.assertEqual(errors, [])
        both(lambda side: self.send(side, "Peki " + side))
        self.assertEqual([s for s, _ in self.calls], ["", "s-1", "s-1"])
        for side in ("local", "remote"):
            self.assertEqual(sum("Peki " + side in text for _, text in self.calls), 1)
        ends, off = [], self.svc._warm.off
        with mock.patch.object(self.svc._warm, "off", lambda: ends.append(off()) or ends[-1]):
            both(lambda side: self.svc._warm_word(NS(action="off", minutes=0)))
        self.assertEqual(sorted(ends), [False, True])
        self.assertEqual(sorted(got.values()), sorted((self.CLOSED, "Sıcak mod zaten kapalı.")))

    def test_neg_with_ping_off_nothing_is_sent_and_it_closes_in_time(self):
        self.assertIs(local_service.PING, False)
        self.built()
        self.warm()
        self.send("local", "Kaç elma var")
        for _ in range(4):
            self.now += 299
            self.steps()
        self.assertTrue(self.svc._warm.is_open())
        self.now += 4
        self.ended()
        self.steps()
        self.assertEqual((len(self.calls), len(self.rows(self.CLOSED))), (1, 1))

    def test_neg_counter_stands_still_while_a_job_runs(self):
        self.built()
        self.warm()
        self.send("local", "Kaç elma var")
        with mock.patch.object(self.svc, "_jobs", NS(jobs=lambda: (NS(state="running"),))):
            for _ in range(4):  # 1600 s in all, over the 1200 s of silence
                self.assertTrue(all(self.steps()[1:]))
                self.now += 400
            self.assertTrue(all(self.steps()[1:]))
            self.assertTrue(self.svc._warm.is_open())
        self.steps()
        self.assertTrue(self.svc._warm.is_open())
        self.now += 201  # the safety cut, 1800 s after his last message, holds for a job too
        self.ended()

    def test_ping_keeps_the_session_and_does_not_move_the_counter(self):
        with mock.patch.object(local_service, "PING", True):
            self.built()
            self.warm()
            self.send("local", "Kaç elma var")
            for n in (2, 3, 4):
                self.now += 271
                self.assertTrue(until(lambda: len(self.calls) == n), self.calls[-1])
                self.assertTrue(until(lambda: not self.svc._pinging))
                self.assertEqual(self.calls[-1], ("s-1", local_service._PING_TEXT))
            self.now += 1201 - 3 * 271
            self.ended()
            self.assertEqual(len(self.calls), 4)

    def test_neg_ping_never_runs_during_a_turn(self):
        with mock.patch.object(local_service, "PING", True):
            self.built()
            self.warm()
            self.send("local", "Kaç elma var")
            started, go, live, most = threading.Event(), threading.Event(), [], []
            self.addCleanup(go.set)

            def on_run(text):
                live.append(text)
                most.append(len(live))
                if "Peki armut" in text:
                    started.set()
                    go.wait(60)
                live.remove(text)
            self.on_run = on_run
            entry = self.run_.service.send({"name": "send_text", "text": "Peki armut"}, port.LOCAL_DEVICE).entry_id
            self.assertTrue(started.wait(30))
            self.now += 280
            self.steps(5)
            self.assertEqual(len(self.calls), 2)
            go.set()
            self.reply(entry)
            self.steps()
            self.assertNotIn(local_service._PING_TEXT, [t for _, t in self.calls])  # the answer moved the due time
            self.now += 271
            self.assertTrue(until(lambda: len(self.calls) == 3))
            self.assertEqual((self.calls[-1][1], max(most)), (local_service._PING_TEXT, 1))

    def test_neg_ping_that_waited_behind_a_turn_is_dropped(self):
        """The mark was queued, then a turn ran first: on the lane it is no longer due."""
        self.built()
        self.warm()
        self.send("local", "Kaç elma var")
        self.svc._ping()
        self.assertEqual((len(self.calls), self.svc._pinging), (1, False))

    def test_neg_ping_is_not_in_the_log(self):
        with mock.patch.object(local_service, "PING", True):
            self.built()
            self.warm()
            self.send("local", "Kaç elma var")
            before = self.run_.host._log.read()
            shown = [r.text for r in self.run_.local_view().rows]
            self.now += 271
            self.assertTrue(until(lambda: len(self.calls) == 2 and not self.svc._pinging))
            self.steps()
            self.assertEqual(self.run_.host._log.read(), before)
            self.assertEqual([r.text for r in self.run_.local_view().rows], shown)
            self.send("local", "Peki armut")
            self.assertNotIn(local_service._PING_TEXT, self.calls[-1][1])

    def test_neg_failed_ping_drops_the_session(self):
        with mock.patch.object(local_service, "PING", True):
            self.built()
            self.warm()
            self.send("local", "Kaç elma var")
            self.broken = True
            self.now += 271
            self.assertTrue(until(lambda: len(self.calls) > 1 and not self.svc._pinging))
            self.assertEqual(self.svc._brain.session(), "")
            self.broken = False
            self.send("local", "Peki armut")
            self.assertEqual(self.calls[-1][0], "")
            self.assertIn("Kaç elma var", self.calls[-1][1])

    def phone_lines(self):
        return [e["text"] for e in self.run_.host._log.read() if e["key"].startswith("reply:warmoff-")]

    def test_closing_line_goes_to_the_phone_once(self):
        self.built()
        self.run_.host._tg = {"client": NS()}
        self.addCleanup(setattr, self.run_.host, "_tg", None)
        self.warm()
        self.now += 1201
        self.ended()
        self.assertTrue(until(lambda: self.phone_lines() == [self.CLOSED]))
        self.steps()
        self.assertEqual(self.phone_lines(), [self.CLOSED])
        self.say("sıcak tut", self.OPEN, count=2)
        self.say("sıcak modu kapat", self.CLOSED, count=2)
        self.assertEqual(self.phone_lines(), [self.CLOSED] * 2)

    def test_neg_no_phone_line_without_a_phone(self):
        self.built()
        self.warm()
        self.now += 1201
        self.ended()
        self.steps()
        self.assertEqual(self.phone_lines(), [])

    def test_neg_phone_line_that_was_not_written_is_an_error(self):
        self.built()
        host = self.run_.host
        host._tg = {"client": NS()}
        self.addCleanup(setattr, host, "_tg", None)
        with mock.patch.object(host._log, "append", lambda _key, _record: "failed"):
            with self.assertRaises(RuntimeError):
                host._warm_line(self.CLOSED)
            self.warm()
            self.now += 1201
            self.ended()  # the window still says it
        self.assertEqual(self.phone_lines(), [])

    def records(self):
        return sorted(path.name for path in self.folder.iterdir())

    def test_each_way_to_close_removes_the_record(self):
        """E1WIRE2RL: his words, another topic, silence, the safety time, a failed turn and the end of the service."""
        only = ["foreign.jsonl"]

        def local(**fields):
            self.run_.service.send(fields, port.LOCAL_DEVICE)

        def word():
            local(name="send_text", text="soğuyabilirsin")

        def topic():
            local(name="topic_open", topic_id=there)

        def silence():
            self.now += 1201

        def safety():
            with mock.patch.object(self.svc, "_jobs", NS(jobs=lambda: (NS(state="running"),))):
                for _ in range(4):
                    self.steps(1)
                    self.now += 400
                self.steps(1)
                self.assertTrue(self.svc._warm.is_open())  # the job keeps the silence count still
                self.now += 201
                self.ended()

        def failed():
            self.on_run = mock.Mock(side_effect=OSError("no brain"))
            local(name="send_text", text="Kaç elma var")

        def end():
            self.assertEqual(self.run_.host.stop(5.0), "stopped")
        for side, close in (("local", word), ("remote", silence), ("local", safety), ("remote", topic),
                            ("local", failed), ("remote", end)):
            with self.subTest(close=close.__name__):
                self.built()
                (self.folder / only[0]).write_text("başka oturum", encoding="utf-8")
                there, kept = self.topics()["Vergi"], self.run_.host._records
                owed = Path(kept._file)

                def empty():  # under its lock: on Windows an open reader makes the host's replace of the list fail
                    with kept._lock:
                        return owed.read_bytes() == b""
                self.warm(side)
                self.send(side, "Bir elma aldım")
                self.assertEqual(self.records(), only + ["s-1.jsonl"])
                close()
                if close not in (failed, end):
                    self.ended()
                self.assertTrue(until(lambda: self.records() == only), self.records())
                self.assertTrue(until(empty))

    def test_neg_a_turn_that_outlives_the_service_leaves_no_record(self):
        self.built()
        self.warm()
        entered, gate = threading.Event(), threading.Event()
        self.addCleanup(gate.set)

        def on_run(_text):  # the first CLI of a warm session: its record is on disk, it has said nothing yet
            (self.folder / "s-1.jsonl").write_text("Bir elma aldım", encoding="utf-8")
            entered.set()
            gate.wait(30)
        self.on_run = on_run
        self.run_.service.send({"name": "send_text", "text": "Bir elma aldım"}, port.LOCAL_DEVICE)
        self.assertTrue(entered.wait(5))
        owed, said = Path(self.run_.host._records._file), []
        self.assertEqual(owed.read_bytes(), ("s-1\t%s\n" % self.folder).encode("utf-8"))  # F1: before the CLI started
        self.run_.host.stop(0.2)
        self.assertFalse(self.svc._warm.is_open())
        self.assertEqual(self.records(), ["s-1.jsonl"])  # a CLI that still runs keeps its file
        self.assertEqual(owed.read_bytes(), ("s-1\t%s\n" % self.folder).encode("utf-8"))
        # the process ended here and took the CLI with it: the next start finds the id and removes the record
        service_host._Records(owed.parent, lambda _one: None, said.append).clear()
        self.assertEqual((self.records(), owed.read_bytes(), said), ([], b"", []))

    def test_neg_a_restart_leaves_no_warm_record(self):
        """HOSTPACK4: a clean restart and one after a cut, on one root; neither window hears of the closed session."""
        from tests import test_face_host_parity as parity
        for cut in (False, True):
            with self.subTest(cut=cut):
                root = parity.make_root(self)
                with mock.patch.object(parity, "make_root", lambda _case: root):
                    self.built()
                    self.warm()
                    self.send("local", "Bir elma aldım")
                    folder, owed = self.folder, Path(self.run_.host._records._file)
                    self.assertEqual(self.records(), ["s-1.jsonl"])
                    listed, record = owed.read_bytes(), (folder / "s-1.jsonl").read_bytes()
                    self.assertEqual(listed, ("s-1\t%s\n" % folder).encode("utf-8"))
                    self.assertEqual(self.run_.host.stop(5.0), "stopped")
                    self.assertEqual((self.records(), owed.read_bytes()), ([], b""))
                    if cut:  # what a process that was killed leaves: no stop ran
                        owed.write_bytes(listed)
                        (folder / "s-1.jsonl").write_bytes(record)
                    self.built(record_place=lambda _root, one: folder / (one + ".jsonl"))
                self.assertEqual((sorted(os.listdir(folder)), owed.read_bytes()), ([], b""))
                self.assertFalse(self.svc._warm.is_open())
                self.send("remote", "Kaç elma var")
                self.assertEqual(self.calls[-1][0], "")  # a cold turn: nothing is resumed after the restart
                self.assertEqual(os.listdir(folder), [])
                self.shows(self.CLOSED, 0)

    def test_neg_a_failed_resume_leaves_only_the_new_record(self):
        self.built()
        self.warm()
        self.send("local", "Bir elma aldım")
        self.broken = True
        self.send("remote", "Kaç elma var")
        self.assertTrue(until(lambda: self.records() == ["s-2.jsonl"]), self.records())

    def test_neg_two_windows_that_close_at_once_leave_no_record(self):
        """CK10: the Predator window and the Nitro window end the session at the same moment."""
        from tests.test_face_net_server import req
        self.built()
        self.warm()
        self.send("remote", "Bir elma aldım")
        gate = threading.Barrier(2)
        sent = wire.encode_command(port.Command("send_text", text="soğuyabilirsin"))

        def far():
            gate.wait(5)
            self.run_.ask(req("POST", "/command", sent, self.run_.key))
        thread = threading.Thread(target=far)
        thread.start()
        gate.wait(5)
        self.run_.service.send({"name": "send_text", "text": "soğuyabilirsin"}, port.LOCAL_DEVICE)
        thread.join(10)
        self.ended()
        self.assertTrue(until(lambda: self.records() == []), self.records())

    def test_neg_a_local_answer_starts_the_silence_count(self):
        """F6: an answer that never reached the brain is an answer."""
        self.built()
        self.warm()
        self.now += 1000
        self.send("remote", "saat kaç")
        self.now += 1000
        self.steps()
        self.assertTrue(self.svc._warm.is_open())
        self.now += 201
        self.ended()


class WarmRecordsTest(unittest.TestCase):
    """E1WIRE2RL: what removes the CLI's record of an ended warm session, in temp folders only.

    E1WIRE2RLFIX: an id is owed on disk before its CLI starts (wrote(id)) and may go once that CLI ended
    (wrote(id, True)); ran() is one whole run."""

    STUCK, GONE = "sıcak oturum: bir kayıt silinemedi, yeniden denenecek", "sıcak oturum: silinecek kayıt yerinde yoktu"
    BIG, LATER = "sıcak oturum: kayıt listesi çok büyük, sıcak tut kapalı", "sıcak oturum: kayıt listesi güncellenemedi"
    NOWHERE = "sıcak oturum: kayıt yeri bilinmiyor, bu tur sıcak tutulmadı"
    UNSAVED = "sıcak oturum: kayıt listesi yazılamadı, bu tur sıcak tutulmadı"

    def setUp(self):
        self.tmp = tmp = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))
        self.state, self.folder, self.said = tmp / "state", tmp / "projects" / "records", []
        self.state.mkdir()
        self.folder.mkdir(parents=True)
        self.list = self.state / "warm_records.txt"

    def made(self, place=None):
        return service_host._Records(self.state, place or (lambda one: self.folder / (one + ".jsonl")), self.said.append)

    def record(self, one, folder=None):
        path = (folder or self.folder) / (one + ".jsonl")
        path.write_text("sohbet", encoding="utf-8")
        return path

    def ran(self, records, *ids):
        for one in ids:
            self.assertIs(records.wrote(one), True)
            self.assertIs(records.wrote(one, True), True)

    def line(self, one, folder=None):
        return one.encode("ascii") + b"\t" + str(folder or self.folder).encode("utf-8") + b"\n"

    def test_neg_a_foreign_record_is_never_removed(self):
        mine = self.record("s-1")
        others = [self.record(one) for one in ("s-10", "s-1.bak", "s-2", "S-3")] + [self.folder / "s-1"]
        others[-1].write_text("başka", encoding="utf-8")
        asked = []

        def place(one):
            asked.append(one)
            return self.folder / (one + ".jsonl")
        records = self.made(place)
        self.ran(records, "s-1")
        with mock.patch.object(Path, "iterdir", side_effect=AssertionError), \
                mock.patch.object(Path, "glob", side_effect=AssertionError), \
                mock.patch.object(os, "listdir", side_effect=AssertionError), \
                mock.patch.object(os, "scandir", side_effect=AssertionError):  # no other record is even listed
            records.clear()
        self.assertEqual((asked, self.said), (["s-1"], []))
        self.assertFalse(mine.exists())
        self.assertTrue(all(path.exists() for path in others))

    def test_neg_a_place_of_another_name_is_left_alone(self):
        other, away = self.record("s-2"), self.tmp / "else"
        places = (lambda _one: other, lambda _one: None, mock.Mock(side_effect=OSError("no")),
                  lambda one: away / (one + ".jsonl"), lambda one: Path("projects", "x", one + ".jsonl"))
        for number, place in enumerate(places):
            with self.subTest("no warm session starts", place=number):  # E1WIRE2RLFIX: the id has no known folder
                self.said.clear()
                records = self.made(place)
                self.assertIs(records.wrote("s-1"), False)
                records.clear()
                self.assertEqual((self.said, records._owed), ([] if number == 2 else [self.NOWHERE], {}))
                self.assertFalse(self.list.exists())
        for number, place in enumerate(places[:3]):
            with self.subTest("an id an older list holds without a folder", place=number):
                self.said.clear()
                self.list.write_bytes(b"s-1\n")
                records = self.made(place)
                records.clear()
                self.assertEqual((self.said, list(records._owed)), ([self.STUCK], ["s-1"]))
        self.assertTrue(other.exists())

    def test_neg_a_link_in_place_of_the_record_is_left_alone(self):
        import _winapi
        far = self.folder.parent / "far"
        far.mkdir()
        target, link = self.record("s-1", far), self.folder.parent / "link"
        _winapi.CreateJunction(str(far), str(link))  # the record folder itself is a link to another place
        records = self.made(lambda one: link / (one + ".jsonl"))
        self.ran(records, "s-1")
        records.clear()
        self.assertTrue(target.exists())
        self.made().clear()  # the next start reads the folder from the list: still a link
        self.assertTrue(target.exists())
        _winapi.CreateJunction(str(far), str(self.folder / "s-3.jsonl"))  # a link with the record's own name
        records = self.made()
        self.ran(records, "s-3")
        records.clear()
        self.assertTrue((self.folder / "s-3.jsonl").is_junction())
        self.assertTrue(target.exists())
        plain, real = self.record("s-2"), Path.is_symlink
        self.ran(records, "s-2")
        with mock.patch.object(Path, "is_symlink", lambda path: path.name == "s-2.jsonl" or real(path)):
            records.clear()  # a file link: making a real one needs a right this PC's user may lack
        self.assertTrue(plain.exists())
        self.assertEqual(list(records._owed), ["s-1", "s-3", "s-2"])

    def test_neg_a_folder_in_place_of_the_record_is_left_alone(self):
        (self.folder / "s-1.jsonl").mkdir()
        records = self.made()
        self.ran(records, "s-1")
        with mock.patch.object(Path, "unlink", side_effect=AssertionError) as unlink:
            records.clear()
        unlink.assert_not_called()
        self.assertEqual((self.said, list(records._owed)), ([self.STUCK], ["s-1"]))

    def test_a_record_that_could_not_be_removed_is_tried_again(self):
        path, records = self.record("s-1"), self.made()
        self.ran(records, "s-1")
        with open(path, "rb"):  # another program holds it open
            records.clear()
            records.clear()
            self.assertTrue(path.exists())
            self.assertEqual(self.said, [self.STUCK])  # one line, without its path or text
            self.assertEqual(self.list.read_bytes(), self.line("s-1"))
            self.made().clear()  # the next start: still held
            self.assertTrue(path.exists())
        with self.subTest("the next close"):
            records.clear()
            self.assertFalse(path.exists())
            self.assertEqual(self.list.read_bytes(), b"")
        with self.subTest("the next start"):
            self.record("s-2")
            records.wrote("s-2")  # and the service dies here
            self.made().clear()
            self.assertEqual((list(self.folder.iterdir()), self.list.read_bytes()), ([], b""))

    def test_neg_an_id_is_on_disk_before_its_cli_starts_and_stays_while_it_runs(self):
        """CDX-E1WIRE2RLR2 F1: the service may die at any point of the first warm turn; the id is known all the same."""
        records, real, synced = self.made(), os.fsync, []
        with mock.patch.object(os, "fsync", lambda number: synced.append(number) or real(number)):
            self.assertIs(records.wrote("s-1"), True)  # before any CLI: nothing of the session exists yet
        self.assertEqual((len(synced), self.list.read_bytes(), self.said), (1, self.line("s-1"), []))
        path = self.record("s-1")  # the CLI runs and writes its record
        records.clear()  # a close while it runs (the stop that gave up waiting): the id stays owed
        records.clear(lambda: "")
        self.assertEqual((path.exists(), self.list.read_bytes(), self.said), (True, self.line("s-1"), []))
        with self.subTest("the process ended there: the next start removes it"):
            self.made().clear()
            self.assertEqual((path.exists(), self.list.read_bytes()), (False, b""))
        with self.subTest("the CLI ended: the next close removes it"):
            path, records = self.record("s-4"), self.made()
            self.assertIs(records.wrote("s-4"), True)
            self.assertIs(records.wrote("s-4"), True)  # a resumed turn of the same session: no second line
            self.assertEqual(self.list.read_bytes(), self.line("s-4"))
            records.wrote("s-4", True)
            records.clear()
            self.assertEqual((path.exists(), self.list.read_bytes(), self.said), (False, b"", []))

    def test_neg_an_id_that_could_not_be_saved_starts_no_warm_session(self):
        """CDX-E1WIRE2RLR2 F1: no id leaves the list in memory only; a failed save is tried again."""
        records = self.made()
        with mock.patch.object(service_host.local_service, "write_synced", side_effect=OSError("full")):
            self.assertIs(records.wrote("s-1"), False)
            self.assertEqual((self.said, records._owed, self.list.exists()), ([self.UNSAVED], {}, False))
        self.said.clear()
        self.ran(records, "s-1")
        path, other = self.record("s-1"), self.record("s-9")
        with mock.patch.object(service_host.local_service, "write_synced", side_effect=OSError("full")):
            self.assertIs(records.wrote("s-9", True), True)  # an id only the CLI named: owed, the save failed
            self.assertEqual((self.said, list(records._owed)), ([self.LATER], ["s-1", "s-9"]))
            self.assertIs(records.wrote("s-5"), False)  # the list on disk lacks an id: no new session meanwhile
            records.clear()  # the records go, the list could not follow
            self.assertEqual((path.exists(), other.exists(), self.list.read_bytes()), (False, False, self.line("s-1")))
        self.said.clear()
        records.clear()  # nothing owed any more, yet the list on disk is behind: saved now
        self.assertEqual((self.list.read_bytes(), self.said), (b"", []))

    def test_neg_an_id_only_the_cli_named_is_owed_with_todays_folder(self):
        records, other = self.made(), self.record("s-9")
        self.assertIs(records.wrote("s-9", True), True)
        self.assertEqual(self.list.read_bytes(), self.line("s-9"))
        for odd in ("", "../s-9", "a" * 65, "s 9"):
            records.wrote(odd, True)
        self.assertEqual(self.list.read_bytes(), self.line("s-9"))
        self.made().clear()
        self.assertEqual((other.exists(), self.list.read_bytes(), self.said), (False, b"", []))

    def test_neg_a_record_is_removed_from_the_folder_it_was_started_with(self):
        """CDX-E1WIRE2RLR2 F6: the record folder may change between two starts; the id keeps its own."""
        moved = self.folder.parent / "moved"
        moved.mkdir()
        old, new = self.record("s-1"), self.record("s-1", moved)
        self.made().wrote("s-1")  # started with self.folder, and the service ends
        self.assertEqual(self.list.read_bytes(), self.line("s-1"))
        self.made(lambda one: moved / (one + ".jsonl")).clear()  # the next start keeps records elsewhere
        self.assertEqual((old.exists(), new.exists(), self.list.read_bytes(), self.said), (False, True, b"", []))

    def test_neg_a_folder_the_list_names_is_used_only_when_it_is_a_record_folder(self):
        away = self.tmp / "else"
        away.mkdir()
        nested = self.folder / "deep"
        nested.mkdir()
        others = [self.record("s-1", away), self.record("s-2", self.tmp), self.record("s-3", nested)]
        self.list.write_bytes(self.line("s-1", away) + self.line("s-2", "..") + self.line("s-3", nested)
                              + b"s-4\t" + str(self.folder).encode("utf-8") + b"\x00\n" + b"s-5\t\xff\xfe\n")
        asked = []
        records = self.made(lambda one: asked.append(one) or self.folder / (one + ".jsonl"))
        records.clear()  # each falls back to where records go today, where none of them lies
        self.assertEqual(asked, ["s-1", "s-2", "s-3", "s-4", "s-5"])
        self.assertTrue(all(path.exists() for path in others))
        self.assertEqual(self.said, [self.GONE])

    def test_neg_the_session_warm_still_holds_keeps_its_record(self):
        old, held, records = self.record("s-1"), self.record("s-2"), self.made()
        self.ran(records, "s-1", "s-2", "s-2")
        self.assertEqual(self.list.read_bytes(), self.line("s-1") + self.line("s-2"))
        records.clear(lambda: None)  # a warm turn runs: its end calls again
        self.assertTrue(old.exists() and held.exists())
        records.clear(lambda: "s-2")
        self.assertEqual((old.exists(), held.exists(), self.said), (False, True, []))
        with mock.patch.object(records, "_save", side_effect=AssertionError):  # nothing to do: nothing is written
            records.clear(lambda: "s-2")
        self.assertEqual(self.said, [])

    def test_neg_a_record_that_is_not_there_is_told_and_let_go(self):
        records = self.made()
        self.ran(records, "s-1")
        records.clear()
        self.assertEqual((self.said, records._owed, self.list.read_bytes()), ([self.GONE], {}, b""))

    def test_neg_odd_lines_of_the_owed_list_are_no_ids(self):
        good = self.record("s-1")
        self.list.write_bytes(b"\n../s-1\nC:s-1\n" + b"a" * 65 + b"\n\xff\xfe\ns-\xc4\xb1\n---\ns 1\ns-1\r\ns-1\n")
        asked = []
        records = self.made(lambda one: asked.append(one) or self.folder / (one + ".jsonl"))
        records.clear()
        self.assertEqual((asked, good.exists()), (["s-1"], False))

    def test_neg_a_huge_owed_list_is_never_written_over(self):
        """CDX-E1WIRE2RLR2 F5: above the cap the ids past it are unknown, so the list stays as it is and warm is off."""
        cap = service_host._Records.CAP
        whole = b"s-1\n" + b"\n" * cap + b"s-7\n"
        self.list.write_bytes(whole)
        known, records = self.record("s-1"), self.made()
        read, real = [], open

        def opened(*args):
            handle = real(*args)
            read.append(mock.Mock(wraps=handle, __enter__=lambda one: one, __exit__=lambda *_: handle.close()))
            return read[-1]
        with mock.patch("builtins.open", opened):
            records.clear()
        read[0].read.assert_called_once_with(cap + 1)  # CK09: never more than the cap and one byte
        self.assertIs(records.wrote("s-2"), False)
        self.assertIs(records.wrote("s-3"), False)
        named = self.record("s-9")
        records.wrote("s-9", True)
        records.clear()  # one line; what was read or named is still removed
        self.assertEqual((self.said, known.exists(), named.exists()), ([self.BIG], False, False))
        self.assertEqual(self.list.read_bytes(), whole)
        self.assertFalse(self.list.with_suffix(".new").exists())

    def test_neg_a_long_owed_list_under_its_cap_is_read_whole(self):
        """CDX-E1WIRE2RLR2 F5: an id past the old 64 KB mark is read, and so removed, like any other."""
        self.list.write_bytes(b"\n" * 70000 + b"s-1\n" + b"\n" * (service_host._Records.CAP - 70004))
        path, records = self.record("s-1"), self.made()
        records.clear()
        self.assertEqual((path.exists(), self.list.read_bytes(), self.said), (False, b"", []))
        self.assertIs(records.wrote("s-2"), True)

    def test_neg_an_unreadable_list_is_not_written_over(self):
        path, records = self.record("s-1"), self.made()
        self.list.write_bytes(b"s-7\n")
        with mock.patch("builtins.open", side_effect=PermissionError("held")):
            self.assertIs(records.wrote("s-1"), False)  # E1WIRE2RLFIX: no id on disk, no warm session
            self.assertIs(records.wrote("s-1"), False)
            self.assertEqual(self.said, ["sıcak oturum: kayıt listesi okunamadı, sıcak tut kapalı"])
            records.clear()
        self.assertTrue(path.exists())  # never started warm: not a record of ours
        self.assertIn("sıcak oturum: kayıt listesi okunamadı", self.said)
        self.assertEqual(self.list.read_bytes(), b"s-7\n")
        self.record("s-7")
        records.clear()
        self.assertEqual(([one.name for one in self.folder.iterdir()], self.list.read_bytes()), (["s-1.jsonl"], b""))

    def test_neg_a_broken_close_never_raises(self):
        records = self.made()
        self.ran(records, "s-1")
        records.clear(mock.Mock(side_effect=RuntimeError("boom")))
        self.assertEqual((self.said, list(records._owed)), ([self.LATER], ["s-1"]))

    def test_neg_a_turn_and_a_close_at_once_lose_no_id(self):
        records, gate = self.made(), threading.Barrier(3)

        def turns(name):
            gate.wait(5)
            for number in range(15):
                one = "%s-%d" % (name, number)
                if records.wrote(one):
                    self.record(one)  # the record exists only while its id is owed and its CLI runs
                    seen.append(one in records._owed and one in records._live)
                    records.wrote(one, True)
        seen, threads = [], [threading.Thread(target=turns, args=(name,)) for name in ("a", "b")]
        for thread in threads:
            thread.start()
        gate.wait(5)
        while any(thread.is_alive() for thread in threads):
            records.clear()
        records.clear()
        self.assertEqual((list(self.folder.iterdir()), self.list.read_bytes(), self.said), ([], b"", []))
        self.assertEqual(seen, [True] * 30)  # every session started, and its id was owed while its CLI ran

    def test_the_default_place_is_the_folder_of_the_brains_own_config(self):
        config = object()
        with mock.patch.object(service_host.brain_runtime, "production_config", return_value=config) as made, \
                mock.patch.object(service_host.brain_runtime, "record_path", return_value="there") as path:
            self.assertEqual(service_host.default_parts()["record_place"](self.state, "s-1"), "there")
        made.assert_called_once_with({}, self.state)
        path.assert_called_once_with(config, "s-1")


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
        # the dictation ends a job of its own, here the day before: on the real date it would drop the fixture's day
        self.enterContext(mock.patch.object(run.host._jobs, "_clock", lambda: LOCAL_NOW - 86400))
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


# -- AC2WIRE1: Başlat -> intake child -> plan card -> approve child -> queue -> work run ---------------------------------

ITEM = "a1b2c3d4e5f60718"
RUN = f"item-{ITEM}"
HASH = "5" * 64
START_NOW = 1_800_000_000


class OwnedChild:
    """An owned child process: over at once, or alive until it is closed."""

    def __init__(self, live=False):
        self.live, self.closed = live, threading.Event()

    def alive(self):
        return self.live and not self.closed.is_set()

    def close(self):
        self.closed.set()


class IntakeLaunch:
    """Starts nothing: writes the report the intake child would write. change(mode, facts) may alter it; live: it never ends."""

    def __init__(self, change=lambda mode, facts: facts, live=False):
        self.change, self.live, self.calls, self.children = change, live, [], []
        self.turns, self.texts, self.contract = [], [], "PLAN METNİ"  # AC7WIRE1: the dialog's turns, the card texts asked for, the answer

    def __call__(self, argv):
        args = dict(zip(argv[4::2], argv[5::2]))
        if argv[3] == job_sources.DIALOG_CODE:
            if "--text-of" not in args:
                self.turns.append(args)  # it answers nothing: the dialog ends and says so
                return OwnedChild()
            self.texts.append(args)
            text = {"end": "text", "run": args["--text-of"], "plan_hash": args["--plan-hash"], "text": self.contract}
            text = text if type(self.contract) is str else self.contract
            Path(args["--report"]).write_text(json.dumps(text), encoding="utf-8")
            return OwnedChild()
        self.calls.append(args)
        if args["--mode"] in ("intake", "show"):
            facts = {"end": "awaiting_approval", "run": "item-" + args["--item"], "plan_hash": HASH, "plan_size": "small"}
        elif args["--mode"] == "check":
            facts = {"end": "approved", "run": args["--run"], "plan_hash": args["--plan-hash"]}
        elif args["--mode"] == "reject":
            facts = {"end": "rejected", "run": args["--run"], "plan_hash": args["--plan-hash"]}
        else:
            facts = {"end": "building", "run": args["--run"], "plan_hash": args["--plan-hash"], "session": "s1"}
        facts = self.change(args["--mode"], facts)
        if facts is not None:
            Path(args["--report"]).write_text(json.dumps(facts), encoding="utf-8")
        self.children.append(OwnedChild(self.live))
        return self.children[-1]


class WorkLaunch:
    """The runner's launch: a run's child stays alive until it is closed, the sweep at start is over at once and says so."""

    def __init__(self):
        self.calls, self.children = [], []

    def __call__(self, argv, *_a, **_k):
        self.calls.append(argv)
        sweep = argv[argv.index("--mode") + 1] == "recover"  # WorkRuns.recover() waits for this child inside host.start()
        if sweep:
            Path(argv[argv.index("--report") + 1]).write_text(json.dumps({"end": "done", "runs": []}), encoding="utf-8")
        cut = argv[argv.index("--mode") + 1] == "cut"  # VZPACK1: WorkRuns.cut_runs() waits for this child too
        if cut:
            Path(argv[argv.index("--report") + 1]).write_text(json.dumps({"end": "done", "runs": [], "cut": []}), encoding="utf-8")
        self.children.append(OwnedChild(live=not sweep and not cut))
        return self.children[-1]


class NoStart(WorkLaunch):
    """AC2USE1: the first run cannot get a process, every later one can."""

    def __init__(self):
        super().__init__()
        self.failed = []

    def __call__(self, argv, *a, **k):
        if "run" in argv and not self.failed:
            self.failed.append(argv)
            raise OSError("no process")
        return super().__call__(argv, *a, **k)


def card_pieces(path):
    return talk_card_store.open_store(path), talk_card, talk_card_source.check_tap


def room():
    return service_host.n6_sensors.Reading(free_ram_gb=64.0, commit_pct=10.0, free_disk_gb=500.0)


def known_usage(case, pct=10):
    """The quota reading is known and low. Without this the service root of a test has no reading at all."""
    patch = mock.patch.object(service_host.work_usage, "read_usage",
                              side_effect=lambda *_p, now: (Reading(
                                  pct, now, "ledger+status", datetime.fromtimestamp(now - 3600, timezone.utc).isoformat()),))
    patch.start()
    case.addCleanup(patch.stop)


def start_parts(intake, work):
    """The host parts that let Başlat work with fake children and the real cards, queue and runner.
    "ledger" says "there" and makes no file: these tests count fake children; the real birth is in test_ledger_birth."""
    return {"cards": card_pieces, "ledger": lambda _root: ("there", ()),
            "starts": lambda *args: service_host._work_starts(*args, spawn=intake, sense=room, every=0.01),
            "work": lambda jobs, root, state, boot: job_sources.WorkRuns(
                jobs, root, state, boot, launch=work, available=lambda: True, poll=60, redact=talk_redact.redact)}


def put_brief(root, item_id=ITEM, text=None):
    """text None: a real finished brief whose project folder does not exist yet (VZPACK1: a start needs that)."""
    folder = Path(root) / "talk" / "state" / "work_briefs"
    folder.mkdir(parents=True, exist_ok=True)
    if text is None:
        text = json.dumps({"goal": "tarif saklamak", "users": "ben", "platform": "Windows",
                           "target_location": str(Path(root) / "tarif-defteri"), **REST}, ensure_ascii=False)
    (folder / f"{item_id}.json").write_text(text, encoding="utf-8")


class Runner:
    """A runner whose places are free until the test fills them."""

    def __init__(self, live=0, answer="work_run-1"):
        self.live, self.answer, self.started, self.titles = live, answer, [], []

    def start(self, run_id, shown=None):
        self.started.append(run_id)
        self.titles.append(shown)
        return self.answer

    def live_count(self):
        return self.live


class StartCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.said, self.rows, self.changes, self.showing = [], [], [], True
        self.ticks = [0.0]
        (self.folder / "work_briefs").mkdir()
        for n in range(5):
            (self.folder / "work_briefs" / f"{n:016x}.json").write_text("{}", encoding="utf-8")
        (self.folder / "work_briefs" / f"{ITEM}.json").write_text("{}", encoding="utf-8")

    def show(self, row):
        self.rows.append(row)
        return self.showing

    def clock(self):
        self.ticks[0] += 0.01
        return self.ticks[0]

    def make(self, runs=None, intake=None, **kw):
        self.runs = Runner() if runs is None else runs
        self.intake = IntakeLaunch() if intake is None else intake
        options = {"wall": lambda: START_NOW, "clock": self.clock, "redact": talk_redact.redact, "spawn": self.intake,
                   "sense": room, "every": 0.01, **kw}
        usage = (self.folder / "status.json", self.folder / "slices.jsonl")
        made = service_host.WorkStarts(self.runs, self.folder, self.folder / "work.db", "0123456789abcdef", usage,
                                       cards=card_pieces(self.folder / "plan_cards.jsonl"), **options)
        self.addCleanup(made.close)
        made.bind(self.said.append, self.show, lambda: self.changes.append(1), lambda item_id: "Tarif defteri")
        return made

    def refused(self, got, reason):
        self.assertIsInstance(got, job_sources.Refused)
        self.assertEqual(got.reason, reason)

    def card(self, starts, item_id=ITEM):
        """The id of the open plan card after Başlat."""
        before = len(self.rows)
        self.assertIsNone(starts.start(item_id, "Tarif defteri"))
        self.assertTrue(until(lambda: len(self.rows) > before), self.said)
        return self.rows[-1]["card_id"]

    def approved(self, starts, item_id=ITEM):
        self.assertIsNone(starts.tap(self.card(starts, item_id), "approve"))
        self.assertTrue(until(lambda: self.runs.started or starts.waiting() or self.said), "nothing happened")


NO_BRIEF = "f" * 16
READBACK = ("Özet", "7" * 64)


class DialogBox:
    """A row's dialog without its child: answers one queued result per turn and records what it was asked."""

    def __init__(self, *results, shown=True):
        self.results, self.shows, self.texts, self.shown_hashes = list(results), shown, [], []
        self.gate = threading.Event()
        self.gate.set()

    def turn(self, name, text, turn):
        self.texts.append((text, turn))
        self.gate.wait(20)
        got = self.results.pop(0)
        return got() if callable(got) else got

    def shown(self, name, brief_hash):
        self.shown_hashes.append(brief_hash)
        return self.shows


def brief_of(values):
    return clarify.brief_hash(clarify.fill_brief(clarify.ProjectBrief(), values))


def said_by_dialog(reply, brief_hash=None):
    return contract_dialog.Answer(reply, (), brief_hash)


class StartDialogTest(StartCase):
    """AC7WIRE1: each guard of the dialog of a row without a brief. tests/test_start_chain.py has the whole way."""

    def open(self, *results, say=None, **kw):
        """(starts, box) after "Başlat" on a row without a brief; the window shows every text unless say says otherwise."""
        box = kw.pop("box", None) or DialogBox(*results)
        self.brief = self.folder / "work_briefs" / f"{NO_BRIEF}.json"
        patched = mock.patch.object(job_sources, "row_dialog", return_value=box if kw.pop("has_box", True) else None)
        patched.start()
        self.addCleanup(patched.stop)
        starts = self.make(**kw)
        self.work = "Tarif defteri"
        starts.bind(say or self.keep, self.show, lambda: None, lambda item_id: self.work if item_id == NO_BRIEF else None)
        self.assertIsNone(starts.start(NO_BRIEF, "Tarif defteri"))
        return starts, box

    def keep(self, text):
        self.said.append(text)
        return True

    def asked(self, starts, stage):
        self.assertTrue(until(lambda: starts._talk is not None and starts._talk.stage == stage), self.said)

    def ended(self, starts, why):
        """The dialog is over with this reason, the row is free and nothing else ran."""
        self.assertTrue(until(lambda: starts._talk is None and NO_BRIEF not in starts._busy), self.said)
        want = [f"“Tarif defteri” başlatılamadı: {why}."] if why else []
        self.assertTrue(until(lambda: [t for t in self.said if "başlatılamadı" in t] == want), self.said)
        self.assertEqual((self.rows, self.brief.exists()), ([], False))

    def say(self, starts, text, word=False, screen=lambda text: True):
        return starts.answer(text, word, screen)

    # -- the press -------------------------------------------------------------------------------------------------

    def test_neg_a_thing_that_is_no_file_at_the_place_of_the_brief_is_refused(self):
        starts = self.make()
        (self.folder / "work_briefs" / f"{NO_BRIEF}.json").mkdir()
        with mock.patch.object(job_sources, "row_dialog") as made:
            self.refused(starts.start(NO_BRIEF, "İş"), "no_brief")
            with mock.patch.object(Path, "is_symlink", return_value=True):  # a link that leads nowhere
                self.refused(starts.start("e" * 16, "İş"), "no_brief")
            with mock.patch.object(Path, "is_file", side_effect=OSError("no")):
                self.refused(starts.start("e" * 16, "İş"), "no_brief")
        self.assertEqual((made.call_count, starts._talk, starts._busy), (0, None, set()))

    def test_neg_a_second_dialog_is_refused_while_one_is_open(self):
        starts, _box = self.open(said_by_dialog("Hangi platform?"))
        self.asked(starts, "questions")
        self.refused(starts.start("e" * 16, "Başka iş"), "dialog")
        self.assertNotIn("e" * 16, starts._busy)
        self.assertEqual(starts._talk.stage, "questions")

    def test_neg_a_dialog_without_a_thread_leaves_the_row_free(self):
        starts = self.make()
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("no")):
            self.refused(starts.start(NO_BRIEF, "İş"), "not_available")
        self.assertEqual((starts._talk, starts._busy), (None, set()))

    # -- the answers -----------------------------------------------------------------------------------------------

    def test_neg_an_answer_of_another_type_is_not_taken(self):
        starts, _box = self.open(said_by_dialog("Hangi platform?"))
        self.asked(starts, "questions")
        each(self, (None, 3, b"evet", [], {}), lambda value: self.assertIsNone(self.say(starts, value)))
        self.assertIsNone(starts.answer("Windows", False, None))
        self.assertEqual(starts._talk.stage, "questions")

    def test_neg_without_a_dialog_or_after_the_end_no_answer_is_taken(self):
        self.assertIsNone(self.say(self.make(), "evet"))
        starts, _box = self.open(said_by_dialog("Hangi platform?"))
        self.asked(starts, "questions")
        starts._closed = True
        self.assertIsNone(self.say(starts, "Windows"))
        starts._closed = False

    def test_neg_only_a_yes_a_no_or_a_cancel_is_taken_before_the_router(self):
        starts, _box = self.open(said_by_dialog("Hangi platform?"))
        self.asked(starts, "questions")
        self.assertIsNone(self.say(starts, "Windows", word=True))
        self.assertEqual(starts._talk.stage, "questions")

    def test_neg_a_message_during_a_turn_waits(self):
        box = DialogBox(said_by_dialog(*READBACK), said_by_dialog("Hangi platform?"))
        box.gate.clear()
        starts, _box = self.open(box=box)
        self.assertTrue(until(lambda: box.texts))
        for text in ("evet", "Windows"):
            self.assertEqual(self.say(starts, text), "wait")
        box.gate.set()
        self.asked(starts, "readback")
        self.assertFalse(starts._talk.approves)

    def test_neg_a_screened_answer_reaches_no_turn(self):
        starts, box = self.open(said_by_dialog("Hangi platform?"))
        self.asked(starts, "questions")
        for screened in (False, None, 1, "x"):
            with self.subTest(screened=screened):
                self.assertEqual(self.say(starts, "Windows", screen=lambda text, got=screened: got), "screened")
        self.assertEqual((starts._talk.stage, len(box.texts)), ("questions", 1))

    def test_neg_another_subject_closes_the_first_question(self):
        starts, box = self.open(said_by_dialog(clarify.CONFIRM_PROMPT))
        self.asked(starts, "ask")
        self.assertIsNone(self.say(starts, "bugün hava nasıl"))
        self.ended(starts, "soru yanıtlanmadı")
        self.assertEqual(len(box.texts), 1)

    def test_neg_a_no_or_a_cancel_ends_the_dialog(self):
        for first, stage, text in ((clarify.CONFIRM_PROMPT, "ask", "hayır"), (clarify.CONFIRM_PROMPT, "ask", "vazgeç"),
                                   ("Hangi platform?", "questions", "vazgeç")):
            with self.subTest(stage=stage, text=text):
                self.said.clear()
                starts, box = self.open(said_by_dialog(first), said_by_dialog("Tamam, vazgeçtim."))
                self.asked(starts, stage)
                self.assertEqual(self.say(starts, text), "taken")
                self.ended(starts, None)
                self.assertEqual([t for t, _n in box.texts][1:], [text])

    def test_a_no_to_the_readback_goes_on(self):
        starts, box = self.open(said_by_dialog(*READBACK), said_by_dialog("Ne değişsin?"))
        self.asked(starts, "readback")
        self.assertEqual(self.say(starts, "hayır"), "taken")
        self.asked(starts, "questions")
        self.assertEqual((starts._talk.approves, len(box.texts)), (False, 2))

    # -- how a dialog ends -----------------------------------------------------------------------------------------

    def test_neg_each_end_says_its_reason(self):
        for got, why in ((Refusal("timeout", "x"), "soru zamanında hazırlanamadı"),
                         (Refusal("child_failed", "x"), "sorunun sonucu okunamadı"),
                         (said_by_dialog(None), "bu satır bir proje isteği olarak anlaşılmadı")):
            with self.subTest(why=why):
                self.said.clear()
                starts, _box = self.open(got)
                self.ended(starts, why)

    def test_neg_a_dialog_without_its_folder_says_so(self):
        starts, _box = self.open(has_box=False)
        self.ended(starts, "soru için klasör açılamadı")

    def test_neg_an_approval_without_its_file_is_said_and_starts_nothing(self):
        starts, _box = self.open(said_by_dialog(*READBACK), said_by_dialog("Kaydedildi."))
        self.asked(starts, "readback")
        self.assertEqual(self.say(starts, "evet"), "taken")
        self.ended(starts, "onaylanan özet kaydedilemedi (hedef klasör bu bilgisayarda bulunan tam bir yol olmalı)")
        self.assertEqual(self.intake.calls, [])

    def test_neg_a_file_without_the_approval_starts_nothing(self):
        def appears():
            self.brief.write_text("{}", encoding="utf-8")
            return said_by_dialog("Hangi platform?")
        starts, _box = self.open(appears)
        self.asked(starts, "questions")
        self.assertEqual(self.rows, [])

    def test_neg_a_question_counts_as_shown_only_with_a_true(self):
        def broken(text):
            raise RuntimeError("window")
        for say in (lambda text: 1, lambda text: None, lambda text: False, broken):
            box = DialogBox(said_by_dialog(*READBACK))
            starts, _box = self.open(box=box, say=say)
            self.assertTrue(until(lambda: starts._talk is None and NO_BRIEF not in starts._busy))
            self.assertEqual(box.shown_hashes, [])  # never offered for a yes

    def test_neg_a_readback_the_dialog_did_not_take_as_shown_takes_no_yes(self):
        for got in (Refusal("not_offered", "x"), None, 1):
            with self.subTest(got=got):
                self.said.clear()
                starts, _box = self.open(box=DialogBox(said_by_dialog(*READBACK), shown=got))
                self.ended(starts, "soru gösterilemedi")

    def test_neg_an_open_question_ends_after_its_time(self):
        now = [0.0]
        starts, _box = self.open(said_by_dialog(*READBACK), clock=lambda: now[0])
        self.asked(starts, "readback")
        now[0] = service_host.ANSWER_WAIT_S
        time.sleep(0.3)  # the limit itself is still in time
        self.assertEqual(starts._talk.stage, "readback")
        now[0] += 1
        self.ended(starts, "soru yanıtlanmadı")
        self.assertIsNone(self.say(starts, "evet"))

    def test_neg_after_close_no_turn_goes_on(self):
        box = DialogBox(said_by_dialog("Hangi platform?"), said_by_dialog("Kaydedildi."))
        box.gate.clear()
        starts, _box = self.open(box=box)
        self.assertTrue(until(lambda: box.texts))
        starts._halt.set()
        box.gate.set()
        self.assertTrue(until(lambda: NO_BRIEF not in starts._busy))
        self.assertEqual(self.said, [])

        def saved():  # approved and saved while the service closes: no intake follows
            self.save({"goal": "tarif"})
            starts._halt.set()
            return said_by_dialog("Kaydedildi.")
        starts._halt.clear()
        talk = NS(approves=True, ends=False, mark=job_sources.start_mark(NO_BRIEF, self.work, brief_of({"goal": "tarif"})))
        with mock.patch.object(job_sources, "row_dialog", return_value=DialogBox(saved)):
            self.assertEqual(starts._turns(NO_BRIEF, self.brief, talk, self.work), "")

    # -- AC7WIRE1FIX: the mark of a shown read-back ----------------------------------------------------------------

    def save(self, brief):
        self.brief.parent.mkdir(parents=True, exist_ok=True)
        self.brief.write_text(json.dumps(brief), encoding="utf-8")

    def at_readback(self, then, brief_hash=None):
        starts, box = self.open(said_by_dialog("Özet", brief_hash or brief_of({"goal": "tarif"})), then)
        self.asked(starts, "readback")
        return starts, box

    def over(self, starts, why):
        self.assertTrue(until(lambda: starts._talk is None and NO_BRIEF not in starts._busy), self.said)
        self.assertTrue(until(lambda: any(why in t for t in self.said)), self.said)
        self.assertEqual((self.rows, self.intake.calls), ([], []))

    def test_neg_a_saved_brief_that_is_not_the_shown_one_starts_nothing(self):
        for saved in ({"goal": "başka"}, {}, [], "x"):
            with self.subTest(saved=saved):
                self.said.clear()
                starts, _box = self.at_readback(lambda: self.save(saved) or said_by_dialog("Kaydedildi."))
                self.say(starts, "evet")
                self.over(starts, "onaylanan özet kaydedilemedi")
                self.brief.unlink()

    def test_neg_a_row_that_changed_or_left_before_the_yes_reaches_no_turn(self):
        for work in ("Başka iş", None):
            with self.subTest(work=work):
                self.said.clear()
                starts, box = self.at_readback(said_by_dialog("Kaydedildi."))
                self.work = work
                self.say(starts, "evet")
                self.ended(starts, "satırın metni bu arada değişti; yeniden başlat")
                self.assertEqual(len(box.texts), 1)

    def test_neg_a_row_that_changes_during_the_approving_turn_starts_nothing(self):
        def turn():
            self.save({"goal": "tarif"})
            self.work = "Başka iş"
            return said_by_dialog("Kaydedildi.")
        starts, _box = self.at_readback(turn)
        self.say(starts, "evet")
        self.over(starts, "satırın metni bu arada değişti")

    def test_neg_a_screened_text_ends_the_readback(self):
        starts, box = self.at_readback(said_by_dialog("Kaydedildi."))
        self.assertEqual(self.say(starts, "gizli", screen=lambda text: False), "screened")
        self.assertIsNone(self.say(starts, "evet"))
        self.ended(starts, "soru yanıtlanmadı")
        self.assertEqual(len(box.texts), 1)

    def test_neg_a_readback_is_asked_up_to_the_row_limit_only(self):
        room = net_server.port.MAX_TEXT_CHARS - len("“Tarif defteri”\n")
        starts, _box = self.open(said_by_dialog("x" * room, "7" * 64))
        self.asked(starts, "readback")
        starts._halt.set()
        self.said.clear()
        starts, box = self.open(said_by_dialog("x" * (room + 1), "7" * 64))
        self.ended(starts, "metin tek satıra sığmıyor; amacı, sınırları ya da teslimi kısaltıp yeniden başlat")
        self.assertEqual(box.shown_hashes, [])

    def test_neg_a_readback_with_a_sign_the_window_changes_is_not_asked(self):
        for sign in ("\u200d", "\ufe0f", "\u00a0", "\u2028", "\u202e", "\r"):
            with self.subTest(sign=ascii(sign)):
                self.said.clear()
                starts, box = self.open(said_by_dialog(f"Hedef: not{sign}lar", "7" * 64))
                self.ended(starts, "özette görünmeyen ya da özel bir karakter var; onu çıkarıp yeniden başlat")
                self.assertEqual(box.shown_hashes, [])
        self.said.clear()
        starts, _box = self.open(said_by_dialog("Hedef:\n\tnotlar \U0001f600", "7" * 64))
        self.asked(starts, "readback")

    def test_neg_a_check_text_the_readback_leaves_out_is_shown_too(self):
        def got(check, manual=True):
            return contract_dialog.Answer("Özet", (clarify.AcceptanceExample("liste açılır", check, manual),), "7" * 64)
        starts, _box = self.open(got("gizli kontrol metni"))
        self.asked(starts, "readback")
        self.assertIn("“Tarif defteri”\nÖzet\n- Elle kontrol notu: gizli kontrol metni", self.said)
        for answer in (got(" "), got("test_add", False)):  # nothing left out: nothing is added
            self.said.clear()
            starts, _box = self.open(answer)
            self.asked(starts, "readback")
            self.assertIn("“Tarif defteri”\nÖzet", self.said)
        for check, why in (("k" * port.MAX_TEXT_CHARS, "metin tek satıra sığmıyor"), ("a\u202eb", "özette görünmeyen")):
            with self.subTest(why=why):
                self.said.clear()
                starts, box = self.open(got(check))
                self.over(starts, why)
                self.assertEqual(box.shown_hashes, [])

    def test_neg_after_a_new_question_the_old_readback_takes_no_yes(self):
        starts, _box = self.at_readback(said_by_dialog("Hangi platform?"))
        self.say(starts, "platform yanlış")
        self.asked(starts, "questions")
        self.assertIsNone(starts._talk.mark)

    # -- the children ----------------------------------------------------------------------------------------------

    def test_neg_a_dialog_child_that_cannot_be_owned_is_an_os_error(self):
        for child in (None, NS(alive=print), NS(close=print), NS(alive=1, close=print)):
            with self.subTest(child=child):
                starts = self.make(spawn=lambda argv, got=child: got)
                with self.assertRaises((OSError, AttributeError)):
                    starts._dialog_child(["x"])
                self.assertEqual(starts._procs, [])

    def test_neg_no_dialog_child_starts_after_close(self):
        made = []
        starts = self.make(spawn=lambda argv: made.append(argv) or OwnedChild())
        starts.close()
        with self.assertRaises(OSError):
            starts._dialog_child(["x"])
        self.assertEqual(made, [])

    def test_the_next_dialog_child_takes_the_place_of_the_one_before(self):
        starts = self.make(spawn=lambda argv: OwnedChild())
        other = OwnedChild()
        starts._procs = [other]
        starts._dialog_child(["x"])
        second = starts._dialog_child(["y"])
        self.assertEqual(starts._procs, [other, second])

    def test_neg_the_text_of_another_plan_is_not_taken(self):
        run = f"item-{ITEM}"
        starts = self.make()
        good = {"end": "text", "run": run, "plan_hash": HASH, "text": "Sözleşme"}
        for more, want in (({}, "Sözleşme"), ({"run": run + "-2"}, None), ({"plan_hash": "6" * 64}, None)):
            with self.subTest(more=more), mock.patch.object(starts, "_report", return_value={**good, **more}):
                self.assertEqual(starts._contract(run, HASH, "b.json"), want)
        with mock.patch.object(starts, "_report", return_value="no_report"):
            self.assertIsNone(starts._contract(run, HASH, "b.json"))


class WorkStartsTest(StartCase):
    def test_second_queue_over_one_runner_is_refused(self):
        runs, made = Runner(), []
        def build():
            made.append(service_host.one_queue(runs, lambda: None, lambda: None))
        threads = [threading.Thread(target=build) for _ in range(8)]
        for step in (threading.Thread.start, threading.Thread.join):
            for thread in threads:
                step(thread)
        refused = [m for m in made if isinstance(m, job_sources.Refused)]
        self.assertEqual((len(made), len(refused), {r.reason for r in refused}), (8, 7, {"second_queue"}))
        second = self.make(runs=runs)
        self.assertFalse(second.can_start)
        self.refused(second.start(ITEM, "İş"), "not_available")

    def test_neg_only_a_real_job_id_is_remembered_as_begun(self):  # JOBFAULTS1 C: a refused start is no running job
        class Starts:
            def __init__(self, got):
                self.got = got

            def start(self, run, title=None):
                return self.got

            def live_count(self):
                return 0
        for got, want in (("j1", {"run-1": "j1"}), (job_sources.Refused("start_error"), {}), (None, {}), (7, {}), ("", {})):
            with self.subTest(got=got):
                began = {}
                queue = service_host.one_queue(Starts(got), lambda: None, lambda: None, {}, began)
                self.assertIs(queue._start("run-1"), got)
                self.assertEqual(began, want)

    def test_a_thing_that_is_no_runner_is_refused(self):
        def check(value):
            self.refused(service_host.one_queue(value, lambda: None, lambda: None), "bad_runner")
        each(self, (None, 3, "x", [], {}, NS(start=print)), check)

    def test_neg_a_runner_without_a_start_is_refused_when_the_queue_is_built(self):
        class NoStartAtAll:
            def live_count(self):
                return 0
        for titles in ((), ({},)):  # the host gives the titles too
            with self.subTest(titles=titles):
                self.refused(service_host.one_queue(NoStartAtAll(), lambda: None, lambda: None, *titles), "bad_runner")

    # -- F3: a worker thread that cannot be started leaves everything as it was ------------------------------------

    def failing_thread(self):
        return mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread"))

    def test_neg_a_start_without_a_thread_keeps_the_approved_run(self):
        known_usage(self)
        starts = self.make()
        self.runs.answer = job_sources.Refused("spawn_failed")
        self.approved(starts)
        self.assertTrue(until(lambda: starts._kept.get(ITEM) and not starts._busy and not starts._tapping), self.said)
        run, tries = starts._kept[ITEM], len(self.runs.started)
        self.runs.answer = "work_run-2"
        with self.failing_thread():
            for _ in range(2):
                self.refused(starts.start(ITEM, "Tarif defteri"), "not_available")
        self.assertEqual((starts._kept, starts._busy, len(self.runs.started)), ({ITEM: run}, set(), tries))
        self.assertIsNone(starts.start(ITEM, "Tarif defteri"))
        self.assertTrue(until(lambda: len(self.runs.started) == tries + 1), self.said)
        self.assertEqual(starts._kept, {})
        self.assertIs(starts.close(), True)

    def test_neg_a_start_without_a_thread_leaves_the_row_free(self):
        starts = self.make()
        with self.failing_thread():
            self.refused(starts.start(ITEM, "Tarif defteri"), "not_available")
        self.assertEqual((starts._busy, starts._threads and [t for t in starts._threads if t.ident is None]), (set(), []))
        self.card(starts)
        self.assertIs(starts.close(), True)

    def test_neg_a_tap_without_a_thread_leaves_the_card_open(self):
        known_usage(self)
        starts = self.make()
        card = self.card(starts)
        with self.failing_thread():
            self.refused(starts.tap(card, "approve"), "not_available")
        self.assertEqual((self.runs.started, starts._tapping), ([], set()))
        self.assertIsNone(starts.tap(card, "approve"))
        self.assertTrue(until(lambda: self.runs.started), self.said)

    def test_neg_a_host_without_a_pump_thread_starts_nothing_and_closes(self):
        with self.failing_thread():
            starts = self.make()
        self.assertIs(starts.can_start, False)
        self.refused(starts.start(ITEM, "Tarif defteri"), "not_available")
        self.assertIs(starts.close(), True)

    def test_bad_item_and_title_are_refused(self):
        starts = self.make()
        each(self, (None, "", 7, ITEM.upper(), ITEM[:-1], ITEM + "0", "../" + ITEM[3:], ITEM[:-1] + "\n", [ITEM]),
             lambda v: self.refused(starts.start(v, "İş"), "bad_item"))
        each(self, (None, 7, b"x", ["x"]), lambda v: self.refused(starts.start(ITEM, v), "bad_item"))
        self.assertEqual(self.intake.calls, [])

    def test_an_item_without_a_brief_is_refused(self):
        starts = self.make()
        self.assertIsNone(starts.start("f" * 16, "İş"))  # AC7WIRE1: no intake, its dialog opens
        self.assertTrue(until(lambda: self.said))
        self.assertEqual([t["--item"] for t in self.intake.turns], ["f" * 16])
        self.assertIn("başlatılamadı", self.said[0])
        self.assertFalse((self.folder / "work_briefs" / ("f" * 16 + ".json")).exists())
        (self.folder / "work_briefs" / ("e" * 16 + ".json")).mkdir()
        self.refused(starts.start("e" * 16, "İş"), "no_brief")
        with mock.patch.object(Path, "is_file", side_effect=PermissionError("no")):  # a folder this user may not read
            self.refused(starts.start(ITEM, "İş"), "no_brief")
        self.assertEqual(self.intake.calls, [])

    def test_same_item_twice_is_busy_and_a_fourth_intake_is_full(self):
        starts = self.make(intake=IntakeLaunch(live=True))
        self.assertIsNone(starts.start(f"{0:016x}", "Bir"))
        self.refused(starts.start(f"{0:016x}", "Bir"), "busy")
        self.assertIsNone(starts.start(f"{1:016x}", "İki"))
        self.assertIsNone(starts.start(f"{2:016x}", "Üç"))
        self.refused(starts.start(f"{3:016x}", "Dört"), "full")

    def test_close_kills_the_children_and_refuses_everything_after(self):
        starts = self.make(intake=IntakeLaunch(live=True))
        self.assertIsNone(starts.start(ITEM, "İş"))
        self.assertTrue(until(lambda: self.intake.children))
        self.assertTrue(starts.close())
        self.assertTrue(self.intake.children[0].closed.is_set())
        self.refused(starts.start(f"{1:016x}", "İş"), "closed")
        self.refused(starts.tap("card-" + "0" * 32, "approve"), "closed")
        self.assertEqual((len(self.intake.calls), self.said, starts._child("intake")), (1, [], "closed"))
        ran = []
        starts._spawn(ran.append, 1)  # work that was on its way when the service closed
        for thread in starts._threads:
            thread.join(5)
        self.assertEqual(ran, [])

    def test_close_does_not_wait_for_a_child_that_survives_the_kill(self):
        intake, over = IntakeLaunch(live=True), threading.Event()
        starts = self.make(intake=intake, clock=lambda: 0.0)  # the time limit never helps here
        self.addCleanup(over.set)
        with mock.patch.object(OwnedChild, "alive", lambda _child: not over.is_set()):
            self.assertIsNone(starts.start(ITEM, "İş"))
            self.assertTrue(until(lambda: intake.children))
            self.assertTrue(starts.close())
        self.assertEqual(self.said, [])

    def test_close_starts_nothing_new(self):
        runs = Runner(live=3)
        known_usage(self)
        starts = self.make(runs=runs)
        self.approved(starts)
        self.assertEqual([w[0] for w in starts.waiting()], [RUN])
        self.assertTrue(starts.close())
        runs.live = 0  # a place is free now, and the pump is even called once more
        starts._pump()
        self.assertEqual(runs.started, [])

    def test_bad_and_unknown_taps_are_refused(self):
        starts = self.make()
        card = self.card(starts)
        each(self, (None, "", "yes", "APPROVE", 1, ["approve"]), lambda v: self.refused(starts.tap(card, v), "bad_tap"))
        self.refused(starts.tap(card, type("Word", (str,), {})("approve")), "bad_tap")
        each(self, (None, 4, [card]), lambda v: self.refused(starts.tap(v, "approve"), "bad_tap"))
        self.refused(starts.tap("card-" + "0" * 32, "approve"), "unknown card")
        self.assertEqual(len(self.intake.calls), 1)

    def test_a_card_is_tapped_once_even_from_two_threads(self):
        starts = self.make(intake=IntakeLaunch(live=False))
        card = self.card(starts)
        self.intake.live = True  # the approve child holds the first tap open
        got = []
        threads = [threading.Thread(target=lambda: got.append(starts.tap(card, "approve"))) for _ in range(8)]
        for step in (threading.Thread.start, threading.Thread.join):
            for thread in threads:
                step(thread)
        self.assertEqual(got.count(None), 1)
        self.assertLessEqual({g.reason for g in got if g is not None}, {"busy", "unknown card"})
        self.assertTrue(until(lambda: len(self.intake.calls) == 2))
        self.refused(starts.tap(card, "approve"), "busy")

    def test_a_rejected_plan_starts_nothing(self):
        starts = self.make()
        card = self.card(starts)
        self.assertIsNone(starts.tap(card, "reject"))
        self.assertTrue(until(lambda: self.rows[-1]["state"] != "PENDING"))
        self.assertTrue(until(lambda: getattr(starts.tap(card, "approve"), "reason", "") == "unknown card"))
        self.assertTrue(until(lambda: len(self.intake.calls) == 2))
        self.assertEqual([(c["--mode"], c.get("--run"), c.get("--plan-hash")) for c in self.intake.calls],
                         [("intake", None, None), ("reject", RUN, HASH)])  # the No is recorded, nothing is approved
        self.assertEqual((len(self.intake.calls), self.runs.started, starts.waiting()), (2, [], ()))

    def test_neg_a_row_with_an_open_card_is_busy_until_the_card_ends(self):
        put = self.folder / "work_briefs" / f"{'f' * 16}.json"
        put.write_text("{}", encoding="utf-8")
        starts = self.make()
        self.card(starts)
        self.refused(starts.start(ITEM, "Tarif"), "busy")
        self.assertEqual((len(self.intake.calls), len(self.rows)), (1, 1))
        self.assertIsNone(starts.start("f" * 16, "Başka"))  # another row is free
        self.assertTrue(until(lambda: len(self.rows) == 2))
        starts._wall = lambda: START_NOW + service_host.CARD_TTL_S + 1
        self.assertIsNone(starts.start(ITEM, "Tarif"))

    def test_neg_a_row_whose_no_is_being_recorded_is_busy(self):
        starts = self.make()
        card = self.card(starts)
        self.intake.live = True  # the child that records the no runs until it is closed
        self.assertIsNone(starts.tap(card, "reject"))
        self.assertTrue(until(lambda: len(self.intake.children) == 2))
        self.refused(starts.start(ITEM, "Tarif"), "busy")
        self.intake.live = False
        self.intake.children[-1].close()
        self.assertTrue(until(lambda: not starts._tapping))
        self.assertIsNone(starts.start(ITEM, "Tarif"))


class WorkStartsEndsTest(StartCase):
    """What the operator is told, per way an intake, a card or a queued job can fail."""

    def told(self, starts, words):
        self.assertTrue(until(lambda: self.said), "nothing was said")
        self.assertEqual(self.said, [words])

    def test_failed_intake_is_said_and_shows_no_card(self):
        def odd(**change):
            return IntakeLaunch(lambda _mode, facts: {**facts, **change})
        cases = (({"intake": IntakeLaunch(lambda *_a: {"end": "no_model"})}, "plan modeli bağlı değil"),
                 ({"intake": IntakeLaunch(lambda *_a: {"end": "already_taken"})},
                  "bu iş daha önce alınmış; yeniden başlatmak için işi Kalanlar'a başka sözlerle yeniden ekle"),
                 ({"intake": IntakeLaunch(lambda *_a: None)}, "sonuç okunamadı"),
                 ({"intake": odd(run="item-" + "0" * 16)}, "sonuç okunamadı"),
                 ({"intake": odd(plan_size="huge")}, "sonuç okunamadı"),
                 ({"spawn": lambda _argv: None}, "işlem başlatılamadı"),
                 ({"spawn": mock.Mock(side_effect=OSError("no"))}, "işlem başlatılamadı"))
        for options, why in cases:
            with self.subTest(why=why, options=options):
                self.said.clear()
                starts = self.make(**options)
                self.assertIsNone(starts.start(ITEM, "Tarif"))
                self.told(starts, f"“Tarif” başlatılamadı: {why}.")
                self.assertEqual(self.rows, [])
                self.assertTrue(until(lambda: getattr(starts.start(ITEM, "Tarif"), "reason", "") != "busy"))  # it is let go
                starts.close()

    def test_a_plan_that_could_not_be_made_names_its_first_refusal(self):  # JOBFAULTS1 6
        cases = ((["model_error"], " (plan modeli yanıt vermedi)"), (["no_slices", "model_error"], " (planda hiç adım yok)"),
                 (["protected_path"], " (plan korunan bir yola dokunuyor)"), (["brand_new"], ""), (["brand_new", "model_error"], ""),
                 # JOBFAULTS1FIX F4: the refusals of the contract that a plan is measured against (work_contract)
                 (["input"], " (planın girdisi geçersiz)"), (["no_examples"], " (işin hiç kabul örneği yok)"),
                 (["too_many_examples"], " (işin kabul örnekleri çok fazla)"), (["bad_example"], " (bir kabul örneği bozuk)"),
                 (["duplicate_check"], " (planda aynı denetim iki kez var)"))
        for codes, more in cases:
            with self.subTest(codes=codes):
                self.said.clear()
                starts = self.make(intake=IntakeLaunch(lambda *_a, codes=codes: {"end": "plan_failed", "refusals": codes}))
                self.assertIsNone(starts.start(ITEM, "Tarif"))
                self.told(starts, f"“Tarif” başlatılamadı: plan çıkarılamadı{more}.")
                starts.close()
        for code, text in service_host._PLAN_WHY.items():
            self.assertTrue(type(text) is str and 5 < len(text) < 60 and code not in text, code)

    def test_an_intake_that_never_ends_is_killed_and_said(self):
        starts = self.make(intake=IntakeLaunch(live=True), clock=lambda: self.ticks.append(0) or 1000.0 * len(self.ticks))
        self.assertIsNone(starts.start(ITEM, "Tarif"))
        self.told(starts, "“Tarif” başlatılamadı: plan zamanında bitmedi.")
        self.assertTrue(self.intake.children[0].closed.wait(5))

    def test_a_card_the_service_does_not_show_is_said_and_cannot_be_tapped(self):
        self.showing = False
        starts = self.make()
        self.assertIsNone(starts.start(ITEM, "Tarif"))
        self.told(starts, "“Tarif” başlatılamadı: plan kartı gösterilemedi.")
        self.refused(starts.tap(self.rows[0]["card_id"], "approve"), "unknown card")

    def test_a_tap_the_card_flow_refuses_is_said(self):
        starts = self.make()
        card = self.card(starts)
        with mock.patch.object(starts._flow, "tap", return_value=NS(verdict="refused", reason="already resolved")):
            self.assertIsNone(starts.tap(card, "approve"))
            self.told(starts, "Kart işlenemedi: kart zaten yanıtlanmış.")
        self.assertEqual((len(self.intake.calls), self.runs.started), (1, []))

    def test_an_approve_report_of_another_plan_queues_nothing(self):
        unknown = "“Tarif defteri” başlatılmadı: onayın alınıp alınmadığı bilinmiyor. “Başlat” iş kaydına yeniden sorar."
        for change, words in (({"run": "item-" + "0" * 16}, unknown), ({"plan_hash": "6" * 64}, unknown), (None, unknown),
                              ({"end": "approval_refused"}, "onayı işlenemedi")):
            with self.subTest(change=change):
                self.said.clear()
                starts = self.make(intake=IntakeLaunch(  # the ledger's own answer is as wrong as the approve child's
                    lambda mode, facts, c=change: facts if mode == "intake" else c and {**facts, **c}))
                self.assertIsNone(starts.tap(self.card(starts), "approve"))
                self.assertTrue(until(lambda: self.said))
                self.assertIn(words, self.said[0])
                self.assertEqual((self.runs.started, starts.waiting()), ([], ()))
                starts.close()

    def test_neg_a_no_the_ledger_did_not_record_is_said(self):
        for change, words in (({"run": "item-" + "0" * 16}, "sonuç okunamadı"), ({"plan_hash": "6" * 64}, "sonuç okunamadı"),
                              ({"end": "failed"}, service_host._WHY.get("failed", "failed")), (None, "sonuç okunamadı")):
            with self.subTest(change=change):
                self.said.clear()
                starts = self.make(intake=IntakeLaunch(
                    lambda mode, facts, c=change: facts if mode == "intake" else c and {**facts, **c}))
                self.assertIsNone(starts.tap(self.card(starts), "reject"))
                self.told(starts, f"“Tarif defteri” reddi kaydedilemedi: {words}.")
                starts.close()

    def test_neg_a_card_shown_again_for_another_row_is_refused(self):
        for run in ("item-" + "0" * 16, RUN + "2"):
            with self.subTest(run=run):
                self.said.clear()
                starts = self.make(intake=IntakeLaunch(
                    lambda mode, facts, r=run: {"end": "already_taken"} if mode == "intake" else {**facts, "run": r}))
                self.assertIsNone(starts.start(ITEM, "Tarif"))
                self.told(starts, "“Tarif” başlatılamadı: sonuç okunamadı.")
                self.assertEqual(([c["--mode"] for c in self.intake.calls], self.rows), (["intake", "show"], []))
                starts.close()

    def test_a_text_the_redactor_flags_or_breaks_on_is_secret(self):
        def broken(_text):
            raise ValueError("no")
        for redact, secret in ((talk_redact.redact, False), (lambda _t: NS(flagged=True), True), (lambda _t: NS(flagged=None), True),
                               (broken, True)):
            with self.subTest(secret=secret):
                starts = self.make(redact=redact)
                self.card(starts)
                self.assertIs(self.rows[-1]["secret"], secret)
                starts.close()

    def test_a_start_the_runner_refuses_is_said(self):
        known_usage(self)
        starts = self.make(runs=Runner(answer=job_sources.Refused("spawn_failed")))
        self.assertIsNone(starts.tap(self.card(starts), "approve"))
        self.told(starts, "“Tarif defteri” başlatılamadı: işlem başlatılamadı.")

    def test_a_run_the_queue_refuses_is_said(self):
        starts = self.make()
        with mock.patch.object(service_host.work_queue.WorkQueue, "submit", return_value=job_sources.Refused("queue_full")):
            self.assertIsNone(starts.tap(self.card(starts), "approve"))
            self.told(starts, "“Tarif defteri” onaylandı ama sıraya alınamadı: sıra dolu.")

    def test_a_kept_run_goes_to_the_queue_again_and_a_queued_or_live_one_is_never_kept(self):
        gone = False  # V2RESTARTKEEP1: whether the run before ended with an open card, which the next one says first
        for word, modes in (("start_failed", ["intake", "approve"]), ("queue_full", ["intake", "approve"]),
                            ("waiting", ["intake", "approve", "intake"]), ("started", ["intake", "approve", "intake"]),
                            ("busy", ["intake", "approve", "intake"])):
            with self.subTest(word=word):
                self.said.clear()
                starts = self.make()
                if gone:
                    self.told(starts, service_host._gone_line(["Tarif defteri"], 1))
                    self.said.clear()
                with mock.patch.object(service_host.work_queue.WorkQueue, "submit", return_value=job_sources.Refused(word)):
                    self.assertIsNone(starts.tap(self.card(starts), "approve"))
                    self.told(starts, f"“Tarif defteri” onaylandı ama sıraya alınamadı: {service_host._WHY[word]}.")
                self.assertTrue(until(lambda: not starts._tapping))
                self.assertIsNone(starts.start(ITEM, "Tarif defteri"))
                self.assertTrue(until(lambda: not starts._busy))
                self.assertEqual([c["--mode"] for c in self.intake.calls], modes)
                gone = modes[-1] == "intake"
                starts.close()

    def test_a_cancel_of_a_run_that_waits_no_more_is_refused_and_keeps_nothing(self):
        starts = self.make()
        self.approved(starts)
        for odd in ("item-" + "0" * 16, None, 7, ["x"], RUN[:-1]):
            self.said.clear()
            self.refused(starts.cancel(odd), "not_waiting")
            self.assertEqual(self.said, ["Bu iş artık sırada değil; sıradan çıkarılmadı."])
        self.assertEqual((starts._kept, [w[0] for w in starts.waiting()]), ({}, [RUN]))

    def test_a_waiting_job_says_why_and_starts_when_the_reason_is_gone(self):
        known_usage(self)
        seen = [service_host.n6_sensors.Reading(free_ram_gb=0.5, commit_pct=99.0, free_disk_gb=1.0)]
        starts = self.make(sense=lambda: seen[0])
        self.approved(starts)
        self.assertEqual(starts.waiting(), ((RUN, "Tarif defteri · bellek ya da disk boşluğu bekleniyor", float(START_NOW)),))
        seen[0] = room()
        self.ticks[0] += 100_000.0
        self.assertTrue(until(lambda: self.ticks.__setitem__(0, self.ticks[0] + 1000.0) or self.runs.started))
        self.assertTrue(until(lambda: starts.waiting() == ()))
        self.assertEqual(self.runs.started, [RUN])

    def test_three_live_runs_make_the_fourth_wait(self):
        known_usage(self)
        starts = self.make(runs=Runner(live=3))
        self.approved(starts)
        self.assertEqual(starts.waiting()[0][1], "Tarif defteri · üç iş zaten sürüyor")
        self.runs.live = 2
        self.assertTrue(until(lambda: self.runs.started == [RUN]))

    def test_without_card_pieces_or_with_broken_ones_nothing_can_start(self):
        args = (Runner(), self.folder, self.folder, "0123456789abcdef", lambda: START_NOW, self.clock)
        self.assertIsNone(service_host._work_starts(*args, None))
        self.assertIsNone(service_host._work_starts(*args, mock.Mock(side_effect=OSError("no"))))
        self.assertIsNone(service_host._work_starts(None, *args[1:], card_pieces))
        (self.folder / "plan_cards.jsonl").mkdir()
        self.assertIsNone(service_host._work_starts(*args, service_host.default_parts()["cards"]))  # AC2WIRE1RL: a store that cannot open


class StartHostTest(unittest.TestCase):
    """The whole way on service_host.build, tapped at the Predator's own window (port.LOCAL_DEVICE)."""

    def boot(self, root=None, intake=None, default_cards=False, broken_store=False, own=None, work=None, names=("Tarif defteri",), cfg=None,
             **more):
        """own: a dict that keeps the key and the server of this PC's own window (AC2WIRE2); nothing binds then."""
        if root is None:
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            root = Path(os.path.realpath(tmp.name))
            (root / "talk" / "state").mkdir(parents=True)
            (root / "talk" / "state" / "remaining.json").write_text(json.dumps(
                {"v": 1, "title": "Kalanlar", "updated": START_NOW, "rows": [
                    {"part": "Beyin", "work": name, "status": "sürüyor", "tone": "normal"} for name in names]}), encoding="utf-8")
        if broken_store:
            (root / "talk" / "state" / "plan_cards.jsonl").mkdir()  # a folder where the card file belongs
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free = probe.getsockname()[1]
        lock, ticks = threading.Lock(), [1000.0]

        def clock():
            with lock:
                ticks[0] += 0.01
                return ticks[0]
        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        self.intake, self.work = intake or IntakeLaunch(), work or WorkLaunch()
        parts = {"store": lambda: store, "brain": Brain, "clock": clock, "wall": lambda: START_NOW,
                 "server_options": {"auth_delay": 0}, "dictation": _no_home_dictation, "tts": _no_tts,
                 **start_parts(self.intake, self.work), **more}
        if default_cards:
            del parts["cards"]  # AC2WIRE1RL: the production default, over this temporary root
        if own is not None:
            store.save = lambda key: own.update(key=key)
            store.load = lambda *_a: keystore.DeviceKey(own["key"]) if "key" in own else port.Refusal("missing")

            def serve(service, registry, bind, port_number, interfaces, sink, local_device=None, **options):
                own.update(local=local_device, server=net_server.Server(
                    service, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                    clock=lambda: START_NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                    outbox=options.get("outbox")))
                ready = threading.Event()
                ready.set()
                return NS(listening=ready, stop=lambda *_a: "stopped")
            parts["serve"] = serve
        parts.update(more)
        self.host = service_host.build(root, service_config.ServiceConfig(port=free, **(cfg or {})), parts)
        self.said = []
        self.assertIsNone(self.host.start(self.said.append))
        self.addCleanup(self.host.stop, 5.0)
        self.root, self.own = root, own
        return self.host._service

    def view(self):
        return self.host._service.view(port.LOCAL_DEVICE)

    def press(self, name, **fields):
        return self.host._service.send({"name": name, **fields}, port.LOCAL_DEVICE)

    def item(self):
        self.assertTrue(until(lambda: getattr(self.view(), "remaining_ids", ())))
        return self.view().remaining_ids[0]

    def open_card(self, row=0):
        """Press Başlat on a Kalanlar row (the first one) and wait for its plan card."""
        self.item()
        item_id = self.view().remaining_ids[row]
        if not (self.root / "talk" / "state" / "work_briefs" / f"{item_id}.json").exists():
            put_brief(self.root, item_id)
        got = self.press("remaining_start", item_id=item_id)
        self.assertNotIsInstance(got, port.Refusal)
        self.assertTrue(until(lambda: self.view().open_cards), [r.text for r in self.view().rows])
        return next(iter(self.view().open_cards))

    def test_built_service_has_card_pieces_by_default(self):
        known_usage(self)
        service = self.boot(default_cards=True)
        self.assertIs(service.can_start, True)
        cards = self.root / "talk" / "state" / "plan_cards.jsonl"
        self.assertFalse(cards.exists())  # a start of the service writes no card
        card = self.open_card()
        self.assertIn(card, cards.read_text(encoding="utf-8"))  # the one card file, under the root build() was given
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.assertTrue(until(lambda: self.work.calls), [r.text for r in self.view().rows])

    def started_work(self, warm):
        """Kalanlar -> card -> approve -> a running child, with warm on or off; -> the warm state's calls."""
        known_usage(self)
        service = self.boot()
        while hasattr(service, "_inner"):
            service = service._inner
        if warm:
            self.press("send_text", text="sıcak tut")
            self.assertTrue(until(service._warm.is_open), [r.text for r in self.view().rows])
        before, calls = service._warm._state, []
        for name in ("on", "hold", "local", "begin", "seen", "finish", "off", "leave", "pinged"):
            real = getattr(service._warm, name)
            patch = mock.patch.object(service._warm, name,
                                      lambda *args, _n=name, _r=real: calls.append(_n) or _r(*args))
            patch.start()
            self.addCleanup(patch.stop)
        card = self.open_card()
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.assertTrue(until(lambda: self.work.calls), [r.text for r in self.view().rows])
        self.assertEqual(self.host._work.live_count(), 1)
        self.assertTrue(until(lambda: any(j.kind == "work_run" and j.state == "running" for j in service._jobs.jobs())),
                        [(j.kind, j.state) for j in service._jobs.jobs()])
        done, tick = [], service._warm.tick
        with mock.patch.object(service._warm, "tick", lambda job: done.append(job) or tick(job)):
            self.assertTrue(until(lambda: service._wake.set() or len(done) > 3))
        self.assertEqual((calls, set(done)), ([], {False}))  # the running work holds no silence count either
        self.assertEqual(service._warm._state, before)
        return service

    def test_neg_a_work_start_never_touches_the_warm_session(self):
        with self.subTest(warm="off"):
            self.assertFalse(self.started_work(False)._warm.is_open())
            self.assertEqual(self.host.stop(5.0), "stopped")
        with self.subTest(warm="on"):
            self.assertTrue(self.started_work(True)._warm.is_open())
            self.assertEqual(self.host.stop(5.0), "stopped")

    def test_a_record_owed_by_an_earlier_process_goes_at_the_start(self):
        """E1WIRE2RL: the built host clears the owed list of talk/state before its brain runs."""
        folder = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))
        root = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))
        owed = root / "talk" / "state" / "warm_records.txt"
        owed.parent.mkdir(parents=True)
        owed.write_bytes(b"s-old\n")
        for name in ("s-old.jsonl", "foreign.jsonl"):
            (folder / name).write_text("kayıt", encoding="utf-8")
        places = []
        with mock.patch.object(service_host, "_record_place",
                               lambda base, one: places.append((base, one)) or folder / (one + ".jsonl")):
            self.boot(root)
        self.assertEqual([path.name for path in folder.iterdir()], ["foreign.jsonl"])
        self.assertEqual((places, owed.read_bytes()), ([(root, "s-old")], b""))
        self.assertFalse([line for line in self.said if "s-old" in line or str(folder) in line])
        self.assertEqual(self.host.stop(5.0), "stopped")

    def test_neg_a_card_store_that_cannot_open_refuses_every_start_and_the_service_still_runs(self):
        known_usage(self)
        service = self.boot(default_cards=True, broken_store=True)
        self.assertIs(service.can_start, False)
        item_id = self.item()
        put_brief(self.root, item_id)  # the brief is there: only the card store holds the start back
        for _ in range(2):
            got = self.press("remaining_start", item_id=item_id)
            self.assertIsInstance(got, port.Refusal)
            self.assertEqual(got.reason, "not_available")
        got = self.press("card_tap", card_id="card-" + "0" * 32, choice="approve")
        self.assertIsInstance(got, port.Refusal)
        self.assertEqual(got.reason, "card is not open in the view")
        self.assertEqual((self.intake.calls, self.work.calls, self.view().open_cards), ([], [], frozenset()))
        self.press("send_text", text="hi")
        self.assertTrue(until(lambda: "pong" in [r.text for r in self.view().rows]))

    def test_neg_an_approval_is_never_taken_without_an_open_card(self):
        known_usage(self)
        self.boot(default_cards=True)
        starts, made_up = self.host._starts, "card-" + "0" * 32

        def refused(card_id):
            self.assertIsInstance(self.press("card_tap", card_id=card_id, choice="approve"), port.Refusal)
            got = starts.tap(card_id, "approve")  # past the view's own check
            self.assertIsInstance(got, job_sources.Refused)
            self.assertEqual(got.reason, "unknown card")
        refused(made_up)  # no card was ever shown
        card = self.open_card()
        refused(made_up)  # another card is open
        self.assertEqual((self.work.calls, starts.waiting()), ([], ()))
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="reject"), port.Refusal)
        self.assertTrue(until(lambda: not self.view().open_cards))
        refused(card)  # answered with no: it cannot be turned into a yes
        starts._pump()
        self.assertEqual((self.work.calls, starts.waiting()), ([], ()))

    # -- AC2WIRE2 point 5: the shipped window talks to the service over 127.0.0.1 -----------------------------------

    def ask(self, key, peer, name, **fields):
        """One /command of a window -> (HTTP status, refusal or None)."""
        conn = FakeConn(req("POST", "/command", wire.encode_command(port.Command(name, **fields)), key))
        self.own["server"].handle_connection(conn, peer)
        head, _, body = conn.sent.partition(b"\r\n\r\n")
        status = int(head.split(b" ")[1])
        return status, wire.decode_command_response(body)[0] if status == 200 else None

    def stays_refused(self, key, peer, want):
        """A start and a tap of this window change nothing."""
        item_id = self.item()
        put_brief(self.root, item_id)
        self.assertEqual(self.ask(key, peer, "remaining_start", item_id=item_id), want)
        self.assertEqual((self.intake.calls, self.view().open_cards), ([], frozenset()))
        card = self.open_card()
        for choice in port.CHOICES:
            self.assertEqual(self.ask(key, peer, "card_tap", card_id=card, choice=choice), want)
        self.host._starts._pump()
        self.assertEqual((self.view().open_cards, len(self.intake.calls), self.work.calls), (frozenset({card}), 1, []))

    def test_neg_loopback_with_another_id_is_refused(self):
        known_usage(self)
        self.boot(own={})
        registry = self.host._registry
        for name in ("phone", local_pair.LOCAL_NAME):  # the name of the own window gives nothing: only its id counts
            with self.subTest(name=name):
                other = registry.pair(registry.issue_code(START_NOW), name, START_NOW)
                self.assertNotEqual(other.device.id, self.own["local"])
                item_id = self.item()
                put_brief(self.root, item_id)
                want = (200, port.Refusal("local_only"))
                self.assertEqual(self.ask(other.key, net_server.LOOPBACK, "remaining_start", item_id=item_id), want)
                self.assertEqual(self.intake.calls, [])
        self.stays_refused(other.key, net_server.LOOPBACK, (200, port.Refusal("local_only")))

    def test_neg_another_device_is_never_taken_for_this_pc_when_its_list_grows(self):
        known_usage(self)
        self.boot(own={})
        registry = self.host._registry
        other = registry.pair(registry.issue_code(START_NOW), "phone", START_NOW)
        grown = net_server.REMOTE_COMMANDS | net_server._OWN_COMMANDS  # the first refusal is gone: the origin still counts
        with mock.patch.object(net_server, "REMOTE_COMMANDS", grown):
            for peer in (TAIL, net_server.LOOPBACK):
                with self.subTest(peer=peer):
                    self.stays_refused(other.key, peer, (200, port.Refusal("local_only")))
                self.assertNotIsInstance(self.press("card_tap", card_id=next(iter(self.view().open_cards)), choice="reject"),
                                         port.Refusal)
                self.assertTrue(until(lambda: len(self.intake.calls) == 2 and not self.host._starts._tapping))  # the no is recorded
                self.intake.calls.clear()

    def test_neg_the_pair_id_from_another_address_is_refused(self):
        known_usage(self)
        self.boot(own={})
        self.stays_refused(self.own["key"], TAIL, (401, None))

    def test_neg_a_service_that_knows_no_own_window_takes_no_start_from_its_id(self):
        known_usage(self)
        self.boot(own={})
        server = self.own["server"]
        self.own["server"] = net_server.Server(self.host._service, self.host._registry, net_server.LOOPBACK, 0, (),
                                               self.host._service.sink, None, view_wait=0, poll=0,
                                               clock=lambda: START_NOW, monotonic=lambda: 0.0, sleep=lambda _s: None,
                                               log=lambda _l: None)
        self.assertIsNot(self.own["server"], server)
        self.stays_refused(self.own["key"], net_server.LOOPBACK, (200, port.Refusal("local_only")))

    def test_the_pcs_own_window_starts_and_taps(self):
        known_usage(self)
        self.boot(own={})
        item_id, key = self.item(), self.own["key"]
        put_brief(self.root, item_id)
        self.assertEqual(self.ask(key, net_server.LOOPBACK, "remaining_start", item_id=item_id), (200, None))
        self.assertTrue(until(lambda: self.view().open_cards), [r.text for r in self.view().rows])
        card = next(iter(self.view().open_cards))
        self.assertEqual(self.ask(key, net_server.LOOPBACK, "card_tap", card_id=card, choice="approve"), (200, None))
        self.assertTrue(until(lambda: self.work.calls), [r.text for r in self.view().rows])
        self.assertIn(f"item-{item_id}", self.work.calls[0])

    def test_race_two_windows_of_this_pc_answer_one_card_once(self):  # CK10
        known_usage(self)
        self.boot(own={})
        card, key, got, gate = self.open_card(), self.own["key"], [], threading.Barrier(8)

        def tap(over_http):
            gate.wait(10)
            if over_http:
                got.append(self.ask(key, net_server.LOOPBACK, "card_tap", card_id=card, choice="approve")[1] is None)
            else:
                got.append(not isinstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal))
        threads = [threading.Thread(target=tap, args=(n % 2 == 0,)) for n in range(8)]
        for step in (threading.Thread.start, threading.Thread.join):
            for thread in threads:
                step(thread)
        self.assertTrue(until(lambda: self.work.calls), [r.text for r in self.view().rows])
        self.host._starts._pump()
        self.assertEqual((len(got), got.count(True), len(self.work.calls)), (8, 1, 1))
        self.assertEqual([c["--mode"] for c in self.intake.calls], ["intake", "approve"])

    # -- AC2WIRE2 point 3 on the built host, with the real intake code and the real ledger --------------------------

    def real_ledger(self):
        db = self.root.joinpath(*job_sources.WORK_DB)
        db.parent.mkdir(parents=True, exist_ok=True)
        memory = SQLiteMemoryStore(db)
        target = str(self.root / "tarif")
        self.plan = json.dumps({**example(), **covering("unit", "contract-1"), "project_root": target, "connector_classes": [],
                                "operation_classes": [], "expires_at": START_NOW + 7 * 86_400})
        put_brief(self.root, self.item(), json.dumps(
            {"goal": "tarif saklamak", "users": "ben", "platform": "Windows", "target_location": target, **REST}))
        return memory, AgentCore(ToolRegistry(), memory), f"item-{self.item()}"

    def test_a_waiting_card_comes_back_after_a_restart(self):
        self.boot(intake=self.real_intake)
        memory, core, run = self.real_ledger()
        first = self.open_card()

        def plans():
            return [p["plan_hash"] for e in memory.work_events(run) if "plan" in (p := json.loads(e.payload_json))]
        (plan_hash,) = plans()
        self.assertEqual(self.host.stop(5.0), "stopped")
        core.recover_project_runs("b" * 16, now=datetime.fromtimestamp(START_NOW, timezone.utc))  # what the next work child does first after a restart
        self.plan = "a second plan would be refused"
        self.boot(self.root, intake=self.real_intake)
        self.assertNotIn("work_run kurtarma: atlandi", self.said)  # the sweep's child ended; its time limit was not used up
        self.assertEqual(self.view().open_cards, frozenset())
        card = self.open_card()
        self.assertNotEqual(card, first)
        self.assertEqual(plans(), [plan_hash])
        self.assertIsNone(memory.latest_work_run(run + "-2"))
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.assertTrue(until(lambda: memory.latest_work_run(run).state is RunState.BUILDING), [r.text for r in self.view().rows])

    def test_a_rejected_row_can_start_anew(self):
        self.boot(intake=self.real_intake)
        memory, _core, run = self.real_ledger()
        self.assertNotIsInstance(self.press("card_tap", card_id=self.open_card(), choice="reject"), port.Refusal)
        self.assertTrue(until(lambda: memory.latest_work_run(run).state is RunState.CANCELLED), [r.text for r in self.view().rows])
        self.assertTrue(until(lambda: not self.view().open_cards and not self.host._starts._tapping))
        card = self.open_card()
        self.assertEqual(memory.latest_work_run(run).state, RunState.CANCELLED)  # the old No stays
        self.assertEqual(memory.latest_work_run(run + "-2").state, RunState.AWAITING_APPROVAL)
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.assertTrue(until(lambda: memory.latest_work_run(run + "-2").state is RunState.BUILDING),
                        [r.text for r in self.view().rows])

    def test_unknown_card_tap_is_refused(self):
        self.boot()
        self.open_card()
        got = self.press("card_tap", card_id="card-" + "0" * 32, choice="approve")
        self.assertIsInstance(got, port.Refusal)
        self.assertEqual(got.reason, "card is not open in the view")
        self.assertEqual(len(self.intake.calls), 1)

    def test_start_with_unknown_usage_waits_with_a_reason(self):
        self.boot()  # this service root has no status.json and no slices.jsonl
        self.press("card_tap", card_id=self.open_card(), choice="approve")
        self.assertTrue(until(lambda: self.host._starts.waiting()))
        self.assertIn("kota okuması yok ya da eski", self.host._starts.waiting()[0][1])
        self.assertTrue(until(lambda: "kota okuması yok ya da eski" in repr(self.view().jobs)), repr(self.view().jobs))
        self.assertIn("sırada", repr(self.view().jobs))
        self.assertEqual(self.work.calls, [])

    def test_waiting_item_is_not_started_after_a_restart(self):
        self.boot()
        self.press("card_tap", card_id=self.open_card(), choice="approve")
        self.assertTrue(until(lambda: self.host._starts.waiting()))
        self.assertEqual(self.host.stop(5.0), "stopped")
        known_usage(self)  # after the restart nothing would hold it any more
        self.boot(self.root)
        self.host._starts._pump()
        self.assertEqual((self.host._starts.waiting(), self.work.calls, self.intake.calls), ((), [], []))
        self.assertEqual(self.view().open_cards, frozenset())

    def test_start_from_kalanlar_reaches_a_child(self):
        known_usage(self)
        self.boot()
        card = self.open_card()
        item_id = self.view().remaining_ids[0]
        self.assertEqual((self.intake.calls[0]["--mode"], self.intake.calls[0]["--item"]), ("intake", item_id))
        self.assertEqual(self.work.calls, [])  # nothing is built before the plan is approved
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.assertTrue(until(lambda: self.work.calls), [r.text for r in self.view().rows])
        self.assertIn(f"item-{item_id}", self.work.calls[0])
        self.assertEqual(self.host._work.live_count(), 1)
        self.assertEqual(self.host.stop(5.0), "stopped")
        self.assertTrue(self.work.children[0].closed.is_set())

    def test_plan_card_tap_moves_the_run_to_building(self):
        self.boot(intake=self.real_intake)
        db = self.root.joinpath(*job_sources.WORK_DB)
        db.parent.mkdir(parents=True, exist_ok=True)
        memory = SQLiteMemoryStore(db)
        AgentCore(ToolRegistry(), memory)
        target = str(self.root / "tarif")
        self.plan = json.dumps({**example(), **covering("unit", "contract-1"), "project_root": target, "connector_classes": [],
                                "operation_classes": [], "expires_at": START_NOW + 7 * 86_400})
        put_brief(self.root, self.item(), json.dumps(
            {"goal": "tarif saklamak", "users": "ben", "platform": "Windows", "target_location": target, **REST}))
        run = f"item-{self.item()}"
        card = self.open_card()
        self.assertEqual(memory.latest_work_run(run).state, RunState.AWAITING_APPROVAL)
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.assertTrue(until(lambda: memory.latest_work_run(run).state is RunState.BUILDING), [r.text for r in self.view().rows])

    def real_intake(self, argv, later=timedelta(0)):
        """The real intake code in this process, with a planner that calls no model; the card text is read by its own child."""
        if argv[3] == job_sources.DIALOG_CODE:
            start_dialog.main(argv[4:])
            return OwnedChild()
        work_intake.main(argv[4:], plan_model=FakePlanner(self.plan), clock=lambda: datetime.fromtimestamp(START_NOW, timezone.utc) + later)
        return OwnedChild()

    def test_the_phone_card_source_reads_the_shown_plan_card(self):
        self.boot()
        self.press("send_text", text="hi")
        self.assertTrue(until(lambda: "pong" in [r.text for r in self.view().rows]))
        card = self.open_card()
        rows = self.host._starts._ui[1].__self__._cards  # the rows of the LocalService the start object is bound to
        got = phone_card_source.card_for_reply(rows, rows[0]["reply_to"], talk_redact.redact)
        self.assertEqual((got.card_id, got.card_class, got.title, got.secret), (card, "plan", "Tarif defteri", False))

    # -- AC2WIRE1RL3: the day question, the 21:30 summary and a work start in one built service ------------------

    def talk_rows(self, prefix):
        return [r.text for r in self.view().rows if str(r.entry_id).startswith(prefix)]

    def ask_day(self):
        """Ask at the Predator's window -> only the day text of the empty journal came, and no brain turn."""
        before = self.talk_rows("voice:")
        got = self.press("send_text", text="Bugün ne yaptın?")
        self.assertNotIsInstance(got, port.Refusal)
        self.assertIsNone(got.entry_id)  # answered at once: no turn to wait for
        self.assertEqual(self.talk_rows("voice:"), [*before, day_summary.EMPTY])

    def test_day_question_neither_becomes_nor_cancels_a_waiting_start(self):
        self.boot()
        deny_list(self, self.root)
        self.press("card_tap", card_id=self.open_card(), choice="approve")  # no usage reading: the approved run waits
        self.assertTrue(until(lambda: self.host._starts.waiting()))
        waiting, children = self.host._starts.waiting(), len(self.intake.calls)
        self.ask_day()
        self.host._starts._pump()
        self.assertEqual((self.host._starts.waiting(), len(self.intake.calls), self.work.calls), (waiting, children, []))
        known_usage(self)  # the wait is over: the same run starts, once
        self.assertTrue(until(lambda: self.work.calls), self.host._starts.waiting())
        self.assertIn(waiting[0][0], self.work.calls[0])
        self.assertEqual((len(self.work.calls), len(self.intake.calls)), (1, children))

    def test_open_start_card_does_not_swallow_the_day_question(self):
        known_usage(self)
        self.boot()
        deny_list(self, self.root)
        card = self.open_card()
        self.ask_day()
        self.assertEqual((self.view().open_cards, len(self.intake.calls), self.work.calls), (frozenset({card}), 1, []))
        self.assertNotIn("pong", [r.text for r in self.view().rows])
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.assertTrue(until(lambda: self.work.calls), [r.text for r in self.view().rows])

    def test_day_summary_line_and_a_waiting_start_leave_each_other_alone(self):
        self.boot()
        deny_list(self, self.root)
        self.press("card_tap", card_id=self.open_card(), choice="approve")
        self.assertTrue(until(lambda: self.host._starts.waiting()))
        put_brief(self.root, ITEM)
        self.assertIsNone(self.host._starts.start(ITEM, "Bugün ne yaptın?"))  # a second card, titled like the question
        self.assertTrue(until(lambda: self.view().open_cards))
        cards, waiting, children = self.view().open_cards, self.host._starts.waiting(), len(self.intake.calls)
        self.host._p["wall"] = lambda: START_NOW + 37_800  # 11:00 -> 21:30 local, for the summary only
        for _ in range(2):
            self.host._day_tick()
        self.host._starts._pump()
        lines = [x["text"] for x in self.host._log.read() if str(x.get("key")).startswith("reply:daysum-")]
        self.assertEqual((lines, self.host._counts["day_tick_errors"]), ([day_summary.EMPTY], 0))
        self.assertEqual((self.view().open_cards, self.host._starts.waiting(), len(self.intake.calls), self.work.calls),
                         (cards, waiting, children, []))
        self.assertNotIsInstance(self.press("card_tap", card_id=next(iter(cards)), choice="reject"), port.Refusal)
        self.assertTrue(until(lambda: not self.view().open_cards))
        self.assertEqual(self.host._starts.waiting(), waiting)

    # -- AC2USE1: what FUJOBS1 met on the first real way ------------------------------------------------------------

    def texts(self):
        return [r.text for r in self.view().rows]

    def approve(self, row=0):
        """Başlat and "yap" on one row -> its run id."""
        card = self.open_card(row)
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.assertTrue(until(lambda: not self.view().open_cards))
        return f"item-{self.view().remaining_ids[row]}"

    def failed_start(self, **kw):
        """An approved run whose process could not be started -> its row id."""
        known_usage(self)
        self.boot(work=NoStart(), **kw)
        run = self.approve()
        self.assertTrue(until(lambda: any("başlatılamadı" in t for t in self.texts())), self.texts())
        self.assertIn("“Tarif defteri” başlatılamadı: işlem başlatılamadı.", self.texts())
        self.assertEqual((len(self.work.failed), self.work.calls), (1, []))
        return run[5:]

    def modes(self):
        return [c["--mode"] for c in self.intake.calls]

    def test_a_failed_start_can_be_started_again(self):
        item_id = self.failed_start()
        (self.root / "talk" / "state" / "work_briefs" / f"{item_id}.json").unlink()  # the plan is approved: no brief is read again
        self.assertNotIsInstance(self.press("remaining_start", item_id=item_id), port.Refusal)
        self.assertTrue(until(lambda: self.work.calls), self.texts())
        self.assertIn(f"item-{item_id}", self.work.calls[0])
        self.assertEqual((self.modes(), self.view().open_cards), (["intake", "approve"], frozenset()))  # approved once, asked once

    def test_neg_a_failed_start_never_runs_twice(self):  # CK10
        def change(mode, facts):
            return {"end": "already_taken"} if mode in ("intake", "show") and "approve" in self.modes() else facts  # the ledger of a building run
        item_id = self.failed_start(intake=IntakeLaunch(change), own={})
        self.host._work._poll = 0.01  # the end of a run's child is seen at once
        key, gate, got = self.own["key"], threading.Barrier(8), []

        def start(over_http):
            gate.wait(10)
            got.append(self.ask(key, net_server.LOOPBACK, "remaining_start", item_id=item_id) if over_http
                       else self.press("remaining_start", item_id=item_id))
        threads = [threading.Thread(target=start, args=(n % 2 == 0,)) for n in range(8)]
        for step in (threading.Thread.start, threading.Thread.join):
            for thread in threads:
                step(thread)
        self.assertEqual(len(got), 8)
        self.assertTrue(until(lambda: self.work.calls), self.texts())
        self.press("remaining_start", item_id=item_id)  # and once more while it runs
        self.assertTrue(until(lambda: not self.host._starts._busy))
        self.host._starts._pump()
        self.assertEqual((len(self.work.calls), self.host._work.live_count(), self.host._starts.waiting()), (1, 1, ()))
        self.assertEqual(self.modes().count("approve"), 1)
        self.assertEqual(self.view().open_cards, frozenset())
        # F7: the retry used the kept run up. After that job ended, "Başlat" asks the ledger, it does not queue the run again
        self.assertEqual(self.host._starts._kept, {})
        self.work.children[-1].close()
        self.assertTrue(until(lambda: self.host._work.live_count() == 0))
        asked = len(self.modes())
        self.assertNotIsInstance(self.press("remaining_start", item_id=item_id), port.Refusal)
        self.assertTrue(until(lambda: not self.host._starts._busy))
        self.host._starts._pump()
        self.assertEqual(self.modes()[asked:], ["intake", "show"])
        self.assertTrue(any("bu iş daha önce alınmış" in t for t in self.texts()), self.texts())
        self.assertEqual((len(self.work.calls), self.host._starts.waiting()), (1, ()))

    # -- AC2USE1FIX F1: a yes whose answer is lost; the ledger (the real one here) is asked, once ------------------------

    UNKNOWN = "“Tarif defteri” başlatılmadı: onayın alınıp alınmadığı bilinmiyor. “Başlat” iş kaydına yeniden sorar."
    AGAIN = "“Tarif defteri” için yanıtın kaydedilmedi; plan kartı yeniden açıldı."
    TAKEN = "bu iş daha önce alınmış"

    def losing(self, own=None, **ways):
        """Boot over a real ledger; ways: per mode, how its next children end. "after": done, then no report; "before": died
        before it did anything; "live": done, but it never ends and reports nothing; "incomplete": done, told as incomplete;
        "run" and "plan_hash": done, but the report names another one; "expired": done, eight days later (the plan is over)."""
        known_usage(self)
        self.argvs = []

        def launch(argv):
            if argv[3] == job_sources.DIALOG_CODE:  # AC7WIRE1: the text of the plan card; it is no way of these tests
                return self.real_intake(argv)
            args = dict(zip(argv[4::2], argv[5::2]))
            self.argvs.append(argv)
            way = ways[args["--mode"]].pop(0) if ways.get(args["--mode"]) else "answer"
            child = OwnedChild(live=way == "live")
            if way != "before":
                self.real_intake(argv, later=timedelta(days=8 if way == "expired" else 0))
            if way not in ("answer", "expired"):
                Path(args["--report"]).unlink(missing_ok=True)
            if way == "incomplete":
                Path(args["--report"]).write_text(json.dumps({"end": "tasks_incomplete"}), encoding="utf-8")
            if way in ("run", "plan_hash"):
                told = {"end": "approved", "run": args["--run"], "plan_hash": args["--plan-hash"]}
                told[way] = told[way][:-1] + ("0" if told[way][-1] != "0" else "1")
                Path(args["--report"]).write_text(json.dumps(told), encoding="utf-8")
            return child
        patch = mock.patch.object(service_host, "INTAKE_WAIT_S", 0.05)  # of the ticking test clock
        patch.start()
        self.addCleanup(patch.stop)
        self.boot(intake=launch, own=own)
        self.host._work._poll = 0.01  # the end of a run's child is seen at once
        self.memory, _core, self.run_id = self.real_ledger()

    def asked(self, *modes):
        """How often a child of one of these modes was started."""
        return sum(argv[argv.index("--mode") + 1] in modes for argv in self.argvs)

    def yes(self):
        """Başlat, then "yap" -> the tapped card."""
        card = self.open_card()
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        return card

    def said_it(self, words):
        self.assertTrue(until(lambda: any(words in t for t in self.texts())), self.texts())
        self.assertTrue(until(lambda: not self.host._starts._busy and not self.host._starts._tapping))

    def once(self):
        """The run was started exactly once, and nothing waits to start it again."""
        self.assertTrue(until(lambda: self.work.calls), self.texts())
        self.assertTrue(until(lambda: not self.host._starts._busy and not self.host._starts._tapping))
        self.host._starts._pump()
        self.assertEqual((len(self.work.calls), self.host._starts.waiting(), self.host._starts._unsure, self.host._starts._kept),
                         (1, (), {}, {}))
        self.assertIn(self.run_id, self.work.calls[0])

    def plan_hashes(self):
        return [p["plan_hash"] for e in self.memory.work_events(self.run_id) if "plan" in (p := json.loads(e.payload_json))]

    def test_neg_a_late_answer_never_starts_a_run_twice(self):
        self.losing(approve=["live"])
        card = self.yes()
        self.once()  # the ledger said yes
        approve = next(argv for argv in self.argvs if "approve" in argv)
        args = dict(zip(approve[4::2], approve[5::2]))
        Path(args["--report"]).write_text(json.dumps({"end": "building", "run": args["--run"], "plan_hash": args["--plan-hash"],
                                                      "session": "s1"}), encoding="utf-8")  # the answer comes now
        self.host._starts._pump()
        self.assertIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.assertEqual(self.host._starts.tap(card, "approve").reason, "unknown card")
        self.work.children[-1].close()
        self.assertTrue(until(lambda: self.host._work.live_count() == 0))
        self.press("remaining_start", item_id=self.item())
        self.said_it(self.TAKEN)
        self.once()

    def test_neg_a_yes_that_lands_after_the_fresh_card_starts_one_run(self):
        self.losing(approve=["before"])
        first = self.yes()
        self.said_it(self.AGAIN)
        self.real_intake(next(argv for argv in self.argvs if "approve" in argv))  # the first yes lands late after all
        self.assertIs(self.memory.latest_work_run(self.run_id).state, RunState.BUILDING)
        self.assertEqual(self.work.calls, [])  # nobody read it: nothing starts by itself
        (fresh,) = self.view().open_cards
        self.assertNotEqual(fresh, first)
        self.assertNotIsInstance(self.press("card_tap", card_id=fresh, choice="approve"), port.Refusal)
        self.once()

    def test_neg_a_refused_yes_after_a_lost_one_says_why_and_shows_no_further_card(self):
        self.losing(approve=["before", "expired"], check=["answer", "expired"])
        self.yes()
        self.said_it(self.AGAIN)
        (fresh,) = self.view().open_cards
        self.assertNotIsInstance(self.press("card_tap", card_id=fresh, choice="approve"), port.Refusal)
        self.said_it("“Tarif defteri” onayı işlenemedi: onay iş kaydına işlenemedi.")
        self.assertEqual(sum(self.AGAIN in t for t in self.texts()), 1)
        self.assertEqual((self.work.calls, self.host._starts.waiting(), self.view().open_cards, self.host._starts._unsure),
                         ([], (), frozenset(), {}))

    def test_neg_a_yes_over_a_no_that_landed_late_says_so_and_starts_nothing(self):
        self.losing(approve=["before"])
        self.yes()
        self.said_it(self.AGAIN)
        approve = next(argv for argv in self.argvs if "approve" in argv)
        self.real_intake(["reject" if part == "approve" else part for part in approve])
        self.assertIs(self.memory.latest_work_run(self.run_id).state, RunState.CANCELLED)
        (fresh,) = self.view().open_cards
        self.assertNotIsInstance(self.press("card_tap", card_id=fresh, choice="approve"), port.Refusal)
        self.said_it("“Tarif defteri” onayı işlenemedi: ")
        self.assertEqual((self.work.calls, self.host._starts.waiting(), self.view().open_cards, self.host._starts._unsure),
                         ([], (), frozenset(), {}))
        self.assertNotIsInstance(self.press("remaining_start", item_id=self.item()), port.Refusal)
        self.assertTrue(until(lambda: self.view().open_cards), self.texts())  # a new plan, a new card

    def test_neg_a_failed_read_starts_nothing_and_says_so(self):
        for lost, read in (("after", "before"), ("live", "after"), ("incomplete", "live"), ("after", "run"), ("after", "plan_hash")):
            with self.subTest(lost=lost, read=read):
                self.losing(approve=[lost], check=[read, read])
                self.yes()
                self.said_it(self.UNKNOWN)
                for asked in (1, 2):
                    self.assertEqual((self.work.calls, self.host._starts.waiting(), self.view().open_cards), ([], (), frozenset()))
                    self.assertEqual((self.asked("check"), self.asked("intake", "show"), self.asked("approve")), (asked, 1, 1))
                    self.assertNotIsInstance(self.press("remaining_start", item_id=self.item()), port.Refusal)
                    self.assertTrue(until(lambda: not self.host._starts._busy))
                self.once()  # the third read answered: the yes was there
                self.assertFalse([t for t in self.texts() if self.TAKEN in t])
                self.host.stop(5.0)

    def test_a_lost_answer_after_the_write_starts_the_run(self):
        for lost in ("after", "live", "incomplete"):
            with self.subTest(lost=lost):
                self.losing(approve=[lost])
                self.yes()
                self.once()
                self.assertEqual((self.asked("check"), self.asked("approve"), self.view().open_cards), (1, 1, frozenset()))
                self.host.stop(5.0)

    def test_a_lost_answer_before_the_write_keeps_the_card_open(self):
        for choice in ("approve", "reject"):
            with self.subTest(choice=choice):
                self.losing(approve=["before"])
                first = self.yes()
                self.said_it(self.AGAIN)
                self.assertIs(self.memory.latest_work_run(self.run_id).state, RunState.AWAITING_APPROVAL)
                (fresh,) = self.view().open_cards
                self.assertEqual(self.host._starts._asked[fresh][:2], (self.run_id, self.plan_hashes()[0]))  # the same plan
                self.assertEqual((self.work.calls, self.asked("check"), len(self.plan_hashes())), ([], 1, 1))
                self.assertIsInstance(self.press("card_tap", card_id=first, choice="approve"), port.Refusal)
                self.assertNotIsInstance(self.press("card_tap", card_id=fresh, choice=choice), port.Refusal)
                if choice == "approve":
                    self.once()
                else:
                    self.assertTrue(until(lambda: self.memory.latest_work_run(self.run_id).state is RunState.CANCELLED))
                    self.assertTrue(until(lambda: self.run_id[5:] not in self.host._starts._unsure))
                    self.assertTrue(until(lambda: not self.host._starts._tapping))
                    self.assertNotEqual(self.open_card(), fresh)  # a new plan is asked for
                    self.assertEqual(self.work.calls, [])
                self.host.stop(5.0)

    def test_neg_both_windows_press_start_after_an_unknown_yes_and_one_run_starts(self):  # CK10
        self.losing(own={}, approve=["after"], check=["before"])
        self.yes()
        self.said_it(self.UNKNOWN)
        item_id, key, gate, got = self.item(), self.own["key"], threading.Barrier(8), []

        def start(over_http):
            gate.wait(10)
            got.append(self.ask(key, net_server.LOOPBACK, "remaining_start", item_id=item_id) if over_http
                       else self.press("remaining_start", item_id=item_id))
        threads = [threading.Thread(target=start, args=(n % 2 == 0,)) for n in range(8)]
        for step in (threading.Thread.start, threading.Thread.join):
            for thread in threads:
                step(thread)
        self.assertEqual(len(got), 8)
        self.once()
        self.assertEqual(self.asked("approve"), 1)

    def test_stop_cancels_a_queued_job(self):
        self.boot(own={})  # no usage reading: an approved job waits
        run = self.approve()
        for local in (True, False):
            self.assertTrue(until(lambda: [j["id"] for j in self.view().jobs["queued"]] == [run]), repr(self.view().jobs))
            self.assertIs(self.view().jobs["queued"][0]["stoppable"], True)
            if local:
                self.assertNotIsInstance(self.press("stop_job", job_id=run), port.Refusal)
            else:
                registry = self.host._registry
                other = registry.pair(registry.issue_code(START_NOW), "Nitro", START_NOW)
                self.assertEqual(self.ask(other.key, TAIL, "stop_job", job_id=run), (200, None))
            self.assertEqual((self.host._starts.waiting(), self.view().jobs.get("queued", ())), ((), ()))
            self.assertEqual(self.texts().count("“Tarif defteri” sıradan çıkarıldı; hiç başlamadı."), 1 if local else 2)
            self.press("remaining_start", item_id=run[5:])  # still approved: Başlat puts it back, without a new card
            self.assertTrue(until(self.host._starts.waiting), self.texts())
        self.assertEqual((self.modes(), self.work.calls), (["intake", "approve"], []))

    def test_neg_stop_of_a_queued_job_leaves_the_others(self):  # CK10
        self.boot(own={}, names=("Tarif defteri", "Ses kuyruğu"))
        first, second = self.approve(0), self.approve(1)
        self.assertTrue(until(lambda: len(self.view().jobs["queued"]) == 2), repr(self.view().jobs))
        registry = self.host._registry
        nitro = registry.pair(registry.issue_code(START_NOW), "Nitro", START_NOW).key
        gate, got = threading.Barrier(8), []

        def stop(over_http):
            gate.wait(10)
            if over_http:
                got.append(self.ask(nitro, TAIL, "stop_job", job_id=first)[1] is None)
            else:
                got.append(not isinstance(self.press("stop_job", job_id=first), port.Refusal))
        threads = [threading.Thread(target=stop, args=(n % 2 == 0,)) for n in range(8)]
        for step in (threading.Thread.start, threading.Thread.join):
            for thread in threads:
                step(thread)
        self.assertEqual((len(got), got.count(True)), (8, 1))
        for odd in ("item-" + "0" * 16, first, first[5:], second + "-2", second[:-1]):
            self.assertIsInstance(self.press("stop_job", job_id=odd), port.Refusal, odd)
        self.assertEqual([w[0] for w in self.host._starts.waiting()], [second])
        self.assertEqual([j["id"] for j in self.view().jobs["queued"]], [second])

    def test_the_running_row_has_the_title_of_the_job(self):
        self.boot()
        self.approve()
        self.assertTrue(until(lambda: self.view().jobs["queued"]), repr(self.view().jobs))
        queued = self.view().jobs["queued"][0]["title"]
        known_usage(self)
        self.host._starts._next = 0.0
        self.assertTrue(until(lambda: self.host._starts._pump() or self.view().jobs["running"]), repr(self.view().jobs))
        row, = self.view().jobs["running"]
        self.assertEqual((row["title"], queued.partition(" · ")[0]), ("Tarif defteri", "Tarif defteri"))

    def test_a_short_write_is_tried_again(self):
        known_usage(self)
        self.boot()
        self.approve()
        self.assertTrue(until(lambda: self.view().jobs["running"]), repr(self.view().jobs))
        real, seen = job_sources.work_inbox.append, []
        for words, row in ((["short write"], local_service._FIX_STORED), (["too many"], local_service._FIX_FULL)):
            def append(root, run_id, fix_id, text):
                seen.append(fix_id)
                return job_sources.Refused(words.pop()) if words else real(root, run_id, fix_id, text)
            seen.clear()
            with mock.patch.object(job_sources.work_inbox, "append", append):
                self.press("send_text", text="düzelt: başlık")
                self.assertTrue(until(lambda: row in self.texts()), self.texts())
            self.assertEqual((len(seen), len(set(seen))), (2 if row == local_service._FIX_STORED else 1, 1))

    # -- JOBFAULTS1: the faults of the first-use trial (FUJOBS1 A to E) ------------------------------------------

    def runs_made(self):
        return [argv for argv in self.work.calls if "run" in argv]

    def test_neg_a_second_start_makes_no_second_run(self):  # B
        item_id = self.failed_start(own={})
        (self.root / "talk" / "state" / "work_briefs" / f"{item_id}.json").unlink()  # the planner could not be asked again
        registry = self.host._registry
        nitro = registry.pair(registry.issue_code(START_NOW), "Nitro", START_NOW).key
        self.assertNotIsInstance(self.press("remaining_start", item_id=item_id), port.Refusal)
        self.assertTrue(until(self.runs_made), self.texts())
        for _again in range(2):  # the run is alive: Start from his window and from the other one starts nothing more
            self.press("remaining_start", item_id=item_id)
            self.ask(nitro, TAIL, "remaining_start", item_id=item_id)
            self.assertTrue(until(lambda: not self.host._starts._busy))
            self.host._starts._pump()
        self.assertEqual((len(self.runs_made()), self.host._work.live_count(), self.host._starts.waiting()), (1, 1, ()))
        self.assertIn(f"item-{item_id}", self.runs_made()[0])
        self.assertEqual(self.modes(), ["intake", "approve"])  # one plan, one yes

    def test_neg_a_stop_in_the_moment_of_the_start_stops_exactly_one_thing(self):  # C, CK10
        for local in (True, False):
            with self.subTest(local=local):
                unknown = mock.patch.object(service_host.work_usage, "read_usage", return_value=())
                unknown.start()  # no usage reading: an approved job waits
                self.addCleanup(mock.patch.stopall)
                self.boot(own={})
                run = self.approve()
                self.assertTrue(until(lambda: [j["id"] for j in self.view().jobs.get("queued", ())] == [run]), repr(self.view().jobs))
                starts, cancels = self.host._starts, []
                real = starts.cancel

                def cancel(run_id, starts=starts, real=real, cancels=cancels):
                    known_usage(self)  # the window saw it waiting; before the cancel gets there the queue starts it
                    starts._next = 0.0
                    starts._pump()
                    cancels.append(real(run_id))
                    return cancels[-1]
                with mock.patch.object(starts, "cancel", cancel):
                    if local:
                        self.assertNotIsInstance(self.press("stop_job", job_id=run), port.Refusal)
                    else:
                        registry = self.host._registry
                        nitro = registry.pair(registry.issue_code(START_NOW), "Nitro", START_NOW).key
                        self.assertEqual(self.ask(nitro, TAIL, "stop_job", job_id=run), (200, None))
                self.assertEqual([getattr(c, "reason", c) for c in cancels], ["not_waiting"])  # it was no longer in the queue
                self.assertEqual(len(self.runs_made()), 1)
                row, = self.view().jobs["running"]  # the one thing: the run it became is being stopped, as a running one is
                self.assertEqual((row["id"], row["title"], row["state"]), (starts.running(run), "Tarif defteri", "durduruluyor"))
                self.assertEqual((starts.waiting(), self.view().jobs.get("queued", ())), ((), ()))
                self.assertNotIn("“Tarif defteri” sıradan çıkarıldı; hiç başlamadı.", self.texts())  # it did start
                starts._next = 0.0
                starts._pump()
                self.assertEqual(len(self.runs_made()), 1)  # and nothing starts it again
                self.assertEqual(self.host.stop(5.0), "stopped")

    def test_neg_a_stop_of_a_run_the_view_no_longer_shows_waiting_stops_its_job(self):  # JOBFAULTS1FIX F1, CK10
        for local in (True, False):
            with self.subTest(local=local):
                mock.patch.object(service_host.work_usage, "read_usage", return_value=()).start()  # an approved job waits
                self.addCleanup(mock.patch.stopall)
                self.boot(own={})
                run = self.approve()
                self.assertTrue(until(lambda: [j["id"] for j in self.view().jobs.get("queued", ())] == [run]), repr(self.view().jobs))
                known_usage(self)  # his press names the waiting run; before it gets there the pump starts it
                starts = self.host._starts
                starts._next = 0.0
                starts._pump()
                self.assertTrue(until(lambda: self.view().jobs.get("queued", ()) == () and self.view().jobs["running"]))  # built again
                with mock.patch.object(starts, "cancel", side_effect=AssertionError("it waits no more")):
                    if local:
                        self.assertNotIsInstance(self.press("stop_job", job_id=run), port.Refusal)
                    else:
                        registry = self.host._registry
                        nitro = registry.pair(registry.issue_code(START_NOW), "Nitro", START_NOW).key
                        self.assertEqual(self.ask(nitro, TAIL, "stop_job", job_id=run), (200, None))
                row, = self.view().jobs["running"]
                self.assertEqual((row["id"], row["title"], row["state"]), (starts.running(run), "Tarif defteri", "durduruluyor"))
                self.assertEqual((len(self.runs_made()), starts.waiting()), (1, ()))
                self.assertIsInstance(self.press("stop_job", job_id="item-" + "0" * 16), port.Refusal)  # a run nobody started
                self.assertEqual(self.host.stop(5.0), "stopped")

    def test_a_waiting_job_can_be_stopped(self):  # C
        self.boot(own={})  # no usage reading: an approved job waits
        run = self.approve()
        registry = self.host._registry
        nitro = registry.pair(registry.issue_code(START_NOW), "Nitro", START_NOW).key
        for count, local in ((1, True), (2, False)):
            self.assertTrue(until(lambda: [j["id"] for j in self.view().jobs["queued"]] == [run]), repr(self.view().jobs))
            with mock.patch.object(self.host._starts, "running", side_effect=AssertionError("a waiting job is no running one")):
                if local:
                    self.assertNotIsInstance(self.press("stop_job", job_id=run), port.Refusal)
                else:
                    self.assertEqual(self.ask(nitro, TAIL, "stop_job", job_id=run), (200, None))
            self.assertEqual((self.host._starts.waiting(), self.view().jobs.get("queued", ())), ((), ()))
            self.assertEqual(self.texts().count("“Tarif defteri” sıradan çıkarıldı; hiç başlamadı."), count)  # and it says so
            self.assertIsInstance(self.press("stop_job", job_id=run), port.Refusal)  # out of the queue: nothing left to stop
            self.press("remaining_start", item_id=run[5:])
            self.assertTrue(until(self.host._starts.waiting), self.texts())
        self.assertEqual((self.runs_made(), self.host._work.live_count()), ([], 0))  # it never ran

    def test_a_running_job_keeps_its_title(self):  # E
        self.boot()
        run = self.approve()
        self.assertTrue(until(lambda: self.view().jobs["queued"]), repr(self.view().jobs))
        self.assertEqual(self.view().jobs["queued"][0]["title"].partition(" · ")[0], "Tarif defteri")
        known_usage(self)
        self.host._starts._next = 0.0
        self.assertTrue(until(lambda: self.host._starts._pump() or self.view().jobs["running"]), repr(self.view().jobs))
        row, = self.view().jobs["running"]
        self.assertEqual(row["title"], "Tarif defteri")
        self.assertNotIn(run, row["title"])
        self.assertEqual(self.host._starts.running(run), row["id"])  # the queue knows which job the run became
        self.assertIsNone(self.host._starts.running("item-" + "0" * 16))

    def test_neg_every_queue_answer_has_a_turkish_text(self):  # A
        """The words the queue can answer are read out of its source: a new one without a text is red, and so is an answer
        in a form that this test cannot read (JOBFAULTS1FIX F5)."""
        plain = {("_ask", "check()"), ("_text", "value if type(value) is str and value else fallback"),
                 ("waiting", "tuple((Waiting(run_id, self._reason) for run_id in self._waiting))"), ("pump", "tuple(done)"),
                 ("pump", "self._hold()"), ("_launch", "got"),  # no word of its own: a job id, or a word that is read where it is made
                 ("_hold", "gate.reason"), ("_hold", "memory.rule_id"), ("_launch", "reason"), ("_launch", "getattr(got, 'reason', None)"),
                 ("_known", "type(gate.state) is str and gate.state in _LINE_STATES.values() and "
                            "all((type(pct) is float and 0 <= pct <= 100 for pct in (gate.usage_pct, gate.line_pct)))")}

        def missing(source):
            hold, said, unread = set(), set(), set()

            def words(node, where):
                """The words an expression can be; one that is neither readable nor in `plain` is unread."""
                name = getattr(getattr(node, "func", None), "id", getattr(getattr(node, "func", None), "attr", ""))
                if (where, ast.unparse(node)) in plain:
                    return set()
                if isinstance(node, ast.Constant) and type(node.value) in (str, bool, type(None)):
                    return {node.value} if type(node.value) is str else set()  # HOSTPACK1: another constant is unread
                if isinstance(node, ast.IfExp):
                    return words(node.body, where) | words(node.orelse, where)
                if isinstance(node, ast.BoolOp):
                    return set().union(*(words(v, where) for v in node.values))
                if name in ("Refused", "_text") and node.args and not node.keywords:  # a starred argument is unread by itself
                    return set().union(*(words(arg, where) for arg in node.args))
                unread.add((where, ast.unparse(node)))
                return set()
            for top in ast.walk(ast.parse(source)):
                if not isinstance(top, ast.FunctionDef):
                    continue
                into = hold if top.name == "_hold" else said
                given = {id(name) for node in ast.walk(top) if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.NamedExpr))
                         for to in getattr(node, "targets", None) or [node.target] for name in ast.walk(to)}
                for node in ast.walk(top):
                    # HOSTPACK1: a name of `plain` that a loop, a "with", an "except" or a "case" gives its value is unread
                    bound = {getattr(node, part, None) for part in ("name", "rest")} if not isinstance(node, ast.FunctionDef) else set()
                    if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Store) and id(node) not in given:
                        bound = {ast.unparse(node)}
                    unread.update((top.name, "bound: " + to) for to in bound if type(to) is str and ("reason" in to or to == "got"))
                    if isinstance(node, ast.Return) and node.value is not None:
                        into |= words(node.value, top.name)
                    elif isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) in ("Refused", "_text", "setattr"):
                        into |= words(node, top.name)
                    elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.NamedExpr)):
                        for to, value in reasons(node):
                            found = words(value, top.name)
                            (hold if "._reason" in to else into).update(found)
            self.assertTrue(unread or len(hold) >= 4 and len(said) >= 6, (hold, said))
            return unread | {w for w in hold if w not in service_host._HOLD and not w.startswith("mem.")} | (said - set(service_host._WHY))

        def reasons(node):
            """What is assigned to self._reason, which waiting() answers with through _HOLD, or to a local `reason`."""
            for target in getattr(node, "targets", None) or [node.target]:
                pairs = [(target, node.value)]
                if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple) and "*" not in ast.unparse(node):
                    pairs = zip(target.elts, node.value.elts)
                for to, value in pairs:
                    if value is not None and "reason" in ast.unparse(to):
                        yield ast.unparse(to), value
        source = Path(work_queue.__file__).read_text(encoding="utf-8")
        self.assertEqual(missing(source), set())
        for old, new in (('Refused("not_waiting")', 'Refused("brand_new")'), ('return "slots_full"', 'return "brand_new"'),
                         ('"start_failed"', '"brand_new"'), ('Refused("queue_full")', 'Refused("brand_new")')):
            self.assertIn(old, source)
            self.assertEqual(missing(source.replace(old, new)), {"brand_new"}, old)
        loaded = 'reason = getattr(got, "reason", None)'
        for old, new, want in (  # JOBFAULTS1FIX F5
                ('return "slots_full"', 'return "slots_full" if room else "brand_new"', "brand_new"),
                ('return "slots_full"', 'return "brand_new" if room else "slots_full"', "brand_new"),
                ('return "slots_full"', 'return room or "brand_new"', ("_hold", "room")),
                ('return "slots_full"', 'return room', ("_hold", "room")),
                ('return "slots_full"', 'return WORDS[0]', ("_hold", "WORDS[0]")),
                ('return "slots_full"', 'return f"{room}"', ("_hold", "f'{room}'")),
                ('Refused("not_waiting")', 'Refused(word)', ("cancel", "word")),
                ('Refused("not_waiting")', 'Refused(*word)', ("cancel", "*word")),
                ('Refused("not_waiting")', 'Refused(reason=word)', ("cancel", "Refused(reason=word)")),
                ('Refused("queue_full")', 'Refused("queue_full" if run_id else "brand_new")', "brand_new"),
                ('"start_failed"', 'word', ("_launch", "word")),
                ('self._reason = None  #', 'self._reason = "brand_new"  #', "brand_new"),
                ('self._reason = None  #', 'self._reason = word  #', ("cancel", "word")),
                ('self._reason = None  #', 'self._reason = "queue_full"  #', "queue_full"),
                ('self._reason = None  #', 'setattr(self, "_reason", word)  #', ("cancel", "setattr(self, '_reason', word)")),
                ('self._reason = None  #', '(self._reason, *_) = ("brand_new", 1)  #', ("cancel", "('brand_new', 1)")),
                ('if type(gate) is Refused else None', 'if type(gate) is Refused else "brand_new"', "brand_new"),
                ('_text(memory.rule_id,', '_text(memory.rule_id if live else "brand_new",', "brand_new"),
                ('_text(reason,', '_text(reason or "brand_new",', "brand_new"),
                ('getattr(got, "reason", None)', 'getattr(got, "reason", "brand_new")', ("_launch", "getattr(got, 'reason', 'brand_new')")),
                ('return "slots_full"', 'return "slots_full" if room else 42', ("_hold", "42")),  # HOSTPACK1, CDX F3
                ('return "slots_full"', 'return 1.0 if room else "slots_full"', ("_hold", "1.0")),
                *((loaded, new, ("_launch", "bound: " + name)) for name, new in (  # HOSTPACK1, CDX F4
                    ("reason", 'for reason in ("brand_new",): pass'), ("reason", 'for _n, reason in enumerate(got): pass'),
                    ("got", 'for got in (Refused("not_waiting"),): pass'), ("reason", '_all = [reason for reason in got]'),
                    ("reason", 'with got as reason: pass'), ("self._reason", 'for self._reason in got: pass'),
                    ("reason", "match got:\n                case reason: pass")))):
            with self.subTest(new=new):
                self.assertIn(old, source)
                self.assertIn(want, missing(source.replace(old, new)))
        for word in ("bad run id", "waiting", "started", "queue_full", "not_waiting", "start_error", "start_failed"):
            self.assertIn(word, service_host._WHY)
        for word, text in service_host._HOLD.items():
            self.assertTrue(type(text) is str and 5 < len(text) < 60 and word not in text, word)
        self.boot()
        line = self.host._starts._line
        for why in ("mem.unknown", "mem.low_disk", *service_host._HOLD):
            self.assertNotIn(why, line(NS(run_id="item-" + "0" * 16, reason=why)))

    def test_every_start_answer_has_a_turkish_text(self):
        """Every refusal word that the code of a start can return is read out of the source: one without a text is red."""
        def said(node):
            """The words an expression can be: a literal, or either side of "a if x else b" and "a or b"."""
            if isinstance(node, ast.Constant):
                return {node.value} if type(node.value) is str else set()
            parts = (node.body, node.orelse) if isinstance(node, ast.IfExp) else node.values if isinstance(node, ast.BoolOp) else ()
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_text":  # the queue's fallback word
                parts = node.args[1:]
            return set().union(*map(said, parts))

        def words(module, *skip, only=None, names=(), parts=()):
            """The words of the refusals (and of what is assigned to one of `names`) in a module, or only in one of its classes."""
            found, tops = set(), ast.parse(Path(module.__file__).read_text(encoding="utf-8")).body
            for top in tops:
                if only not in (None, getattr(top, "name", "")):
                    continue
                for part in top.body if isinstance(top, ast.ClassDef) else [top]:
                    if getattr(part, "name", "") in skip or parts and getattr(part, "name", "") not in parts:
                        continue
                    for node in ast.walk(part):
                        if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in (
                                "Refused", "_refused", "_refuse") and node.args:
                            found |= said(node.args[0])
                        elif isinstance(node, ast.Assign) and {getattr(t, "attr", getattr(t, "id", "")) for t in node.targets} & set(names):
                            found |= said(node.value)
                        elif names and isinstance(node, ast.Return) and getattr(part, "name", "") in ("_child", "_report", "_turns") and node.value:
                            found |= said(node.value)
            self.assertTrue(found, module)
            return found
        pressed = words(service_host, only="WorkStarts") | {"unknown_item"}
        # Left out: a run's own later answers, and what only making a card can answer (said as "not_shown").
        later = ("correct", "recover", "detail")
        # PROJRESUME2: the click on a cut run is no start of a card; each of its words has a text here or in RESUME_WHY
        going_on = ("_cut_facts", "resume_trial", "resume")
        resumed = set().union(*(words(job_sources, only="WorkRuns", parts=(name,)) for name in going_on))
        resumed |= words(job_sources, only="write_trial") | words(job_sources, only="_put_trial")
        self.assertLessEqual({"not_cut", "once", "busy", "closed", "trial_taken", "io"}, resumed)
        self.assertEqual(resumed - set(service_host._WHY) - set(job_sources.RESUME_WHY), set())
        self.assertEqual(set(job_sources.RESUME_WHY) - resumed, set())
        for word, text in job_sources.RESUME_WHY.items():
            self.assertTrue(type(text) is str and 5 < len(text) < 120 and word not in text, word)
        told = (words(service_host, "_line", only="WorkStarts", names=("why",)) - pressed - {""}) | {"closed"}  # "": already said
        told |= set(work_intake.ENDS) - {"done", "approved"}
        told |= words(job_sources, *later, *going_on, only="WorkRuns", names=("_bad",)) | words(work_queue, "cancel") | words(talk_card_source)
        told |= words(card_flow, "_create") | words(talk_card, "create") | words(talk_card_store)
        told |= set(re.findall(r'Refusal\("(\w+)"', Path(contract_dialog.__file__).read_text(encoding="utf-8"))) | {"dialog_timeout"}
        for known in ("started", "waiting", "busy", "closed", "no_jobs", "start_error", "start_failed", "not_available", "timeout", "no_report"):
            self.assertIn(known, told)
        self.assertEqual(told - set(service_host._WHY), set())
        self.assertEqual(pressed - set(local_service._START_TEXTS), set())
        for word, text in (*service_host._WHY.items(), *local_service._START_TEXTS.items()):
            self.assertTrue(type(text) is str and 5 < len(text) < 120 and word not in text, word)
        self.assertEqual(service_host._why("brand_new"), "beklenmeyen bir hata oldu")  # never the raw word
        # and the window gets it: each word that "Başlat" can be answered with leaves its sentence in the talk
        self.boot()
        item_id = self.item()
        for word in sorted(pressed - {"unknown_item", "unknown card", "bad_tap"}):
            with mock.patch.object(self.host._starts, "start", return_value=job_sources.Refused(word)):
                self.assertEqual(self.press("remaining_start", item_id=item_id).reason, word)
            self.assertIn(local_service._START_TEXTS[word], self.texts())
        with mock.patch.object(self.host._starts, "start", return_value=job_sources.Refused("brand_new")):
            self.press("remaining_start", item_id=item_id)
        self.assertEqual(self.texts()[-1], local_service._START_TEXTS["not_available"])


class CommandHostTest(test_shell_card.Base):
    """CARDSHELL1 on service_host.build with the broker the service makes itself: the brain tool's client asks over the
    service's box and the card is tapped at the Predator's window (local) or over the gate (remote). Only the start is fake."""

    boot, view, press = StartHostTest.boot, StartHostTest.view, StartHostTest.press

    def setUp(self):
        super().setUp()
        self.spawn = test_shell_card.EnvSpawn()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, name, value in ((service_host.cmd_run, "_spawn_owned", lambda *a, **kw: self.spawn(*a, **kw)),
                                    (service_host.dora_screen, "DENY_PATH", write_list(Path(tmp.name), SYNTH))):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def start(self, **more):
        self.boot(**more, starts=lambda *args: service_host._work_starts(*args, spawn=self.intake, sense=room, every=0.01,
                                                                 command_every=0.01))
        self.box = self.root / "talk" / "state" / "command_box"
        self.assertTrue(until(self.box.is_dir))
        # the first round answers what it finds as "restarted": ask only after it
        self.assertTrue(until(lambda: self.starts()._commands._ready))

    def starts(self):
        return self.host._starts

    def ask(self, command="Write-Output ok"):
        """The tool process's side on a thread; its answer lands in self.answer."""
        self.answer, stop = [], threading.Event()
        client = card_command.make_client(str(self.box), clock=lambda: 999.0 if stop.is_set() else 0.0,
                                          sleep=lambda _s: stop.wait(0.01))
        asker = threading.Thread(target=lambda: self.answer.append(client(command, "powershell", self.wd)))
        asker.start()
        self.addCleanup(asker.join, 10.0)
        self.addCleanup(stop.set)

    def card(self):
        self.assertTrue(until(lambda: self.view().open_cards), self.texts())
        card_id, = self.view().open_cards
        return card_id

    def texts(self):
        return [row.text for row in self.view().rows]

    def test_no_card_no_run(self):
        self.start()
        self.ask()
        card_id = self.card()
        self.assertTrue(any("Write-Output ok" in text and self.wd in text for text in self.texts()), self.texts())
        self.assertEqual((self.spawn.calls, self.answer), ([], []))
        self.assertNotIsInstance(self.press("card_tap", card_id=card_id, choice="reject"), port.Refusal)
        self.assertTrue(until(lambda: self.answer))
        self.assertEqual((self.answer, self.spawn.calls), ([card_command.Refused("rejected")], []))
        self.assertTrue(until(lambda: not self.starts()._tapping))
        self.assertEqual(self.intake.calls, [])  # a command is no plan: its rejection starts no ledger process

    def test_approved_command_runs_once(self):
        self.start()
        self.ask()
        card_id = self.card()
        self.assertNotIsInstance(self.press("card_tap", card_id=card_id, choice="approve"), port.Refusal)
        self.assertTrue(until(lambda: self.answer and any("Komut çalıştı ve bitti." in t for t in self.texts())))
        self.assertEqual(self.answer, [card_command.Answer("exit code 0\n[stdout]\nok\n[stderr]\n")])
        self.press("card_tap", card_id=card_id, choice="approve")  # a second tap, after the end
        self.assertTrue(until(lambda: not self.starts()._tapping))
        self.assertEqual(len(self.spawn.calls), 1)
        until(lambda: not os.listdir(self.box))  # card_command._answer drops the ask and then the mark just after the answer
        self.assertEqual(os.listdir(self.box), [])

    def test_a_remote_window_and_the_phone_key_cannot_approve(self):
        self.start()
        self.ask()
        card_id = self.card()
        h = Harness(self, service=self.host._service)
        for name in ("nitro", "phone"):
            _device, key = h.pair(name)
            status, body = h.ask(req("POST", "/command", wire.encode_command(
                port.Command("card_tap", card_id=card_id, choice="approve")), key=key))
            self.assertEqual((status, wire.decode_command_response(body)[0].reason), (200, "local_only"), name)
        self.assertEqual((self.spawn.calls, self.answer, set(self.view().open_cards)), ([], [], {card_id}))
        # and the window on the PC still can: the refused try spent nothing
        self.press("card_tap", card_id=card_id, choice="approve")
        self.assertTrue(until(lambda: self.answer))
        self.assertEqual(len(self.spawn.calls), 1)

    def held(self):
        """A child that runs until released; .running is set, with its thread, once somebody waits for it."""
        test = self

        class Held(FakeChild):
            running, release, idents = threading.Event(), threading.Event(), []

            def wait(self, timeout=None):
                self.idents.append(threading.get_ident())
                self.running.set()
                self.release.wait(30.0)
                return super().wait(timeout)

            def kill_tree(self):
                self.release.set()
                return super().kill_tree()
        child = Held(b"ok", b"", 0)
        test.addCleanup(child.release.set)
        self.spawn = test_shell_card.EnvSpawn(child)
        return child

    def test_run_is_off_the_service_thread(self):
        child = self.held()
        self.start()
        self.ask()
        self.press("card_tap", card_id=self.card(), choice="approve")  # returns although the command never ends by itself
        self.assertTrue(child.running.wait(10.0))
        self.assertNotIn(threading.get_ident(), child.idents)
        self.assertNotIsInstance(self.press("send_text", text="merhaba"), port.Refusal)  # the service still works
        self.assertTrue(until(lambda: any("merhaba" in text for text in self.texts())))
        self.assertEqual(self.answer, [])
        child.release.set()
        self.assertTrue(until(lambda: self.answer))
        self.assertIs(type(self.answer[0]), card_command.Answer)

    def test_taps_at_once_from_both_windows_run_it_once(self):
        self.start()
        self.ask()
        card_id, gate = self.card(), threading.Barrier(6)
        h = Harness(self, service=self.host._service)
        _device, key = h.pair()
        raw = req("POST", "/command", wire.encode_command(port.Command("card_tap", card_id=card_id, choice="approve")), key=key)

        def tap(remote):
            gate.wait(10.0)
            h.ask(raw) if remote else self.press("card_tap", card_id=card_id, choice="approve")
        threads = [threading.Thread(target=tap, args=(n == 0,)) for n in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20.0)
        self.assertTrue(until(lambda: self.answer))
        self.assertEqual(len(self.spawn.calls), 1)
        self.assertIs(type(self.answer[0]), card_command.Answer)

    def test_a_secret_in_the_output_is_withheld(self):
        self.spawn = test_shell_card.EnvSpawn(FakeChild(GH.encode(), b"", 0))
        self.start()
        self.ask()
        self.press("card_tap", card_id=self.card(), choice="approve")
        self.assertTrue(until(lambda: self.answer))
        self.assertEqual(self.answer, [card_command.Answer(
            "exit code 0\n[output withheld (40 bytes read): it was cut, is not plain text or did not pass the privacy screen]")])

    def closed(self, card_id, reason):
        """The card is closed in the Predator's window and in a remote one, and a late tap runs nothing."""
        self.assertTrue(until(lambda: self.answer and not self.view().open_cards), self.texts())
        self.assertEqual(self.answer, [card_command.Refused(reason)])
        h = Harness(self, service=self.host._service)
        _device, key = h.pair("nitro")
        _status, body = h.ask(req("GET", "/view?since=0", key=key))
        for view in (self.view(), wire.decode_view(body)[2]):
            self.assertEqual([row.buttons for row in view.rows if row.card_id == card_id and row.buttons], [])
            self.assertEqual(tuple(view.open_cards), ())
        self.press("card_tap", card_id=card_id, choice="approve")
        self.assertTrue(until(lambda: not self.starts()._tapping))
        self.assertEqual((self.spawn.calls, self.intake.calls), ([], []))

    def test_neg_the_card_of_a_dead_asker_is_closed(self):
        alive = [True]
        patcher = mock.patch.object(card_command, "alive", lambda _pid, _born: alive[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.start()
        self.ask()
        card_id = self.card()
        alive[0] = False
        self.closed(card_id, "withdrawn")

    def test_neg_the_card_of_an_ask_that_ran_out_is_closed(self):
        self.start()
        self.ask()
        card_id = self.card()
        job = self.starts()._commands._job
        job.until = float("-inf")  # its 240 s are over
        self.closed(card_id, "expired")

    def test_an_ask_left_over_at_a_start_shows_no_card(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(os.path.realpath(tmp.name))
        box = root / "talk" / "state" / "command_box"
        box.mkdir(parents=True)
        for number, mark in ((1, True), (2, False)):
            ref = f"cmd-{number:032x}"
            (box / f"{ref}.ask.json").write_text(json.dumps({
                "v": 1, "id": ref, "command": "Write-Output ok", "shell": "powershell", "folder": self.wd,
                "pid": os.getpid(), "born": card_command.born_of(os.getpid())}), encoding="utf-8")
            if mark:
                (box / f"{ref}.run").write_bytes(b"")
        self.start(root=root)
        said = [json.loads((box / f"cmd-{n:032x}.out.json").read_text(encoding="utf-8")) for n in (1, 2)]
        self.assertEqual(["unknown_outcome" in str(said[0]), "restarted" in str(said[1])], [True, True], said)
        self.assertEqual((tuple(self.view().open_cards), self.spawn.calls), ((), []))

    def test_stopping_the_service_ends_the_command(self):
        child = self.held()
        self.start()
        self.ask()
        self.press("card_tap", card_id=self.card(), choice="approve")
        self.assertTrue(child.running.wait(10.0))
        self.host.stop(5.0)
        self.assertTrue(child.release.is_set())  # only kill_tree sets it here
        self.assertTrue(until(lambda: self.answer))
        self.assertEqual(self.answer, [card_command.Refused("unknown_outcome")])

    def test_the_service_root_and_the_own_store_are_no_working_folder(self):
        self.start()
        own = Path.home() / ".jarvis"
        broker = service_host._command_broker(self.root, self.root / "talk" / "state", lambda: START_NOW, lambda: 0.0)
        self.assertEqual(broker._roots, [str(self.root), str(own)])
        self.wd = str(self.root / "talk")
        self.ask()
        self.assertTrue(until(lambda: self.answer))
        self.assertEqual((self.answer, set(self.view().open_cards)), ([card_command.Refused("cwd_forbidden")], set()))


class CommandRowTest(StartCase):
    """The rows of a command card never may leave the PC, in any state."""

    def rows_of(self, commands):
        starts = self.make(commands=commands)
        for state in ("PENDING", "APPROVED", "REJECTED", "EXPIRED", "FAILED"):
            starts._show({"kind": "approval_card", "who": "jarvis", "card_id": "c1", "state": state,
                          "text": f"command cmd-{1:032x}\n{'0' * 64}\n\nhello"})
        return [(row["state"], row["secret"]) for row in self.rows]

    def test_every_state_of_a_command_row_is_secret(self):
        commands = NS(seen=mock.Mock(), poll=lambda *_a: None, close=lambda: None)
        want = [(s, True) for s in ("PENDING", "APPROVED", "REJECTED", "EXPIRED", "FAILED")]
        self.assertEqual(self.rows_of(commands), want)
        self.assertEqual([call.args for call in commands.seen.call_args_list],
                         [(f"cmd-{1:032x}", "c1", state) for state, _secret in want])

    def test_the_card_ends_as_the_run_did(self):
        for done in (True, False):
            with self.subTest(done=done):
                commands = NS(seen=mock.Mock(), poll=lambda *_a: None, close=lambda: None,
                              approve=lambda *_a, done=done: card_command.Outcome(done, "x"))
                self.assertIs(self.make(commands=commands)._command("r", "d"), done)

    def test_only_the_row_of_the_card_that_ended_is_closed(self):
        commands = NS(seen=mock.Mock(), poll=lambda *_a: None, close=lambda: None)
        starts = self.make(commands=commands)
        starts._command_ended("c1")  # no command card was shown yet
        for ended, want in (("c2", ["PENDING"]), ("c1", ["PENDING", "EXPIRED"])):
            with self.subTest(ended):
                self.rows.clear()
                starts._show({"kind": "approval_card", "who": "jarvis", "card_id": "c1", "state": "PENDING",
                              "text": f"command cmd-{1:032x}\n{'0' * 64}\n\nhello"})
                starts._command_ended(ended)
                self.assertEqual([row["state"] for row in self.rows], want)

    def test_a_rejected_command_card_ends_its_tap_cleanly(self):
        starts = self.make(commands=NS(seen=mock.Mock(), poll=lambda *_a: None, close=lambda: None))
        starts._tapping.add("c1")
        with mock.patch.object(starts, "_flow", NS(tap=lambda _tap: NS(verdict="rejected", reason=""))), \
                mock.patch.object(starts, "_reject") as reject:
            starts._tap("c1", "reject", 1)  # raises when it looks for a plan
        self.assertEqual((reject.call_args_list, starts._tapping), ([], set()))

    def test_without_the_command_part_such_a_row_is_secret_too(self):
        self.assertEqual({secret for _state, secret in self.rows_of(None)}, {True})
@contextlib.contextmanager
def held_file(path):
    """A third program holds this one file: it can be read, and neither written nor removed."""
    write, unlink = Path.write_bytes, Path.unlink

    def held(real):
        def call(target, *args, **kw):
            if target == path:
                raise PermissionError(13, "held")
            return real(target, *args, **kw)
        return call
    with mock.patch.object(Path, "write_bytes", held(write)), mock.patch.object(Path, "unlink", held(unlink)):
        yield path


class PhoneTapTest(StartCase):
    """WorkStarts.phone_tap: the press of a Telegram button, on the same reserve and the same card flow as the window."""

    @staticmethod
    def ask(card_id, choice="approve", **over):
        return {"id": "tg.7", "card_id": card_id, "choice": choice, "origin": "phone", **over}

    def phone(self, starts, card, choice="approve"):
        """What the phone hears of one press: "not taken" when phone_tap refuses it, else the one answer."""
        go, heard = starts.phone_tap(self.ask(card, choice), lambda _cid: "Haftalık plan", lambda: True), []
        if go is None:
            return "not taken"
        go(heard.append)
        self.assertTrue(until(lambda: heard), "no answer came")
        self.assertEqual(len(heard), 1)
        return heard[0]

    def test_neg_a_request_that_is_not_a_phone_press_is_refused(self):
        starts = self.make()
        card = self.card(starts)
        asked = []

        def title(card_id):
            asked.append(card_id)
            return "Haftalık plan"
        good = self.ask(card)

        class Same:  # equal to every text, and no text itself
            __hash__ = None

            def __eq__(self, _other):
                return True

            def __ne__(self, _other):
                return False
        word = type("Word", (str,), {})
        for odd in (None, [], "x", tuple(good.items()), NS(**good), self.ask(card, origin="pc"), self.ask(card, origin=None),
                    self.ask(card, origin=Same()), self.ask(card, origin=word("phone")), type("D", (dict,), {})(good),
                    self.ask(word(card)), self.ask(None), self.ask([card]), self.ask(b"card"),
                    self.ask(card, origin=["phone"]), {k: v for k, v in good.items() if k != "origin"}):
            with self.subTest(odd=str(odd)[:60]):
                self.assertIsNone(starts.phone_tap(odd, title, lambda: True))
        self.assertEqual((asked, self.runs.started), ([], []))
        self.assertIsNone(starts.tap(card, "approve"))  # nothing above used the card up

    def test_neg_a_card_without_a_phone_title_is_refused_and_stays_open(self):
        starts = self.make()
        card = self.card(starts)
        for title in (None, 0, True, b"x", ["x"]):
            with self.subTest(title=str(title)):
                self.assertIsNone(starts.phone_tap(self.ask(card), lambda _cid, title=title: title, lambda: True))

        def broken(_cid):
            raise RuntimeError("private")
        for port_of in (None, "x", broken, lambda: "Haftalık plan"):
            with self.subTest(title_of=str(port_of)[:40]):
                self.assertIsNone(starts.phone_tap(self.ask(card), port_of, lambda: True))
        self.assertEqual(self.runs.started, [])
        self.assertIsNone(starts.tap(card, "approve"))

    def test_neg_an_unknown_card_a_bad_choice_and_a_closed_host_are_refused(self):
        starts = self.make()
        card = self.card(starts)
        for odd in (self.ask("card-" + "0" * 32), self.ask(card, "yes"), self.ask(card, None), self.ask(card, ["approve"]),
                    self.ask([card]), self.ask(None)):
            with self.subTest(odd=str(odd)[:60]):
                self.assertIsNone(starts.phone_tap(odd, lambda _cid: "Haftalık plan", lambda: True))
        starts.close()
        self.assertIsNone(starts.phone_tap(self.ask(card), lambda _cid: "Haftalık plan", lambda: True))
        self.assertEqual(self.runs.started, [])

    def test_neg_a_verdict_that_is_no_decision_is_never_told_as_one(self):
        starts = self.make()
        card = self.card(starts)
        for verdict in ("refused", "failed", "", None):
            with self.subTest(verdict=str(verdict)), \
                    mock.patch.object(starts._flow, "tap",
                                      return_value=NS(verdict=verdict, reason="already resolved")) as flow:
                self.assertIsNone(self.phone(starts, card))
                self.assertEqual(flow.call_count, 1)
                self.assertIsNone(self.phone(starts, card))  # the card was given back: a second press reaches the flow
                self.assertEqual(flow.call_count, 2)

    def test_the_phone_is_the_source_the_card_flow_is_told(self):
        starts = self.make()
        card, entries = self.card(starts), []

        def tap(entry):
            entries.append(entry)
            return NS(verdict="rejected", reason="")
        with mock.patch.object(starts._flow, "tap", side_effect=tap):
            self.assertEqual(self.phone(starts, card, "reject"), ("rejected", "Haftalık plan", False))
        self.assertEqual([entry["source"] for entry in entries], ["telegram"])

    def test_neg_every_act_reads_the_switch_last(self):
        """Walks every place: two card sends and two presses, with the switch turned off in each wait before them."""
        from jarvis import talk_tg_out, talk_tg_wire
        from jarvis.telegram_client import Ok
        from tests.test_talk_tg_out import S, Clock, ports

        def walk(off_at=None):
            seen, on = [], [True]

            def child(mode, facts):  # the child that writes the answer to the ledger: its own, real switch read (F1, F8)
                if mode not in ("approve", "reject"):
                    return facts
                args = launch.calls[-1]
                note("start")  # process start, imports and database waits
                if not on[0]:  # the host's poll round (the live child test below proves the real one)
                    service_host._switch_off(Path(args[service_host.PHONE_SWITCH_FLAG]))
                seen.append("switch")
                if work_intake._phone_on({work_intake.PHONE_SWITCH: args[service_host.PHONE_SWITCH_FLAG]}):
                    note("decide")
                    return facts
                Path(args["--report"]).write_bytes(service_host.PHONE_OFF_REPORT)
                return None

            class Jobs:  # the sources of the real send job wrapper; its setup is a wait before the client (F2, F8)
                def begin(self, kind, title, stoppable=False, **_shown):  # the wrapper may pass what the window shows
                    return "job1"

                def sending(self, job_id):
                    note("job")

                def end(self, job_id, ok):
                    pass
            launch = IntakeLaunch(child)
            starts = self.make(intake=launch)
            cards = [self.card(starts), self.card(starts, f"{0:016x}")]
            resolve = starts._flow._store.resolve

            def note(name):
                on[0] = on[0] and len(seen) != off_at
                seen.append(name)

            def rows():
                got = starts.card_rows()
                note("rows")
                return got

            def switch():
                seen.append("switch")
                return on[0]

            def sent():
                note("send")
                return Ok({})

            def used(tap):  # the card file: its lock, its read and its write are the last wait before the ledger
                out = resolve(tap)
                note("used")
                return out
            log, client, _ = ports(sent, fault=lambda key: note("record") if key.startswith("attempt:card:") else None)
            phone = job_sources.PhoneSends(talk_tg_wire.Switched(client, switch), Jobs())
            talk_tg_out.step([], log, phone, Clock(), S, redact=talk_redact.redact, cards=talk_tg_wire.phone_cards(rows, switch))
            with mock.patch.object(starts._flow._store, "resolve", side_effect=used):
                for card, choice in zip(cards, ("reject", "approve")):
                    heard, go = [], starts.phone_tap(self.ask(card, choice), lambda cid: talk_tg_wire.allowed(
                        lambda: talk_tg_wire.phone_title(rows, cid), switch), lambda: talk_tg_wire.allowed(lambda: True, switch))
                    if go is not None:
                        go(heard.append)
                        self.assertTrue(until(lambda heard=heard: heard), "no answer came")
            return seen
        acts, whole = ("send", "decide"), walk()
        self.assertEqual([name for name in whole if name in acts], ["send", "send", "decide", "decide"])
        self.assertEqual({whole[n - 1] for n, name in enumerate(whole) if name in acts}, {"switch"}, whole)
        waits = [n for n, name in enumerate(whole) if name != "switch"]
        self.assertGreater(len(waits), 8)
        self.assertEqual((whole.count("job"), whole.count("start")), (2, 2))  # F8: both real steps are walked
        for n in waits:
            with self.subTest(off_at=n, wait=whole[n]):
                seen = walk(n)
                self.assertEqual(seen[:n + 1], whole[:n + 1])
                self.assertEqual([name for name in seen[n + 1:] if name in acts], [])

    def test_neg_a_switch_off_while_the_card_file_is_written_answers_no_plan(self):
        for choice, told in (("approve", "approved"), ("reject", "rejected")):
            with self.subTest(choice):
                starts, on, heard = self.make(), [True], []
                card, self.said[:] = self.card(starts), []
                resolve = starts._flow._store.resolve

                def used(tap, resolve=resolve, on=on):
                    out = resolve(tap)
                    on[0] = False
                    return out
                with mock.patch.object(starts._flow._store, "resolve", side_effect=used):
                    starts.phone_tap(self.ask(card, choice), lambda _cid: "Haftalık plan", lambda on=on: on[0])(heard.append)
                    self.assertTrue(until(lambda heard=heard: heard), "no answer came")
                self.assertEqual(heard, [None])
                self.assertEqual([c["--mode"] for c in self.intake.calls if c["--mode"] in ("approve", "reject")], [])
                self.assertEqual((self.runs.started, starts.waiting()), ([], ()))
                self.assertEqual(self.said, [StartHostTest.AGAIN])
                fresh = [row["card_id"] for row in starts.card_rows()]
                self.assertEqual((len(fresh), card in fresh), (1, False))
                self.assertEqual(self.phone(starts, fresh[0], choice), (told, "Haftalık plan", False))  # the switch is on again

    def test_a_phone_press_hands_the_child_its_switch_and_a_window_press_hands_none(self):
        """F1: the host and the child agree on the flag, the "on" bytes and the phone_off line; only a phone press gets a switch."""
        flag = service_host.PHONE_SWITCH_FLAG
        self.assertEqual((service_host.PHONE_ON, flag), (work_intake.PHONE_ON, work_intake.PHONE_SWITCH))
        self.assertEqual(service_host.PHONE_OFF_REPORT, (json.dumps({"end": "phone_off"}, ensure_ascii=True) + "\n").encode("ascii"))
        for choice, told in (("approve", "approved"), ("reject", "rejected")):
            with self.subTest(choice):
                starts, seen = self.make(), []
                cards = [self.card(starts), self.card(starts, f"{0:016x}")]

                def child(mode, facts, seen=seen):
                    if mode in ("approve", "reject"):
                        path = self.intake.calls[-1].get(flag)
                        seen.append((mode, path, path and Path(path).read_bytes()))
                    return facts
                self.intake.change = child
                self.assertEqual(self.phone(starts, cards[0], choice), (told, "Haftalık plan", False))
                self.assertEqual([(mode, on) for mode, _path, on in seen], [(choice, b"on")])
                self.assertFalse(Path(seen[0][1]).exists())  # the switch file does not outlive its child
                self.assertIsNone(starts.tap(cards[1], choice))
                self.assertTrue(until(lambda seen=seen: len(seen) == 2))
                self.assertEqual(seen[1], (choice, None, None))  # the PC needs no switch
                starts.close()

    def test_neg_a_child_that_found_the_switch_off_decides_nothing_and_the_stored_answer_is_taken_back(self):
        """F1 and F5: the child's phone_off line is no decision; the card file takes the stored answer back."""
        for choice, told in (("approve", "approved"), ("reject", "rejected")):
            with self.subTest(choice):
                starts = self.make()
                card = self.card(starts)

                def child(mode, facts):
                    if mode in ("approve", "reject") and child.off:
                        Path(self.intake.calls[-1]["--report"]).write_bytes(service_host.PHONE_OFF_REPORT)
                        return None
                    return facts
                child.off, self.intake.change = True, child
                self.assertIsNone(self.phone(starts, card, choice))
                self.assertEqual((self.runs.started, starts.waiting()), ([], ()))
                self.assertEqual(starts._store.cards[card].status, "TAKEN_BACK")
                fresh = [row["card_id"] for row in starts.card_rows()]
                self.assertEqual((len(fresh), card in fresh), (1, False))
                self.assertEqual(self.phone(starts, card, choice), "not taken")
                child.off = False
                self.assertEqual(self.phone(starts, fresh[0], choice), (told, "Haftalık plan", False))
                starts.close()

    def test_neg_a_switch_off_while_the_child_runs_empties_the_switch_file_the_child_reads(self):
        """F1: the host's own poll round, with a child that is alive: off in the window reaches the file the child reads."""
        starts, on, heard = self.make(), [True], []
        card = self.card(starts)

        def child(mode, facts):
            if mode != "approve":
                return facts
            self.intake.live = True  # this child stays alive and has written nothing yet
            return None
        self.intake.change = child
        starts.phone_tap(self.ask(card), lambda _cid: "Haftalık plan", lambda: on[0])(heard.append)
        self.assertTrue(until(lambda: self.intake.live and self.intake.children and self.intake.children[-1].live))
        args = self.intake.calls[-1]
        pairs = {work_intake.PHONE_SWITCH: args[service_host.PHONE_SWITCH_FLAG]}
        self.assertTrue(work_intake._phone_on(pairs))
        on[0] = False
        self.assertTrue(until(lambda: not Path(pairs[work_intake.PHONE_SWITCH]).exists()))
        self.assertFalse(work_intake._phone_on(pairs))
        self.assertEqual(heard, [])
        Path(args["--report"]).write_bytes(service_host.PHONE_OFF_REPORT)  # what the child says once it has read "off"
        self.intake.live = False
        self.intake.children[-1].close()
        self.assertTrue(until(lambda: heard))
        self.assertEqual((heard, self.runs.started, starts.waiting()), ([None], [], ()))
        self.assertEqual(starts._store.cards[card].status, "TAKEN_BACK")

    def test_neg_an_answer_the_ledger_refused_is_taken_back_in_the_card_file(self):
        """CLREV F2: ledger_refused, approval_refused and unknown_run leave no stored answer; no_report keeps it."""
        for choice in ("approve", "reject"):
            for end in ("ledger_refused", "approval_refused", "unknown_run"):
                with self.subTest(choice=choice, end=end):
                    starts = self.make()
                    card = self.card(starts)
                    self.intake.change = lambda mode, facts, c=choice, e=end: {**facts, "end": e} if mode == c else facts
                    self.assertIsNone(self.phone(starts, card, choice))
                    self.assertEqual(starts._store.cards[card].status, "TAKEN_BACK")
                    self.assertEqual((self.runs.started, starts.waiting()), ([], ()))
                    starts.close()
        starts = self.make()
        card = self.card(starts)
        self.intake.change = lambda mode, facts: None if mode == "reject" else facts
        self.assertIsNone(self.phone(starts, card, "reject"))
        self.assertEqual(starts._store.cards[card].status, "REJECTED")  # no_report: what the ledger holds is unknown

    def test_neg_a_refused_answer_after_a_lost_one_is_taken_back_too(self):
        """CLREV F1 (RBFIX): the first yes was lost (no_report), so the next one goes through the check; a refused end
        there leaves no stored answer either."""
        for end in ("ledger_refused", "approval_refused", "unknown_run"):
            with self.subTest(end=end):
                starts, ends = self.make(), [None]

                def child(mode, facts, ends=ends):
                    if mode == "approve":
                        return None if ends[0] is None else {**facts, "end": ends[0]}
                    return {**facts, "end": "still_waiting"} if mode == "check" else facts
                self.intake.change = child
                card = self.card(starts)
                self.assertIsNone(self.phone(starts, card))
                self.assertEqual(starts._store.cards[card].status, "APPROVED")  # lost: what the ledger holds is unknown
                self.assertTrue(until(lambda: [r for r in starts.card_rows() if r["card_id"] != card]), self.said)
                fresh, = [r["card_id"] for r in starts.card_rows()]
                ends[0] = end
                self.assertIsNone(self.phone(starts, fresh))
                self.assertEqual(starts._store.cards[fresh].status, "TAKEN_BACK")
                self.assertEqual((self.runs.started, starts.waiting()), ([], ()))
                starts.close()

    def test_neg_a_switch_file_that_cannot_be_written_takes_the_stored_answer_back(self):
        """CDX F6: no switch file, so no child and nothing in the ledger: the card file keeps no answer."""
        write = Path.write_bytes

        def held(path, data):
            if data == service_host.PHONE_ON:
                raise PermissionError(13, "held")
            return write(path, data)
        for choice in ("approve", "reject"):
            with self.subTest(choice):
                starts = self.make()
                card = self.card(starts)
                with mock.patch.object(Path, "write_bytes", held):
                    self.assertIsNone(self.phone(starts, card, choice))
                self.assertEqual([c["--mode"] for c in self.intake.calls if c["--mode"] in ("approve", "reject")], [])
                self.assertEqual(starts._store.cards[card].status, "TAKEN_BACK")
                self.assertEqual((self.runs.started, starts.waiting()), ([], ()))
                starts.close()
                self.intake.calls.clear()

    def test_neg_a_press_whose_child_never_started_is_undone(self):
        """CDX F2: the child of the decision was not started, so nothing reached the ledger: the card file keeps no answer."""
        def broken(_argv):
            raise OSError("private")
        for choice in ("approve", "reject"):
            for name, spawn in (("raises", broken), ("none", lambda _argv: None),
                                ("no child", lambda _argv: NS(alive=lambda: False)),
                                ("no close", lambda _argv: NS(alive=lambda: False, close=None)),
                                ("no alive", lambda _argv: NS(alive=None, close=lambda: None))):
                for press in (self.phone, lambda starts, card, choice: starts.tap(card, choice)):  # the phone, the window
                    with self.subTest(choice=choice, spawn=name, phone=press == self.phone):
                        starts = self.make()
                        card = self.card(starts)
                        starts._spawn_child, self.said[:] = spawn, []
                        self.assertIsNone(press(starts, card, choice))
                        self.assertTrue(until(lambda: self.said), "nothing was said")
                        self.assertTrue(until(lambda: starts._store.cards[card].status == "TAKEN_BACK"),
                                        starts._store.cards[card].status)
                        self.assertEqual((self.runs.started, starts.waiting()), ([], ()))
                        starts.close()

    def test_neg_a_close_between_the_tap_and_its_child_takes_the_stored_answer_back(self):
        """CDX F5: the card file holds the answer, then the host closes before the child starts: nothing reaches the ledger."""
        for choice in ("approve", "reject"):
            for press in (self.phone, lambda starts, card, choice: starts.tap(card, choice)):  # the phone, the window
                with self.subTest(choice=choice, phone=press == self.phone):
                    starts, stored = self.make(), []
                    card = self.card(starts)
                    report = starts._report

                    def closing(mode, *rest, starts=starts, card=card, stored=stored, report=report):
                        if mode in ("approve", "reject"):
                            stored.append(starts._store.cards[card].status)
                            starts.close()
                        return report(mode, *rest)
                    self.intake.calls.clear()
                    starts._report = closing
                    self.assertIsNone(press(starts, card, choice))  # the phone hears no decision
                    self.assertTrue(until(lambda: starts._store.cards[card].status == "TAKEN_BACK"),
                                    starts._store.cards[card].status)
                    self.assertEqual(stored, ["APPROVED" if choice == "approve" else "REJECTED"])  # it was in the card file
                    self.assertEqual([c for c in self.intake.calls if c["--mode"] in ("approve", "reject")], [])
                    self.assertEqual((self.runs.started, starts.waiting()), ([], ()))

    def test_neg_a_take_back_the_card_file_refuses_is_said(self):
        """CDX F5: the card file still holds the answer the ledger never got; the problem line names why."""
        for refusal, line in ((lambda *_a: talk_card.Outcome("REFUSED", "store_full"), "çok fazla açık kart var"),
                              (OSError("disk"), "kart kaydı okunamadı ya da yazılamadı")):
            with self.subTest(line):
                starts = self.make()
                card = self.card(starts)
                self.intake.change = lambda mode, facts: {**facts, "end": "ledger_refused"} if mode == "approve" else facts
                with mock.patch.object(starts._store, "take_back", side_effect=refusal):
                    self.assertIsNone(self.phone(starts, card))
                self.assertIn(f"Kart işlenemedi: {line}.", self.said)
                self.assertEqual((starts._store.cards[card].status, self.runs.started), ("APPROVED", []))
                starts.close()
        starts = self.make()  # a take-back that worked says no such line
        self.said.clear()
        card = self.card(starts)
        self.intake.change = lambda mode, facts: {**facts, "end": "ledger_refused"} if mode == "approve" else facts
        self.assertIsNone(self.phone(starts, card))
        self.assertEqual(starts._store.cards[card].status, "TAKEN_BACK")
        self.assertEqual([line for line in self.said if "Kart işlenemedi" in line], [])

    def held_switch(self, off_by, choice="approve", ends="still_waiting", left=None):
        """CDX F1: a third program holds the switch file, so it can be neither emptied nor removed. off_by(starts, on)
        sets the phone off; the live child of the decision must be ended before that returns. left: the bytes that child
        had written as its report. ends: what the ledger then says (None: that child leaves no report).
        Gives the start object, the card and what the phone heard; no child is left running."""
        starts, on, heard = self.make(), [True], []
        card = self.card(starts)

        def child(mode, facts):
            self.intake.live = mode == choice  # this child stays alive and has written no report yet
            if mode == choice:
                return None
            return facts if mode != "check" else None if ends is None else {**facts, "end": ends}
        self.intake.change = child
        starts.phone_tap(self.ask(card, choice), lambda _cid: "Haftalık plan", lambda: on[0])(heard.append)
        self.assertTrue(until(lambda: self.intake.children and self.intake.children[-1].live))
        proc, args = self.intake.children[-1], self.intake.calls[-1]
        with held_file(Path(args[service_host.PHONE_SWITCH_FLAG])) as path:
            if left is not None:
                Path(args["--report"]).write_bytes(left)
            closed = off_by(starts, on, proc)
            self.assertEqual(path.read_bytes(), service_host.PHONE_ON)  # the file itself still reads "on"
            self.assertTrue(closed, "the child that could still read on was not ended")
            self.assertTrue(until(lambda: heard), "no answer came")
        self.assertEqual(len(heard), 1)
        return starts, card, heard[0]

    @staticmethod
    def off_step(starts, on, proc):
        starts.phone_off()  # on[0] stays True: no poll round ends the child, only the off step itself
        return proc.closed.is_set()  # read right after the off returned, with no wait

    @staticmethod
    def off_poll(starts, on, proc):
        on[0] = False  # no phone_off() call: only the poll round of the decision sees it
        return proc.closed.wait(20)

    def checks(self):
        return [c["--mode"] for c in self.intake.calls].count("check")

    def fresh(self, starts, card):
        """The id of the card opened afresh after this one."""
        self.assertTrue(until(lambda: [r for r in starts.card_rows() if r["card_id"] != card]), self.said)
        return next(r["card_id"] for r in starts.card_rows() if r["card_id"] != card)

    def taken_back(self, off_by, choice="approve"):
        """The ended child had written nothing: the answer is taken back, and the PC can approve the fresh card."""
        starts, card, heard = self.held_switch(off_by, choice)
        self.assertEqual((heard, self.runs.started, starts.waiting()), (None, [], ()))
        self.assertEqual((starts._store.cards[card].status, self.checks()), ("TAKEN_BACK", 1))
        fresh = self.fresh(starts, card)
        self.intake.change, self.intake.live = lambda mode, facts: facts, False
        self.assertIsNone(starts.tap(fresh, "approve"))
        self.assertTrue(until(lambda: self.runs.started or starts.waiting()), self.said)
        self.assertEqual(starts._store.cards[fresh].status, "APPROVED")
        starts.close()

    def test_neg_an_off_that_cannot_empty_the_switch_file_ends_the_child_before_it_returns(self):
        self.taken_back(self.off_step)

    def test_neg_the_poll_that_cannot_empty_the_switch_file_ends_the_child(self):
        self.taken_back(self.off_poll)

    def test_neg_a_no_whose_child_was_ended_before_it_wrote_is_taken_back(self):
        for off_by in (self.off_step, self.off_poll):
            with self.subTest(off_by.__name__):
                self.taken_back(off_by, "reject")

    def test_neg_a_yes_in_the_ledger_whose_child_was_ended_is_kept_and_queued(self):
        """CLREV F1 (RBFIX2): the child had committed the yes and not yet written its report when it was ended."""
        for off_by, hears in ((self.off_step, ("approved", "Haftalık plan", False)), (self.off_poll, None)):
            with self.subTest(off_by.__name__):
                starts, card, heard = self.held_switch(off_by, ends="approved")
                self.assertEqual(heard, hears)
                self.assertTrue(until(lambda: self.runs.started or starts.waiting()), self.said)
                self.assertEqual((starts._store.cards[card].status, self.checks()), ("APPROVED", 1))
                self.assertEqual((starts.card_rows(), self.said), ([], []))  # no fresh card, no "not saved"
                self.assertEqual(starts._unsure, {})
                starts.close()

    def test_neg_a_ledger_that_cannot_say_after_the_child_was_ended_keeps_the_answer_and_is_asked_again(self):
        for off_by in (self.off_step, self.off_poll):
            for ends in ("not_known", None):
                with self.subTest(off_by=off_by.__name__, ends=ends):
                    self.said.clear()
                    starts, card, _heard = self.held_switch(off_by, ends=ends)
                    self.assertEqual((starts._store.cards[card].status, self.checks()), ("APPROVED", 1))
                    self.assertEqual((self.runs.started, starts.waiting(), starts.card_rows()), ([], (), []))
                    self.assertEqual(len(self.said), 1)
                    self.assertIn("iş kaydına yeniden sorar", self.said[0])
                    self.intake.change = lambda mode, facts: facts  # the ledger can be read again: the yes stands there
                    self.assertIsNone(starts.start(ITEM, "Tarif defteri"))
                    self.assertTrue(until(lambda: self.runs.started or starts.waiting()), self.said)
                    self.assertEqual([c["--mode"] for c in self.intake.calls][-2:], ["check", "check"])
                    starts.close()

    def test_neg_a_yes_to_a_plan_the_ledger_holds_as_rejected_is_taken_back(self):
        starts, card, heard = self.held_switch(self.off_step, ends="rejected")
        self.assertEqual((heard, self.runs.started, starts.waiting(), starts.card_rows()), (None, [], (), []))
        self.assertEqual((starts._store.cards[card].status, self.checks()), ("TAKEN_BACK", 1))

    def test_neg_a_no_whose_child_was_ended_ends_as_the_ledger_says(self):
        """The same class for a No: written, against a yes that stands, and unknown."""
        for ends, hears, status in (("rejected", ("rejected", "Haftalık plan", False), "REJECTED"),
                                    ("approved", None, "TAKEN_BACK"), ("not_known", None, "REJECTED"), (None, None, "REJECTED")):
            with self.subTest(ends=ends):
                self.said.clear()
                starts, card, heard = self.held_switch(self.off_step, "reject", ends)
                self.assertEqual((heard, starts._store.cards[card].status, self.checks()), (hears, status, 1))
                self.assertEqual((self.runs.started, starts.waiting(), starts.card_rows()), ([], (), []))
                self.assertEqual(["reddi kaydedilemedi" in line for line in self.said], [] if ends == "rejected" else [True])
                starts.close()

    def test_neg_a_report_the_ended_child_did_leave_is_its_answer_and_the_ledger_is_not_asked(self):
        def line(end):
            session = {"session": "s1"} if end == "building" else {}  # what the real child writes for each end
            return json.dumps({"end": end, "run": RUN, "plan_hash": HASH, **session}).encode()
        for choice, left, status in (("approve", service_host.PHONE_OFF_REPORT, "TAKEN_BACK"),
                                     ("reject", service_host.PHONE_OFF_REPORT, "TAKEN_BACK"),
                                     ("approve", line("building"), "APPROVED"), ("reject", line("rejected"), "REJECTED")):
            with self.subTest(choice=choice, status=status):
                starts, card, heard = self.held_switch(self.off_step, choice, "approved", left)
                self.assertEqual((starts._store.cards[card].status, self.checks()), (status, 0))
                self.assertEqual(heard is None, status == "TAKEN_BACK")
                if status == "TAKEN_BACK":
                    self.fresh(starts, card)
                starts.close()

    def test_a_switch_file_that_was_emptied_keeps_its_child(self):
        """CDX F1, the other side: an off that did empty the file ends no child; the child reads "off" itself."""
        starts, heard = self.make(), []
        card = self.card(starts)

        def child(mode, facts):
            if mode != "approve":
                return facts
            self.intake.live = True
            return None
        self.intake.change = child
        starts.phone_tap(self.ask(card), lambda _cid: "Haftalık plan", lambda: True)(heard.append)
        self.assertTrue(until(lambda: self.intake.live and self.intake.children and self.intake.children[-1].live))
        proc = self.intake.children[-1]
        starts.phone_off()
        self.assertFalse(proc.closed.is_set())
        self.assertFalse(Path(self.intake.calls[-1][service_host.PHONE_SWITCH_FLAG]).exists())
        Path(self.intake.calls[-1]["--report"]).write_text(json.dumps(
            {"end": "building", "run": self.intake.calls[-1]["--run"], "plan_hash": HASH, "session": "s1"}), encoding="utf-8")
        proc.live = False
        self.assertTrue(until(lambda: heard))
        self.assertEqual(heard, [("approved", "Haftalık plan", False)])  # a write that had begun: the accepted limit

    LONG_PLAN = " ".join(["a.py"] * 350)  # 1749 characters; its marked form ("a (.py)") is far over what a card shows

    def test_neg_a_plan_whose_marked_text_does_not_fit_a_card_is_shown_as_given_and_stays_at_the_pc(self):
        """CDX F7: the marked form is longer than the card may show; the PC card carries the given text, the phone none."""
        self.assertGreater(len(talk_tg_wire.card_text(self.LONG_PLAN)), card_flow.MAX_SHOWN)
        starts = self.make()
        self.intake.contract = self.LONG_PLAN
        card = self.card(starts)
        self.assertIn(self.LONG_PLAN, self.rows[-1]["text"])
        self.assertEqual(starts.card_rows(), [])
        self.assertEqual(talk_tg_wire.phone_cards(starts.card_rows, lambda: True)(), [])
        self.assertEqual(len(self.rows[-1]["text"]), 1872)  # the whole card text; marked it would be 2921
        title = functools.partial(talk_tg_wire.phone_title, starts.card_rows)  # what the host asks at a press
        self.assertIsNone(starts.phone_tap(self.ask(card), title, lambda: True))
        self.assertIsNone(starts.tap(card, "approve"))
        self.assertTrue(until(lambda: self.runs.started or starts.waiting()), self.said)  # approved: started or queued
        self.assertEqual(([c["--mode"] for c in self.intake.calls], self.said), (["intake", "approve"], []))
        self.assertEqual(starts._store.cards[card].status, "APPROVED")

    def test_a_plan_whose_marked_text_fits_keeps_the_marked_form_and_its_phone_card(self):
        starts = self.make()
        self.intake.contract = "a.py dosyası"
        card = self.card(starts)
        self.assertIn("a (.py) dosyası", self.rows[-1]["text"])
        self.assertEqual([row["card_id"] for row in starts.card_rows()], [card])
        self.assertEqual([c[0] for c in talk_tg_wire.phone_cards(starts.card_rows, lambda: True)()], [card])

    def test_neg_a_rejection_that_was_not_saved_is_not_told_as_rejected(self):
        """F3: the phone hears what the ledger write gave, as the PC does."""
        starts = self.make()
        card = self.card(starts)
        self.intake.change = lambda mode, facts: None if mode == "reject" else facts
        self.assertIsNone(self.phone(starts, card, "reject"))
        self.assertEqual([c["--mode"] for c in self.intake.calls if c["--mode"] == "reject"], ["reject"])

    def test_neg_a_card_past_its_end_is_no_row_for_the_phone(self):
        """F6: a card the store would refuse as expired is not sent to the phone."""
        now = [START_NOW]
        starts = self.make(wall=lambda: now[0])
        card = self.card(starts)
        now[0] = START_NOW + service_host.CARD_TTL_S - 1
        self.assertEqual([row["card_id"] for row in starts.card_rows()], [card])
        now[0] = START_NOW + service_host.CARD_TTL_S
        self.assertEqual(starts.card_rows(), [])

    def test_a_yes_whose_answer_was_lost_is_asked_for_though_the_switch_went_off_since(self):
        starts, on, heard = self.make(), [True], []
        card = self.card(starts)

        def lost(mode, facts):  # the yes is written, its report is not
            on[0] = on[0] and mode != "approve"
            return None if mode == "approve" else facts
        self.intake.change = lost
        starts.phone_tap(self.ask(card), lambda _cid: "Haftalık plan", lambda: on[0])(heard.append)
        self.assertTrue(until(lambda: heard), "no answer came")
        self.assertEqual([c["--mode"] for c in self.intake.calls][-2:], ["approve", "check"])
        self.assertTrue(until(lambda: self.runs.started or starts.waiting()), self.said)

    def test_the_switch_of_the_phone_says_nothing_about_a_press_at_the_pc(self):
        starts, heard = self.make(), []
        starts.phone_tap(self.ask(self.card(starts), "reject"), lambda _cid: "Haftalık plan", lambda: False)(heard.append)
        self.assertTrue(until(lambda: heard), "no answer came")  # and a fresh card is open
        self.assertIsNone(starts.tap(starts.card_rows()[0]["card_id"], "approve"))
        self.assertTrue(until(lambda: self.intake.calls[-1]["--mode"] == "approve"), self.said)

    def test_card_rows_are_copies_of_the_cards_shown_and_open(self):
        starts = self.make()
        card = self.card(starts)
        self.assertTrue(until(starts.card_rows))
        starts.card_rows()[0]["text"] = "x"
        self.assertEqual([(r["card_id"], r["text"], r["secret"]) for r in starts.card_rows()],
                         [(card, self.rows[-1]["text"], False)])
        self.assertIsNone(starts.tap(card, "reject"))
        self.assertTrue(until(lambda: self.rows[-1]["state"] != "PENDING"))
        self.assertEqual(starts.card_rows(), [])
        row = {**self.rows[0], "card_id": "card-" + "9" * 32}
        self.showing = False
        self.assertFalse(starts._show(row))
        self.assertEqual(starts.card_rows(), [])

        def answered(_kind, _row):  # answered in the window while it is being shown
            starts._open.discard(row["card_id"])
            return True
        with mock.patch.object(starts, "_tell", side_effect=answered):
            self.assertTrue(starts._show(row))
        self.assertEqual(starts.card_rows(), [])

    def test_race_the_window_and_the_phone_decide_one_card_once(self):
        """The second caller comes between the check and the act: the first press is held inside the card flow."""
        for first in ("pc", "phone"):
            with self.subTest(first=first):
                starts = self.make()
                card = self.card(starts)
                inside, go, calls, got = threading.Event(), threading.Event(), [], []
                real = starts._flow.tap

                def held(entry, calls=calls, inside=inside, go=go, real=real):
                    calls.append(entry["source"])
                    inside.set()
                    go.wait(10)
                    return real(entry)

                with mock.patch.object(starts._flow, "tap", side_effect=held):
                    if first == "pc":
                        self.assertIsNone(starts.tap(card, "approve"))
                        self.assertTrue(inside.wait(10))
                        self.assertEqual(self.phone(starts, card), "not taken")
                        go.set()
                    else:
                        decide = starts.phone_tap(self.ask(card), lambda _cid: "Haftalık plan", lambda: True)
                        self.assertEqual(starts._tapping, set())  # F4: a press that still waits its turn holds no card
                        self.assertEqual(calls, [])
                        decide(got.append)
                        self.assertTrue(inside.wait(10))
                        self.refused(starts.tap(card, "approve"), "busy")
                        self.assertEqual(self.phone(starts, card), "not taken")
                        self.assertEqual(got, [])
                        go.set()
                        self.assertTrue(until(lambda got=got: got))
                        self.assertEqual(got, [("approved", "Haftalık plan", False)])
                    self.assertTrue(until(lambda runs=self.runs: runs.started or starts.waiting()))
                self.assertEqual(calls, ["pc" if first == "pc" else "telegram"])
                self.assertIn(self.phone(starts, card), (None, "not taken"))  # a later press finds the card used
                self.assertEqual(len(self.runs.started) + len(starts.waiting()), 1)
                starts.close()

    def test_two_presses_are_decided_one_at_a_time_and_neither_holds_its_caller(self):
        starts = self.make()
        cards = [self.card(starts), self.card(starts, f"{0:016x}")]
        go, lock, now, most, order, got = threading.Event(), threading.Lock(), [], [], [], []

        def held(entry):
            with lock:
                now.append(1)
                most.append(len(now))
                order.append(entry["card_id"])
            go.wait(10)
            with lock:
                now.pop()
            return NS(verdict="rejected", reason="")
        with mock.patch.object(starts._flow, "tap", side_effect=held):
            for card in cards:  # both calls return while the first decision is still held
                starts.phone_tap(self.ask(card, "reject"), lambda _cid: "Haftalık plan", lambda: True)(got.append)
            self.assertTrue(until(lambda: order))
            self.assertEqual((got, len(order)), ([], 1))
            self.assertEqual(starts._tapping, {order[0]})  # F4: the press that waits its turn holds no card, so the PC is not "busy"
            go.set()
            self.assertTrue(until(lambda: len(got) == 2))
        self.assertEqual((most, sorted(order)), ([1, 1], sorted(cards)))

    def test_neg_a_press_that_waited_is_not_decided_once_the_phone_may_not_or_the_host_stopped(self):
        for stop in ("title", "halt"):
            with self.subTest(stop=stop):
                starts = self.make()
                cards = [self.card(starts), self.card(starts, f"{0:016x}")]
                go, titles, order, got = threading.Event(), ["Haftalık plan"], [], []

                def held(entry, order=order, go=go):
                    order.append(entry["card_id"])
                    go.wait(10)
                    return NS(verdict="rejected", reason="")
                with mock.patch.object(starts._flow, "tap", side_effect=held):
                    for n, card in enumerate(cards):
                        starts.phone_tap(self.ask(card, "reject"), lambda _cid, t=titles: t[0], lambda: True)(
                            lambda result, n=n, got=got: got.append((n, result)))
                        self.assertTrue(until(lambda: order))
                    if stop == "title":
                        titles[0] = None  # the switch went off, or the card closed at the PC
                    else:
                        starts._halt.set()  # what close() sets before it waits for the threads
                    go.set()
                    self.assertTrue(until(lambda: len(got) == 2))
                self.assertEqual(sorted(got), [(0, ("rejected", "Haftalık plan", False)), (1, None)])
                self.assertEqual(order, cards[:1])
                self.assertNotIn(cards[1], starts._tapping)

    def test_neg_a_press_with_no_thread_or_after_close_is_answered_and_gives_the_card_back(self):
        starts = self.make()
        card, heard = self.card(starts), []
        go = starts.phone_tap(self.ask(card, "reject"), lambda _cid: "Haftalık plan", lambda: True)
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")):
            go(heard.append)
        self.assertEqual((heard, card in starts._tapping), ([None], False))
        go = starts.phone_tap(self.ask(card, "reject"), lambda _cid: "Haftalık plan", lambda: True)  # free: taken again
        self.assertIsNotNone(go)
        self.assertIs(starts.close(), True)  # no thread that never began is waited for
        with mock.patch.object(starts._flow, "tap") as flow:
            go(heard.append)
        self.assertEqual((heard, card in starts._tapping, flow.call_count), ([None, None], False, 0))

    def test_neg_a_card_flow_that_raises_after_the_act_keeps_the_card_used(self):
        starts = self.make()
        card, real = self.card(starts), starts._flow.tap

        def broken(entry):
            real(entry)
            raise OSError("disk")
        with mock.patch.object(starts._flow, "tap", side_effect=broken):
            self.assertIsNone(self.phone(starts, card))  # told as stale: nobody knows what was done
        before = list(self.runs.started)
        self.assertIn(self.phone(starts, card), (None, "not taken"))
        self.assertEqual(self.runs.started, before)


class PhoneTapHostTest(unittest.TestCase):
    """AC8: a Telegram press on what service_host.build builds; only the Telegram client is a fake."""
    boot, view, press = StartHostTest.boot, StartHostTest.view, StartHostTest.press
    item, open_card = StartHostTest.item, StartHostTest.open_card

    def start(self, on=True, intake=None):
        from tests.test_talk_tg_card_in import press
        from tests.test_talk_tg_in import CHAT
        from tests.test_talk_tg_wire import FakeClient, Reader
        known_usage(self)
        self.tg_press, self.clients = press, []

        def make(getter, chat, *_a, **_kw):
            self.clients.append(FakeClient(getter, chat))
            return self.clients[-1]
        patch = mock.patch("jarvis.talk_tg_wire.telegram_client.TelegramClient", make)
        patch.start()
        self.addCleanup(patch.stop)
        self.boot(cfg={"telegram_live": True, "telegram_enabled": True, "telegram_chat": CHAT},
                  secret_reader=Reader(), phone_interval=0.01, intake=intake)
        self.press("send_text", text="hi")
        self.assertTrue(until(lambda: "pong" in [r.text for r in self.view().rows]))
        if on:
            self.assertNotIsInstance(self.press("phone_approve_on"), port.Refusal)
        return self.open_card()

    def tap(self, uid, data):
        for client in self.clients:
            client.updates.append(self.tg_press(uid, data, cid=f"cbq-{uid}"))
        self.assertTrue(until(lambda: any(m == "getUpdates" and b["offset"] > uid for c in self.clients for m, b in c.calls)),
                        "the press was never read")

    def told(self):
        return [b["text"] for c in self.clients for b in c.sends() if "telefondan" in b["text"]]

    def answer(self, uid):
        """The text the press with this update id was answered with."""
        def found():
            return [b["text"] for c in self.clients for m, b in list(c.calls)
                    if m == "answerCallbackQuery" and b["callback_query_id"] == f"cbq-{uid}"]
        self.assertTrue(until(found), f"press {uid} was never answered")
        self.assertEqual(len(found()), 1)
        return found()[0]

    def offers(self):
        """Every message with buttons the running phone loop sent."""
        return [b for c in self.clients for b in c.sends() if "reply_markup" in b]

    def steps(self, more=5):
        """Waits until the phone loop has made this many further whole steps."""
        end = self.host._counts["phone_steps"] + more
        self.assertTrue(until(lambda: self.host._counts["phone_steps"] >= end), "the phone loop stands still")

    def button(self, choice):
        """The callback data of this button, read from the message the running loop sent for the open card."""
        self.assertTrue(until(self.offers), "no message with buttons left")
        data = [b["callback_data"] for row in self.offers()[0]["reply_markup"]["inline_keyboard"] for b in row]
        return next(d for d in data if d.endswith(choice))

    def reader(self):
        """A separate process that answers each path it is given with what work_intake._phone_on reads there."""
        import subprocess
        code = ("import sys\nfrom jarvis import work_intake\nsys.stdin.reconfigure(encoding='utf-8')\n"
                "for line in sys.stdin:\n"
                "    on = work_intake._phone_on({work_intake.PHONE_SWITCH: line.rstrip('\\n')})\n"
                "    print('on' if on else 'off', flush=True)\n")
        proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                cwd=str(Path(__file__).resolve().parent.parent), encoding="utf-8")

        def end():
            proc.stdin.close()
            proc.wait(30)
            proc.stdout.close()
        self.addCleanup(end)

        def read(path):
            proc.stdin.write(path + "\n")
            proc.stdin.flush()
            return proc.stdout.readline().strip()
        return read

    def test_neg_the_off_step_empties_the_switch_file_before_it_returns_in_25_rounds(self):
        """CLREV F1: a separate process that reads with work_intake._phone_on right after the off returned reads "off".
        The poll is slowed (its next round comes long after the read), so the off step itself emptied the file; a
        poll round that does come in between only empties too, so load cannot fail this."""
        read, seen = self.reader(), []
        with mock.patch.object(service_host, "PHONE_POLL_S", 0.3):
            card = self.start()

            def child(mode, facts):
                if mode != "approve":
                    return facts
                self.intake.live = True  # this child stays alive and has written nothing yet
                return None
            self.intake.change = child
            for uid in range(100, 125):
                self.tap(uid, f"{card}:a")
                self.assertTrue(until(lambda: self.intake.live and self.intake.children[-1].live), "no child runs")
                args = self.intake.calls[-1]
                path = args[service_host.PHONE_SWITCH_FLAG]
                self.assertEqual(read(path), "on")
                self.assertNotIsInstance(self.press("phone_approve_off"), port.Refusal)
                seen.append(read(path))
                Path(args["--report"]).write_bytes(service_host.PHONE_OFF_REPORT)  # what the child says once it read "off"
                self.intake.live = False
                self.intake.children[-1].close()
                self.answer(uid)
                self.assertTrue(until(lambda: card not in self.view().open_cards and self.view().open_cards))
                card = next(iter(self.view().open_cards))
                self.assertNotIsInstance(self.press("phone_approve_on"), port.Refusal)
        self.assertEqual(seen, ["off"] * 25)
        self.assertEqual(self.work.calls, [])

    def held_off(self, ends):
        """The phone's yes, its switch file held, then the PC's off: the card. ends: what the ledger says after it."""
        card = self.start()

        def child(mode, facts):
            self.intake.live = mode == "approve"  # it stays alive and has written no report yet
            return None if mode == "approve" else {**facts, "end": ends} if mode == "check" else facts
        self.intake.change = child
        self.tap(100, f"{card}:a")
        self.assertTrue(until(lambda: self.intake.children and self.intake.children[-1].live), "no child runs")
        proc = self.intake.children[-1]
        with held_file(Path(self.intake.calls[-1][service_host.PHONE_SWITCH_FLAG])):
            self.assertNotIsInstance(self.press("phone_approve_off"), port.Refusal)
            self.assertTrue(proc.closed.is_set())
            self.answer(100)
        self.assertEqual([c["--mode"] for c in self.intake.calls].count("check"), 1)
        return card

    def test_neg_an_off_at_the_pc_while_the_switch_file_is_held_keeps_a_yes_the_ledger_holds(self):
        """CLREV F1 (RBFIX2) on what build builds."""
        card = self.held_off("approved")
        self.assertTrue(until(lambda: self.work.calls), [r.text for r in self.view().rows])
        self.assertNotIn(card, self.view().open_cards)
        self.assertEqual([r.text for r in self.view().rows if "kaydedilmedi" in r.text], [])

    def test_neg_an_off_at_the_pc_while_the_switch_file_is_held_reopens_a_plan_the_pc_can_approve(self):
        card = self.held_off("still_waiting")
        self.assertTrue(until(lambda: self.view().open_cards and card not in self.view().open_cards), "no fresh card")
        self.assertEqual(self.work.calls, [])
        self.intake.change = lambda mode, facts: facts
        self.intake.live = False
        self.assertNotIsInstance(self.press("card_tap", card_id=next(iter(self.view().open_cards)), choice="approve"), port.Refusal)
        self.assertTrue(until(lambda: self.work.calls), [r.text for r in self.view().rows])

    def test_neg_a_plan_too_long_in_its_marked_form_is_approved_at_the_pc_and_never_sent(self):
        """CDX F7 on what build builds: a card text of the review's 1879 characters; the phone is on and hears nothing."""
        intake = IntakeLaunch()
        intake.contract = PhoneTapTest.LONG_PLAN + " " + "b" * 6  # 1756 characters of plan under the 123 of the card's head
        card = self.start(intake=intake)
        self.assertEqual([len(row.text) for row in self.view().rows if intake.contract in row.text], [1879])
        self.steps()
        self.assertEqual(self.offers(), [])
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.assertTrue(until(lambda: self.work.calls), [r.text for r in self.view().rows])
        self.steps()
        self.assertEqual((self.offers(), self.told()), ([], []))

    def test_neg_a_switch_off_at_the_pc_while_the_card_file_is_written_approves_nothing(self):
        from jarvis.talk_tg_in import STALE
        card, store = self.start(), self.host._starts._flow._store
        resolve = store.resolve

        def used(tap):
            out = resolve(tap)
            self.assertNotIsInstance(self.press("phone_approve_off"), port.Refusal)
            return out
        with mock.patch.object(store, "resolve", side_effect=used):
            self.tap(100, f"{card}:a")
            self.assertEqual(self.answer(100), STALE)
        self.assertEqual((self.work.calls, self.told()), ([], []))
        self.assertTrue(until(lambda: self.view().open_cards and card not in self.view().open_cards), "no fresh card")

    def test_phone_tap_on_a_pc_only_card_is_refused(self):
        from jarvis.talk_tg_in import STALE
        card = self.start()
        starts, asked = self.host._starts, []
        real = starts.phone_tap

        def seen(request, *switches):
            asked.append((request["id"], request["card_id"], real(request, *switches)))
            return asked[-1][2]
        patch = mock.patch.object(starts, "phone_tap", side_effect=seen)
        patch.start()
        self.addCleanup(patch.stop)
        row = starts._rows[card]
        kind, _, rest = row["text"].partition(" ")
        self.assertEqual(kind, "plan")
        for uid, change in enumerate(({"text": "action_approval " + rest}, {"text": "job_gate " + rest}, {"secret": True}), 100):
            with self.subTest(change=str(change)[:40]):
                before = dict(row)
                row.update(change)
                self.tap(uid, f"{card}:a")
                self.assertEqual(self.answer(uid), STALE)
                self.assertEqual(asked[-1], (f"tg.{uid}", card, None))
                row.update(before)
                self.assertEqual((self.work.calls, self.told()), ([], []))
        self.assertEqual(len(asked), 3)
        self.assertIn(card, self.view().open_cards)

    def test_neg_a_press_with_the_switch_off_decides_nothing(self):
        card = self.start(on=False)
        self.steps()
        self.assertEqual(self.offers(), [])  # and no card leaves
        self.tap(7, f"{card}:a")
        self.assertEqual((self.work.calls, self.told()), ([], []))
        self.assertIn(card, self.view().open_cards)

    def test_neg_no_words_from_telegram_reach_the_switch(self):
        """LocalService.send cannot tell the window from a phone: Telegram has no path to it with these two names."""
        from tests.test_talk_tg_in import text
        self.start(on=False)
        inner, names = self.host._service._inner, []
        real = inner.send

        def send(command, *a, **kw):
            names.append(command.get("name"))
            return real(command, *a, **kw)
        with mock.patch.object(inner, "send", side_effect=send):
            for uid, words in enumerate(("phone_approve_on", "/phone_approve_on", '{"name": "phone_approve_on"}',
                                         "phone_approve_off"), 20):
                for client in self.clients:
                    client.updates.append(text(uid, words))
            self.assertTrue(until(lambda: any(m == "getUpdates" and b["offset"] > 23
                                              for c in self.clients for m, b in c.calls)))
            for uid, data in enumerate(("phone_approve_on", "phone_approve_on:a"), 30):
                self.tap(uid, data)
        self.assertEqual([n for n in names if n in ("phone_approve_on", "phone_approve_off")], [])
        self.assertIs(inner.phone_approve_on(), False)

    def test_replayed_press_decides_once(self):
        from jarvis.talk_tg_in import STALE
        card = self.start()
        for uid in (7, 8, 9):
            self.tap(uid, f"{card}:a")
        self.tap(10, f"{card}:r")
        self.assertTrue(until(self.told))
        self.assertTrue(until(lambda: self.work.calls), [r.text for r in self.view().rows])
        self.assertEqual([self.answer(uid) for uid in (7, 8, 9, 10)], ["Onaylandı", STALE, STALE, STALE])
        self.assertEqual((len(self.work.calls), len(self.told())), (1, 1))

    def test_neg_a_switch_off_during_the_wait_for_the_card_decides_nothing(self):
        from jarvis import talk_tg_wire
        from jarvis.talk_tg_in import STALE
        card = self.start()
        data, real = self.button("a"), talk_tg_wire.phone_title
        for uid, nth in ((7, 1), (8, 2)):  # while the press is taken; while it is about to be decided
            with self.subTest(nth=nth):
                asked = []

                def title(rows, card_id, asked=asked, nth=nth):
                    asked.append(real(rows, card_id))
                    if len(asked) == nth:
                        self.press("phone_approve_off")
                    return asked[-1]
                with mock.patch("jarvis.talk_tg_wire.phone_title", title):
                    self.tap(uid, data)
                    self.assertEqual(self.answer(uid), STALE)
                self.assertEqual((len(asked), all(asked)), (nth, True))  # the card itself was fine each time
                self.assertEqual((self.work.calls, self.told()), ([], []))
                self.assertIn(card, self.view().open_cards)
                self.assertNotIn(card, self.host._starts._tapping)
                self.assertNotIsInstance(self.press("phone_approve_on"), port.Refusal)
        self.tap(9, data)
        self.assertEqual(self.answer(9), "Onaylandı")

    def test_plan_card_can_be_approved_from_the_phone(self):
        """The card opens after its reply went out; the press is the data of the message the live loop sent."""
        card = self.start()
        data = self.button("a")
        self.assertEqual(data, f"{card}:a")
        row = next(r for r in self.host._card_rows() if r["card_id"] == card)
        title = row["text"].split("\n\n", 1)[1].split("\n")[0]
        self.assertTrue(title)
        self.assertIn(title, self.offers()[0]["text"])  # the plan it decides is shown
        self.assertIn("İş boyu: ", self.offers()[0]["text"])
        self.steps()
        self.assertEqual(len(self.offers()), 1)  # once per card
        self.tap(7, data)
        self.assertEqual(self.answer(7), "Onaylandı")
        self.assertTrue(until(self.told))
        self.assertTrue(self.told()[0].startswith("Onaylandı (telefondan): "), self.told()[0][:80])
        self.assertTrue(until(lambda: self.work.calls), [r.text for r in self.view().rows])
        self.assertNotIn(card, self.view().open_cards)

    def test_plan_card_can_be_rejected_from_the_phone(self):
        card = self.start()
        self.tap(7, self.button("r"))
        self.assertEqual(self.answer(7), "Reddedildi")
        self.assertTrue(until(self.told))
        self.assertEqual(self.work.calls, [])
        self.assertNotIn(card, self.view().open_cards)

    def test_neg_a_press_after_the_pc_decided_is_stale(self):
        from jarvis.talk_tg_in import STALE
        self.start()
        data = self.button("a")
        self.assertNotIsInstance(self.press("card_tap", card_id=data[:-2], choice="reject"), port.Refusal)
        self.assertTrue(until(lambda: not self.view().open_cards))
        self.tap(7, data)
        self.assertEqual((self.answer(7), self.told(), self.work.calls), (STALE, [], []))
        self.steps()
        self.assertEqual(len(self.offers()), 1)

    def test_other_phone_messages_are_read_while_a_decision_is_held(self):
        from tests.test_talk_tg_in import text
        self.start()
        data, inside, go = self.button("a"), threading.Event(), threading.Event()
        self.addCleanup(go.set)
        real = self.host._starts._flow.tap

        def held(entry):
            inside.set()
            go.wait(20)
            return real(entry)
        with mock.patch.object(self.host._starts._flow, "tap", side_effect=held):
            self.tap(7, data)
            self.assertTrue(inside.wait(10))
            for client in self.clients:
                client.updates.append(text(8, "selam"))
            self.assertTrue(until(lambda: any(m == "getUpdates" and b["offset"] > 8 for c in self.clients for m, b in c.calls)),
                            "the message after the press was not read")
            self.assertEqual((self.told(), self.work.calls), ([], []))
            go.set()
            self.assertEqual(self.answer(7), "Onaylandı")
        self.assertTrue(until(self.told))

    def test_neg_a_host_without_starts_switch_or_rows_offers_nothing(self):
        card = self.start()
        ask = PhoneTapTest.ask(card)
        with mock.patch.object(self.host, "_starts", None):
            self.assertEqual(self.host._card_rows(), ())
            self.assertIsNone(self.host._phone_press(ask))
        with mock.patch.object(self.host._starts, "_rows", {}):
            self.assertEqual(self.host._card_rows(), [])
            self.assertIsNone(self.host._phone_press(ask))
        for odd in (None, True, lambda: 1, lambda: "on", lambda: None):
            with mock.patch.object(self.host, "_switch", odd):
                self.assertIs(self.host._phone_on(), False)
                self.assertIsNone(self.host._phone_press(ask))
        self.assertEqual(self.work.calls, [])


class StaticTest(unittest.TestCase):
    def test_imports_and_forbidden_text(self):
        source = Path(service_host.__file__).read_text(encoding="utf-8")
        used = {}
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                used.update({a.name: used.get(a.name, set()) | {a.name} for a in node.names})
            elif isinstance(node, ast.ImportFrom):
                used[node.module] = used.get(node.module, set()) | {a.name for a in node.names}
        self.assertEqual(set(used), {"__future__", "argparse", "secrets", "signal", "sys", "threading", "time", "weakref",
                                     "dataclasses", "pathlib", "jarvis", "jarvis.face",
                                     "datetime",  # E3SERVICE1: the aware now of board.read
                                     "shutil"})  # E7HOME3
        self.assertEqual(used["shutil"], {"disk_usage"})  # E7HOME3: the free disk of the data root, nothing that writes
        self.assertEqual(used["jarvis"], {"app_home", "app_version", "brain_choice", "brain_menu", "brain_runtime", "brain_standby", "card_command", "card_flow", "clarify", "cmd_run", "contract_dialog", "conv_job_source", "conv_request", "day_summary", "dora_screen", "job_sources",
                                          "model_catalog",  # BRAINPICK4: the path of the catalog
                                          "n6_sensors", "run_registry", "shell_card", "talk_card", "talk_card_source", "talk_card_store",
                                          "talk_attach_index", "talk_boundary", "talk_tg_in", "talk_tg_out", "talk_tg_wire", "talk_topics", "talk_tts", "tts_engine",
                                          "voice_decode", "work_queue", "work_supervisor", "work_usage",
                                          # E3SERVICE1: the attention ladder and its facts
                                          "attn_events", "attn_focus", "attn_ledger", "attn_plan", "attn_run", "attn_service",
                                          "attn_tiers", "ui_input"})
        self.assertEqual(used["jarvis.face"], {"devices", "dictation", "file_blobs", "holo_view", "keystore", "local_pair",
                                               "local_service", "md_blocks", "net_server", "service_config", "tg_render",
                                               "board"})  # E3SERVICE1: the quota of the ladder
        each(self, ["subprocess", "os.system", "environ", "getenv", "token", "credential", "jarvis.face.port"],
             lambda word: self.assertNotIn(word, source))
        self.assertIsNotNone(local_service.LocalService)


OUTPUT_JOB = "0123456789abcdef" * 2


def swap(obj, **new):
    """The same port record with some fields changed: port records are slots classes, not dataclasses."""
    return type(obj)(**{**{name: getattr(obj, name) for name in type(obj).__slots__}, **new})


def output_host(case, files, names=None, wired=True, folder=None, **more):
    """CHATFILEWIRE1: the real build() with a brain whose reply wrote names, a real temp folder of files and a net door.

    ask(side, entry_id, index) and blob(side) speak for one window: "local" in process, "remote" over HTTP."""
    from tests import test_brain_out_chip as chips  # it imports this module
    from tests import test_face_net_server as net
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    base = os.path.realpath(tmp.name)
    out = folder or os.path.join(base, "out")
    os.makedirs(out, exist_ok=True)
    for name, data in files.items():
        Path(out, name).write_bytes(data)
    names = tuple(files) if names is None else names
    ticks, cond = [1000.0], threading.Condition()

    def clock():
        ticks[0] += 0.01
        return ticks[0]

    def serve(*_a, **_k):
        listening = threading.Event()
        listening.set()
        return NS(listening=listening, stop=lambda *_a: "stopped")
    store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
               save=lambda *_a: None, save_address=lambda *_a: None)
    parts = {"store": lambda: store, "brain": type("FileBrain", (chips.OutBrain,), {"OUT": names}), "clock": clock,
             "wall": lambda: 1_700_000_000, "serve": serve, "server_options": {}, "tts": _no_tts,
             "service": lambda *a, view, **k: local_service.LocalService(*a, view=chips._Drawn(view, cond), **k),
             "dictation": _no_home_dictation}
    if wired:
        parts["output_folder"] = out
    parts.update(more)
    host = service_host.build(Path(base, "home"), service_config.ServiceConfig(), parts)
    case.assertIsNone(host.start())
    case.addCleanup(host.stop, 5.0)
    svc = host._service
    h = net.Harness(case, local=True, service=svc, outbox=svc._inner.outbox)
    device, key = h.pair("remote")

    def pong():
        return [r for r in svc.view(port.LOCAL_DEVICE).rows if r.text == "pong"]

    def talk():
        case.assertIs(type(svc.send({"name": "send_text", "text": "hi"}, device=port.LOCAL_DEVICE)), port.Command)
        with cond:  # event-driven; the timeout is only a hang guard
            case.assertTrue(cond.wait_for(pong, 60))
        return pong()[0].entry_id

    def post(entry_id, index, job, key=key, peer=net.TAIL):
        body = json.dumps({"wire": 1, "name": "output_get",
                           "fields": {"entry_id": entry_id, "index": index, "job": job}}).encode()
        status, answer = h.ask(net.req("POST", "/command", body, key=key), peer)
        case.assertEqual(status, 200)
        refusal, _result = wire.decode_command_response(answer)
        return None if refusal is None else refusal.reason

    def ask(side, entry_id, index, job=OUTPUT_JOB):
        if side == "remote":
            return post(entry_id, index, job)
        got = svc.send({"name": "output_get", "entry_id": entry_id, "index": index, "job": job},
                       device=port.LOCAL_DEVICE)
        return got.reason if type(got) is port.Refusal else None

    def blob(side, job=OUTPUT_JOB):
        if side == "remote":
            status, data = h.ask(net.req("GET", "/blob/out/output/%s/0" % job, key=key))
        else:
            status, data = svc.fetch("output", job, 0)
        return data if status == 200 else status
    return NS(host=host, svc=svc, inner=svc._inner, out=out, base=base, h=h, device=device, key=key, talk=talk,
              ask=ask, blob=blob, post=post, net=net)


class OutputGetBuiltTests(unittest.TestCase):
    """CHATFILEWIRE1 on the service that service_host.build makes: both windows ask, only the asking one gets."""

    FILES = {"a.md": b"# bir", "b.csv": b"x,y"}
    SIDES = ("local", "remote")

    def test_no_root_not_available(self):
        run = output_host(self, self.FILES, wired=False)
        row = run.talk()
        self.assertEqual([run.ask(s, row, 0) for s in self.SIDES], ["not_available"] * 2)
        self.assertEqual([run.blob(s) for s in self.SIDES], [404, 404])

    def test_the_device_views_own_the_chips_and_each_window_gets_its_file(self):
        run = output_host(self, self.FILES)
        row = run.talk()
        self.assertFalse([r for r in run.inner._view.rows if r.chips])  # F2: the bare view would refuse every ask
        for i, side in enumerate(self.SIDES):
            with self.subTest(side=side):
                job, other = "%032x" % i, self.SIDES[1 - i]
                self.assertIsNone(run.ask(side, row, i, job))
                self.assertEqual(run.blob(other, job), 404)  # not the other window's
                self.assertEqual(run.blob(side, job), list(self.FILES.values())[i])
        self.assertIs(type(run.svc.send({"name": "output_get", "entry_id": row, "index": 0, "job": OUTPUT_JOB},
                                        device="")), port.Command)
        self.assertEqual(run.blob("local"), b"# bir")  # "" is the window in process

    def test_a_chip_that_is_not_a_written_file_is_refused(self):
        run = output_host(self, {**self.FILES, "c.md": b"secret"}, names=("a.md", "b.csv"))
        row = run.talk()
        real = run.inner.view

        def view(*a, **k):  # another file chip stands before the written ones
            got = real(*a, **k)
            return swap(got, rows=tuple(
                swap(r, chips=(port.Chip(name="c.md", size=None, kind="file"),) + r.chips)
                if r.entry_id == row else r for r in got.rows))
        with mock.patch.object(run.inner, "view", view):
            self.assertEqual(run.ask("local", row, 0), "unknown_output")
            self.assertIsNone(run.ask("local", row, 1))
            self.assertEqual(run.blob("local"), b"# bir")
        drawn = real(port.LOCAL_DEVICE)  # the brain changes its mind after the window drew the row
        for names in (("c.md", "b.csv"), (), ("a.md",)):
            with self.subTest(names=names), mock.patch.object(run.inner, "view", lambda *_a, **_k: drawn), \
                    mock.patch.object(run.inner._brain, "outputs_for", lambda _e: names):
                self.assertEqual([run.ask(s, row, 0, "f" * 32) for s in self.SIDES], ["unknown_output"] * 2)
        self.assertEqual(run.blob("local", "f" * 32), 404)

    def test_bad_device_gone_too_large_and_a_full_outbox_are_codes(self):
        run = output_host(self, self.FILES)
        row = run.talk()
        command = port.Command("output_get", entry_id=row, index=0, job=OUTPUT_JOB)
        self.assertEqual(run.inner._output_get(command, "no such\ndevice", run.svc.view(port.LOCAL_DEVICE)),
                         port.Refusal("bad_device"))
        with mock.patch.object(run.inner.outbox, "put", lambda *_a: NS(reason="device_cap")):
            self.assertEqual([run.ask(s, row, 0) for s in self.SIDES], ["device_cap"] * 2)
        with open(os.path.join(run.out, "a.md"), "r+b") as f:
            f.truncate(2 * 1024 * 1024 + 1)
        self.assertEqual([run.ask(s, row, 0) for s in self.SIDES], ["too_large"] * 2)
        os.remove(os.path.join(run.out, "a.md"))
        self.assertEqual([run.ask(s, row, 0) for s in self.SIDES], ["gone"] * 2)
        with mock.patch.object(run.inner._brain, "outputs_for", side_effect=RuntimeError("a.md")):
            got = run.inner._output_get(command, port.LOCAL_DEVICE, run.svc.view(port.LOCAL_DEVICE))
        self.assertEqual(got, port.Refusal("not_available"))
        self.assertEqual([run.blob(s) for s in self.SIDES], [404, 404])
        said = "\n".join(map(str, run.h.lines))
        each(self, ["a.md", "b.csv", run.out], lambda word: self.assertNotIn(word, said))

    def test_service_restart_leaves_no_dead_button(self):
        first = output_host(self, self.FILES)
        row = first.talk()
        self.assertIsNone(first.ask("local", row, 0))
        again = output_host(self, {}, names=("a.md", "b.csv"), folder=first.out)  # the files still stand
        for side, view in (("local", again.svc.view(port.LOCAL_DEVICE)), ("remote", again.svc.view(again.device))):
            with self.subTest(side=side):
                self.assertFalse([r for r in view.rows if r.entry_id == row or r.chips])
                self.assertEqual(again.ask(side, row, 0), "unknown_output")
        self.assertNotEqual(again.talk(), row)
        self.assertEqual(again.ask("local", row, 0), "unknown_output")

    def test_speech_goes_on_during_a_fetch(self):
        run = output_host(self, self.FILES)
        self.assertIsNone(run.ask("local", run.talk(), 0))
        outbox = run.inner.outbox
        self.assertEqual([outbox.acquire("local"), outbox.acquire("local")], [True, True])
        self.assertEqual([run.blob("local") for _ in range(4)], [b"# bir"] * 4)  # and each read gives its slot back
        outbox.release("local")
        outbox.release("local")
        self.assertEqual([outbox.acquire("local", "output"), outbox.acquire("local", "output")], [True, True])
        self.assertEqual(run.blob("local"), 429)
        self.assertEqual(run.svc.fetch("speech", OUTPUT_JOB, 0)[0], 404)  # a missing clip, not a busy door

    def test_two_windows_at_once_each_get_their_own_bytes(self):  # CK10
        run = output_host(self, self.FILES)
        row, gate, got = run.talk(), threading.Barrier(2), {}

        def window(side):  # one window asks one file at a time: a new job replaces its last one
            gate.wait(30)
            for n in range(20):
                job = "%032x" % n  # the same job names on both sides
                got[side, n] = (run.ask(side, row, (n + (side == "remote")) % 2, job), run.blob(side, job))
        threads = [threading.Thread(target=window, args=(s,)) for s in self.SIDES]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        data = list(self.FILES.values())
        self.assertEqual(got, {(s, n): (None, data[(n + (s == "remote")) % 2]) for s in self.SIDES for n in range(20)})

    def test_the_dictation_layer_hands_a_fetch_through_and_never_raises(self):
        run = output_host(self, self.FILES)
        with mock.patch.object(run.inner, "fetch", return_value=(200, b"x")) as inner:
            self.assertEqual(run.svc.fetch("output", OUTPUT_JOB, 0), (200, b"x"))
        inner.assert_called_once_with("output", OUTPUT_JOB, 0)
        with mock.patch.object(run.inner, "fetch", side_effect=OSError("a.md")):
            self.assertEqual(run.svc.fetch("output", OUTPUT_JOB, 0), (404, b""))

    def test_a_brain_that_is_off_or_injected_has_no_folder_of_its_own(self):
        with mock.patch.object(service_host.job_sources, "out_root", side_effect=AssertionError("looked")):
            run = output_host(self, self.FILES, wired=False)
        self.assertIsNone(run.inner._out_root)
        from tests import test_brain_out_chip as chips  # it imports this module
        for state, want in (("off", None), ("on", run.out)):
            with self.subTest(state=state), \
                    mock.patch.object(service_host, "make_brain", lambda *_a, state=state: (chips.OutBrain(), state)), \
                    mock.patch.object(service_host.job_sources, "out_root", lambda *_a: run.out):
                self.assertEqual(output_host(self, {}, wired=False, brain=None).inner._out_root, want)

    def test_phone_gets_no_new_command(self):
        root = Path(service_host.__file__).resolve().parents[1]
        found = {p.relative_to(root).as_posix() for p in root.rglob("*.py")
                 if "output_get" in p.read_text(encoding="utf-8")}
        self.assertEqual(found, {"face/" + n + ".py" for n in
                                 ("local_service", "net_server", "port", "service_host", "shell")})


class PushRingHostTest(unittest.TestCase):
    """PUSHRING2 (CK13): on the host that service_host.build makes, with the ladder opened by the test alone, a tier A
    alert rings through the fake sender and "Gördüm" of this PC (in process) or of the Nitro (the real server) stops it."""

    def up(self, mode="live", parts=None, **switch):
        from tests import test_e3_service as e3, test_face_host_parity as parity  # parity imports us
        from tests.test_attn_service import Sender
        from tests.test_push_ring import APP, USER
        e3.ladder_live(self)
        self.e3, self.sender, real = e3, Sender(), service_host.build
        secrets = {push_ring.APP_TARGET: APP, push_ring.USER_TARGET: USER}

        def build(root, cfg, parts):  # the file's switch, as service.json would give it
            return real(root, dataclasses.replace(cfg, **switch), parts)
        with mock.patch.object(parity, "ROWS", ()), mock.patch.object(service_host, "build", build):
            run = parity.ParityCase.start(self, attention_mode=mode, attention_focus=e3.HERE,
                                          secret_reader=secrets.get, push_transport=self.sender, **(parts or {}))
        run.ledger = run.root / "talk" / "state" / "attention.jsonl"
        return run

    def urgent(self, run, step="toast"):
        from tests.test_face_host_feed import NOW as host_now
        from tests.test_face_local_service import until
        self.assertIs(True, attn_ledger.raise_alert(run.ledger, self.e3.ID, "A", host_now))
        run.host._attention.changed()
        self.assertTrue(until(lambda: self.e3.HostCase.has(self, run, self.e3.ID, step)),
                        run.host._attention._loop.problems)
        return until

    def test_neg_off_without_the_switch(self):
        for switch in ({}, {"pushover_live": False}, {"pushover_live": "true"}, {"pushover_live": 1}):
            with self.subTest(switch=switch):
                run = self.up(**switch)
                self.assertIsNone(run.host._attention._loop._ringer)
                self.urgent(run)
                self.assertEqual(run.host.stop(5.0), "stopped")  # the pass that stepped the alert is over
                self.assertEqual(self.sender.requests, [])

    def test_neg_a_part_cannot_turn_it_on(self):
        run = self.up(parts={"pushover_live": True})  # the file says nothing: the Host's word wins over a part
        self.assertIsNone(run.host._attention._loop._ringer)
        self.urgent(run)
        self.assertEqual(run.host.stop(5.0), "stopped")
        self.assertEqual(self.sender.requests, [])

    def test_neg_the_switch_alone_does_not_ring_in_shadow(self):
        run = self.up("shadow", pushover_live=True)
        self.assertIsNotNone(run.host._attention._loop._ringer)
        self.urgent(run, step="ring")  # the ledger says that it would ring
        self.assertEqual(run.host.stop(5.0), "stopped")
        self.assertEqual(self.sender.requests, [])

    def rung(self):
        from tests.test_push_ring import MESSAGES_URL
        run = self.up(pushover_live=True)
        until = self.urgent(run)
        self.assertTrue(until(lambda: self.sender.urls() == [MESSAGES_URL]), run.host._attention._loop.problems)
        self.assertEqual(run.local_view().ring, "needs_you")
        return run, until

    def stopped(self, run, until):
        from tests.test_push_ring import CANCEL_URL, MESSAGES_URL
        self.assertTrue(until(lambda: len(self.sender.requests) > 1), run.host._attention._loop.problems)
        self.assertEqual(run.host.stop(5.0), "stopped")
        self.assertEqual(self.sender.urls(), [MESSAGES_URL, CANCEL_URL])  # one ring, one stop, by the receipt
        self.assertEqual(attn_ledger.load(run.ledger)[self.e3.ID].state, "seen")

    def test_tier_a_rings_and_seen_on_this_pc_stops_it(self):
        run, until = self.rung()
        got = run.service.send({"name": "alert_seen", "alert_id": self.e3.ID}, port.LOCAL_DEVICE)
        self.assertIsInstance(got, port.Command)
        self.stopped(run, until)

    def test_tier_a_rings_and_seen_on_the_second_pc_stops_it(self):
        run, until = self.rung()
        self.assertTrue(until(lambda: run.remote_view().alert is not None))
        body = wire.encode_command(port.Command("alert_seen", alert_id=self.e3.ID))
        status, answer = run.ask(req("POST", "/command", body, run.key))
        self.assertEqual((status, wire.decode_command_response(answer)[0]), (200, None))
        self.stopped(run, until)
