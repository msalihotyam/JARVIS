"""AC9ACCEPT1: AC9 proved on the host that service_host.build builds; remote side over the real net_server.Server.

A crash is the talk folder copied while a turn runs and started again as a new host. No process, network or model:
the brain is a real BrainPort over a fake runner, the work helper runs in process, the phone is a recording client.
"""
import itertools
import shutil
import sqlite3
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import brain_port, job_registry, job_sources, work_proc
from jarvis.face import local_service, net_server, port, service_config, service_host, wire
from jarvis.memory import SQLiteMemoryStore
from jarvis.telegram_client import Ok
from jarvis.work_ledger import RunState
from tests import test_quota_continuity as quota
from tests.test_face_host_feed import make_root
from tests.test_face_host_parity import Transcriber
from tests.test_face_local_service import until
from tests.test_face_net_server import TAIL, FakeConn, req
from tests.test_face_service_host import LOCAL_NOW, _no_tts
from tests.test_job_sources import deny_list
from tests.test_talk_tg_out import clean

DAY = (int(LOCAL_NOW) + 10800) // 86400 * 86400 - 10800  # local midnight at UTC+3
AT_2130 = DAY + (21 * 60 + 30) * 60
ASK = "Bugün ne yaptın?"
SIDES = ("remote", "local")
REAL_MAKE = job_sources.make


class Ac9AcceptanceTest(unittest.TestCase):

    def setUp(self):
        self.now = [LOCAL_NOW]  # the one wall clock of every host here
        deny_list(self, self.root())

        def make(state, clock=None, **more):  # the host gives its job list no clock: inject the same one
            return REAL_MAKE(state, clock=lambda: self.now[0], **more)
        patch = mock.patch.object(service_host.job_sources, "make", make)
        patch.start()
        self.addCleanup(patch.stop)

    def root(self):
        return Path(make_root(self))

    def boot(self, root, live=False, **more):
        """One started host on that root, with its own brain calls and a gate that can hold the brain."""
        servers, ticks = [], itertools.count(1000, 10)
        run = NS(calls=[], gate=threading.Event(), limit=False, root=root, state=root / "talk" / "state")
        run.gate.set()

        def runner(_argv, stdin, timeout):
            run.calls.append(stdin.decode("utf-8") if isinstance(stdin, bytes) else str(stdin))
            run.gate.wait(60)
            if run.limit:
                raise brain_port.LimitStop("limit_budget")
            return 0, b"pong", "s-1", False

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: self.now[0], monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")
        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "tz": lambda _now: 180, "clock": lambda: float(next(ticks)),
                 "wall": lambda: self.now[0], "dictation": lambda _talk: Transcriber(), "tts": _no_tts,
                 "serve": serve, "brain": lambda: brain_port.BrainPort(
                     runner, lambda *_a: ("brain",), object(), {}, lambda: 0.0, 30.0, 1000), **more}
        config = service_config.ServiceConfig(port=47123, brain_live=live, telegram_enabled="telegram" in more)
        run.host = service_host.build(root, config, parts)
        self.assertIsNone(run.host.start(say=lambda _l: None))
        self.addCleanup(run.host.stop, 5.0)
        self.addCleanup(run.gate.set)  # runs before the stop above
        run.key = run.host._registry.pair(run.host._registry.issue_code(self.now[0]), "phone", self.now[0]).key
        run.server = servers[0]
        return run

    def http(self, run, raw):
        conn = FakeConn(raw)
        run.server.handle_connection(conn, TAIL)
        head, _, body = conn.sent.partition(b"\r\n\r\n")
        self.assertEqual(int(head.split(b" ")[1]), 200)
        return body

    def rows(self, run, side):
        if side == "local":
            return run.host._service.view(port.LOCAL_DEVICE).rows
        return wire.decode_view(self.http(run, req("GET", "/view?since=0", key=run.key)))[2].rows

    def send(self, run, side, words):
        """The entry id of a typed turn of that side (None for a line that is answered at once)."""
        if side == "local":
            return run.host._service.send({"name": "send_text", "text": words}, port.LOCAL_DEVICE).entry_id
        command = wire.encode_command(port.Command("send_text", text=words))
        body = self.http(run, req("POST", "/command", command, run.key))
        if words == ASK:
            return self.assertEqual(wire.decode_command_response(body), (None, None))
        return wire.decode_command_response(body, send_text=True)[1]["turn"]

    def turn(self, run, words, side="local"):
        """One typed turn -> the text of its reply, read in the same side's window."""
        key = "reply:" + self.send(run, side, words)[6:]
        self.assertTrue(until(lambda: any(r.entry_id == key for r in self.rows(run, side))), key)
        return next(r.text for r in self.rows(run, side) if r.entry_id == key)

    def today(self, run, side):
        """That side's answer to the question of the day: the one new row of its own window."""
        def answers():
            return {r.entry_id: r.text for r in self.rows(run, side) if str(r.entry_id).startswith("voice:")}
        before = answers()
        self.assertIsNone(self.send(run, side, ASK))
        new = [text for key, text in answers().items() if key not in before]
        self.assertEqual(len(new), 1, str(new)[:80])
        return new[0]

    def crash(self, torn):
        """A new root as a crash leaves it: one finished turn, one still in the brain; torn = half a stop line too."""
        old = self.boot(self.root())
        self.assertEqual(self.turn(old, "ilk soru"), "pong")
        self.assertTrue(until(lambda: list(old.state.glob("job_day-*.jsonl"))))  # the finished job is on disk
        old.gate.clear()
        self.send(old, "local", "yarim soru")
        self.assertTrue(until(lambda: len(old.calls) == 2))  # the brain is asked only after the turn's link is written
        root = self.root()
        shutil.copytree(old.root / "talk", root / "talk", dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(local_service.LOCK_NAME))
        if torn:
            with open(root / "talk" / "state" / job_registry.STOPS_FILE, "ab") as f:
                f.write(b"{torn\n")
        return root

    def test_neg_unknown_job_not_rerun_after_restart(self):
        run = self.boot(self.crash(torn=True), live=True)
        # recovery queues before the service takes a line: a re-run would reach the brain before this new turn
        self.assertEqual(self.turn(run, "yeni soru"), "pong")
        self.assertEqual(len(run.calls), 1, str(run.calls)[:80])
        self.assertIn("yeni soru", run.calls[0])
        for side in SIDES:
            self.assertIn("1 sonucu bilinmiyor", self.today(run, side), side)
        # control: without the torn line the outcome is known (no answer), and the same live host does ask again
        control = self.boot(self.crash(torn=False), live=True)
        self.assertTrue(until(lambda: control.calls))
        self.assertIn("yarim soru", control.calls[0])

    def test_neg_quota_end_does_not_resume_by_itself(self):
        seed = quota.QuotaEndRunTests("blocked")
        seed.setUp()
        self.addCleanup(seed.doCleanups)
        seed.blocked()
        root, modes = self.root(), []
        db = root / "data" / "jarvis.db"  # under the temp root
        db.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(seed.memory.database_path)) as src, closing(sqlite3.connect(db)) as dst:
            src.backup(dst)

        def launch(argv):  # the helper's own main, in this process
            flags = argv[argv.index("--mode"):]
            modes.append(flags[1])
            work_proc.main(flags)
            return NS(alive=lambda: False, close=lambda: None)

        def work(jobs, root_, state, boot):
            return job_sources.WorkRuns(jobs, root_, state, boot, code="", launch=launch, available=lambda: True)

        store = SQLiteMemoryStore(db)
        self.assertIs(store.latest_work_run("r").state, RunState.BLOCKED_BUDGET)
        first = self.boot(root, live=True, work=work)
        first.limit = True  # the quota also ends inside a turn
        self.assertIn("tur bütçesi doldu", self.turn(first, "uzun soru"))
        self.assertIs(store.latest_work_run("r").state, RunState.INTERRUPTED)
        events = store.work_events("r")
        self.assertIn("sonucu bilinmiyor", self.today(first, "remote"))  # the ended run is shown, not hidden
        self.assertEqual(first.host.stop(5.0), "stopped")
        again = self.boot(root, live=True, work=work)
        self.assertEqual(self.turn(again, "yeni soru"), "pong")
        self.assertEqual(len(again.calls), 1, str(again.calls)[:80])  # the ended turn is not asked again
        self.assertIn("yeni soru", again.calls[0])
        self.assertEqual(modes, ["recover", "recover"])  # two starts: only recovery, never a run
        self.assertEqual(store.work_events("r"), events)  # the second start added nothing to the run
        self.assertEqual(len(seed.built), 1)  # no second work port was built
        self.assertIsNotNone(again.host._work.start("r"))  # control: only an explicit start asks for a run
        self.assertTrue(until(lambda: modes == ["recover", "recover", "run"]), modes)

    def test_crash_restart_keeps_finished_and_unknown_jobs(self):
        root = self.crash(torn=True)
        for start in ("after the crash", "one more restart"):  # the second start counts no job twice
            run = self.boot(root)
            for side in SIDES:
                with self.subTest(start=start, side=side):
                    lines = self.today(run, side).splitlines()
                    self.assertEqual(lines[0], "Bugün 2 iş: 1 bitti, 1 sonucu bilinmiyor")
                    self.assertEqual(sorted(x.rsplit(" — ", 1)[1] for x in lines[1:]), ["bitti", "sonucu bilinmiyor"])
            self.assertEqual(run.calls, [])
            self.assertEqual(run.host.stop(5.0), "stopped")

    def phone(self, root, sent):
        """The parts of a host with the phone on: a client that records, and a delivery log that outlives the host."""
        def call(method, body):
            if method == "sendMessage":
                sent.append(body["text"])
            return Ok({})
        tg = dict.fromkeys(service_host.TELEGRAM_KEYS, object())
        tg.update(client=NS(call=call), chat_id=4242, redact=clean,
                  delivery_log=local_service.KeyedFile(root / "delivery.jsonl"))
        return {"telegram": lambda *_a: tg, "phone_interval": 0.01, "out_root": lambda *_a: None}

    def steps(self, run, count):
        """Wait for that many whole phone rounds from now (the round that runs now is not counted)."""
        want = run.host._counts["phone_steps"] + count + 1
        self.assertTrue(until(lambda: run.host._counts["phone_steps"] >= want), run.host._counts)

    def daysums(self, run):
        return {x["key"]: x["text"] for x in run.host._log.read() if str(x.get("key")).startswith("reply:daysum-")}

    def test_2130_summary_sent_once(self):
        root, sent = self.root(), []
        parts = self.phone(root, sent)

        def summaries():
            return [text for text in list(sent) if text.startswith("Bugün")]
        self.now[0] = AT_2130 - 60
        run = self.boot(root, **parts)
        self.assertEqual(self.turn(run, "rapor yaz"), "pong")
        self.steps(run, 2)
        self.assertEqual((summaries(), self.daysums(run)), ([], {}))  # 21:29: nothing yet
        self.now[0] = AT_2130
        self.assertTrue(until(summaries))
        self.steps(run, 3)
        self.assertEqual(summaries(), list(self.daysums(run).values()))
        self.assertEqual(len(summaries()), 1)
        self.assertEqual(run.host.stop(5.0), "stopped")
        self.now[0] = AT_2130 + 15 * 60
        run = self.boot(root, **parts)
        self.steps(run, 3)
        self.assertEqual((len(summaries()), len(self.daysums(run))), (1, 1))  # a restart at 21:45 sends no second
        self.now[0] = AT_2130 + 86400  # control: the next day has its own
        self.assertTrue(until(lambda: len(summaries()) == 2), str(sent)[:80])
        self.assertEqual(len(self.daysums(run)), 2)
        self.now[0] = AT_2130 - 86400  # a clock that moves back to a day without a summary sends none for it
        self.steps(run, 3)
        self.assertEqual((len(summaries()), len(self.daysums(run))), (2, 2))
        self.assertEqual((run.host._counts["phone_errors"], run.host._counts["day_tick_errors"]), (0, 0))

    def test_on_demand_and_2130_text_match(self):
        root = self.root()
        self.now[0] = AT_2130 - 60
        # no phone send here: each one is a job of its own and would change the day between the two texts
        run = self.boot(root, **{**self.phone(root, []), "phone_step": lambda *_a, **_k: None})
        self.assertEqual(self.turn(run, "rapor yaz"), "pong")
        self.assertTrue(until(lambda: list(run.state.glob("job_day-*.jsonl"))))
        before = {side: self.today(run, side) for side in SIDES}
        self.assertEqual(self.daysums(run), {})
        self.now[0] = AT_2130
        self.assertTrue(until(lambda: self.daysums(run)))
        text, = self.daysums(run).values()
        self.assertEqual(text.splitlines()[0], "Bugün 1 iş: 1 bitti")
        for side in SIDES:
            with self.subTest(side=side):
                self.assertEqual(before[side], text)
                self.assertEqual(self.today(run, side), text)


if __name__ == "__main__":
    unittest.main()
