"""VXMARK1: the click "Gerçekten çalıştır" on this PC opens the real run of ONE approved job.

Everything runs on service_host.build over a temporary root. The children are fakes: no Claude, no Codex, no network."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import job_sources, talk_redact, work_live_ports, work_proc
from jarvis.face import net_server, port, service_config, service_host
from tests import test_face_service_host as tsh
from tests import test_work_intake as twi
from tests.test_face_net_server import TAIL
from tests.test_face_service_host import HASH, START_NOW, until

ROOTS = ("live_stage_root", "live_work_root", "live_delivery_root")
QUESTION = ("Claude bu işi tarif-defteri klasöründe yazacak ve testlerini bu bilgisayarda çalıştıracak. "
            "En çok 3 oturum, parça başına en çok 2 düzeltme. Başlasın mı?")
CLOSED = "Gerçek çalıştırma henüz kapalı"


class LiveIntake(tsh.IntakeLaunch):
    """The fake children of the intake, and the child that tells the four facts of the click."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.asked, self.facts = [], {}

    def __call__(self, argv):
        if argv[3] != job_sources.GO_CODE:
            return super().__call__(argv)
        args = dict(zip(argv[4::2], argv[5::2]))
        self.asked.append(args)
        told = {"end": "approved", "run": args["--run"], "plan_hash": args["--plan-hash"], "sessions": "3",
                "corrections": "2", "until": str(START_NOW + 3600), "folder": "tarif-defteri", **self.facts}
        Path(args["--report"]).write_text(json.dumps(told), encoding="utf-8")
        return tsh.OwnedChild()


class LiveCase(unittest.TestCase):
    base_boot, view, press, item, open_card, ask = (getattr(tsh.StartHostTest, name) for name in (
        "boot", "view", "press", "item", "open_card", "ask"))

    def setUp(self):
        tsh.known_usage(self)
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.temp = Path(os.path.realpath(tmp.name))
        self.folders = {name: str(self.temp / name) for name in ROOTS}
        for name in (*ROOTS, "home"):
            (self.temp / name).mkdir()
        # The real home holds TEMP, and a stage folder under the home is refused: the tests have a home of their own.
        self.patch(service_host.Path, "home", return_value=self.temp / "home")
        self.patch(tsh, "service_config", NS(ServiceConfig=lambda port: service_config.ServiceConfig(
            port=port, **self.folders)))
        self.patch(tsh, "start_parts", self.parts)
        self.now, self.programs = START_NOW, None

    def patch(self, *args, **kwargs):
        patcher = mock.patch.object(*args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    @staticmethod
    def parts(intake, work):
        return {"cards": tsh.card_pieces,
                "starts": lambda *a, **kw: service_host._work_starts(*a, spawn=intake, sense=tsh.room, every=0.01, **kw),
                "work": lambda jobs, root, state, boot, **kw: job_sources.WorkRuns(
                    jobs, root, state, boot, launch=work, available=lambda: True, poll=0.01, redact=talk_redact.redact,
                    **kw)}

    def boot(self, **more):
        more.setdefault("intake", LiveIntake())
        return self.base_boot(**{"wall": lambda: self.now, "live_programs": lambda: self.programs, **more})

    @property
    def starts(self):
        return self.host._starts

    @property
    def state(self):
        return self.root / "talk" / "state"

    def approve(self, row=0):
        """Başlat, the plan card and his yes -> the run."""
        card = self.open_card(row)
        run = "item-" + self.view().remaining_ids[row]
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        return run

    def row(self, run, view=None):
        return next((r for r in (view or self.view()).jobs.get("queued", ()) if r["id"] == run), {})

    def offered(self, row=0):
        run = self.approve(row)
        self.assertTrue(until(lambda: self.row(run).get("go")), (self.row(run), [r.text for r in self.view().rows]))
        return run

    def noted(self, run, note):
        self.assertTrue(until(lambda: note in self.row(run).get("title", "")), (note, self.row(run)))

    def runs(self):
        return [call for call in self.work.calls if "run" in call]

    def mark(self):
        try:  # one step: the service may take the file away between a look and a read
            with job_sources._TRIAL_LOCK:  # Windows refuses the service's removal while the file is open here
                text = (self.state / job_sources.TRIAL_FILE).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        return json.loads(text)

    def nothing_runs(self):
        for _ in range(3):
            self.starts._pump()
        self.assertEqual((self.runs(), self.mark()), ([], None))

    def refused(self, run, reason, name="work_go"):
        self.assertEqual(self.press(name, job_id=run), port.Refusal(reason))

    def click(self, run):
        self.assertNotIsInstance(self.press("work_go", job_id=run), port.Refusal)


class MarkHelperTest(unittest.TestCase):
    """The helper LiveCase.mark over a stand-in path: exists() says yes, the read says what the test wants."""

    def read(self, **read_text):
        path = mock.MagicMock(**{"exists.return_value": True})
        path.read_text.configure_mock(**read_text)
        return LiveCase.mark(NS(state=mock.MagicMock(**{"__truediv__.return_value": path})))

    def test_neg_a_mark_that_goes_away_while_it_is_read_is_no_mark(self):
        self.assertIsNone(self.read(side_effect=FileNotFoundError("gone")))

    def test_neg_a_torn_or_unreadable_mark_still_fails_the_test(self):
        self.assertEqual(self.read(return_value='{"run": "one"}'), {"run": "one"})
        for torn in ("", '{"run": '):
            with self.subTest(torn), self.assertRaises(json.JSONDecodeError):
                self.read(return_value=torn)
        for error in (PermissionError("held"), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), NotADirectoryError("x")):
            with self.subTest(type(error).__name__), self.assertRaises(type(error)):
                self.read(side_effect=error)

    def test_neg_the_service_cannot_remove_the_mark_while_it_is_read(self):
        held = []

        def reads(end):
            def read(**_):
                held.append(job_sources._TRIAL_LOCK.locked())  # the lock under which end_trial removes the file
                if isinstance(end, Exception):
                    raise end
                return end
            return read

        self.assertEqual(self.read(side_effect=reads('{"run": "one"}')), {"run": "one"})
        self.assertFalse(job_sources._TRIAL_LOCK.locked())
        self.assertIsNone(self.read(side_effect=reads(FileNotFoundError("gone"))))
        self.assertFalse(job_sources._TRIAL_LOCK.locked())
        with self.assertRaises(PermissionError):
            self.read(side_effect=reads(PermissionError("held")))
        self.assertFalse(job_sources._TRIAL_LOCK.locked())
        self.assertEqual(held, [True, True, True])


class ClickTest(LiveCase):
    def test_neg_no_click_no_live_run(self):
        self.boot()
        run = self.offered()
        self.assertEqual(self.row(run)["go"], QUESTION)
        self.assertIn(CLOSED, self.row(run)["title"])
        self.nothing_runs()
        self.assertEqual(self.row(run)["go"], QUESTION)

    def test_neg_a_click_from_nitro_or_phone_is_refused(self):
        self.boot(own={})
        registry = self.host._registry
        other = registry.pair(registry.issue_code(START_NOW), "phone", START_NOW)
        run = self.offered()
        want = (200, port.Refusal("local_only"))
        for peer in (net_server.LOOPBACK, TAIL):
            with self.subTest(peer):
                self.assertEqual(self.ask(other.key, peer, "work_go", job_id=run), want)
            with self.subTest(peer, layer="the service itself"), mock.patch.object(
                    net_server, "REMOTE_COMMANDS", net_server.REMOTE_COMMANDS | net_server._OWN_COMMANDS):
                self.assertEqual(self.ask(other.key, peer, "work_go", job_id=run), want)
        for device in (None, other.device.id):
            far = self.row(run, self.host._service.view(device))
            self.assertEqual((far["id"], far.get("go")), (run, None))
        self.nothing_runs()
        self.assertTrue(self.row(run)["go"])  # the button of this PC still stands

    def test_the_own_window_over_loopback_may_click(self):
        self.boot(own={})
        run = self.offered()
        self.assertEqual(self.ask(self.own["key"], net_server.LOOPBACK, "work_go", job_id=run), (200, None))
        self.assertTrue(until(self.runs))

    def test_neg_the_mark_of_one_job_opens_no_other_job(self):
        self.boot(names=("Tarif defteri", "Not defteri"))
        one, two = self.offered(0), self.offered(1)
        self.click(one)
        self.assertTrue(until(self.runs))
        boot = self.starts._runs._boot
        self.assertEqual(job_sources.read_trial(self.state, boot, one)["run"], one)
        self.assertIsNone(job_sources.read_trial(self.state, boot, two))
        self.click(two)  # a click while another live job runs
        self.noted(two, "bitince yeniden bas")
        self.assertEqual(self.mark()["run"], one)
        self.assertEqual(len(self.runs()), 1)
        self.assertTrue(self.row(two)["go"])
        self.work.children[-1].close()
        self.assertTrue(until(lambda: self.mark() is None))
        self.click(two)
        self.assertTrue(until(lambda: len(self.runs()) == 2))
        self.assertEqual(self.mark()["run"], two)

    def test_neg_the_mark_is_used_once(self):
        self.boot()
        run = self.offered()
        self.click(run)
        self.assertTrue(until(self.runs))
        got = self.press("work_go", job_id=run)
        self.assertIsInstance(got, port.Refusal)
        self.assertIn(got.reason, ("going", "running"))
        self.work.children[-1].close()
        self.assertTrue(until(lambda: self.mark() is None))
        self.assertIsInstance(self.press("work_go", job_id=run), port.Refusal)
        self.starts._pump()
        self.assertEqual((len(self.runs()), self.mark()), (1, None))

    def test_neg_a_missing_folder_flag_says_why_and_runs_nothing(self):
        for name, said in zip(ROOTS, ("yazma klasörü", "kayıt klasörü", "teslim klasörü")):
            with self.subTest(name), mock.patch.dict(self.folders, {name: ""}):
                self.boot()
                run = self.approve()
                self.noted(run, said)
                self.assertNotIn("go", self.row(run))
                self.refused(run, "not_offered")
                self.nothing_runs()
                self.host.stop(5.0)

    # -- VXMARK1FIX: one test per guard, each red when its guard is deleted -----------------------------------

    def starve(self):
        """The queue holds every run: no memory is free."""
        self.starts._sense = lambda: service_host.n6_sensors.Reading(free_ram_gb=0.1, commit_pct=99.0, free_disk_gb=500.0)

    def shut(self, run, said):
        """The row says why, has no button, and a press starts nothing."""
        self.noted(run, said)
        self.assertNotIn("go", self.row(run))
        self.refused(run, "not_offered")
        self.nothing_runs()

    def test_neg_a_yes_that_ran_out_has_no_button(self):
        self.boot()
        run = self.offered()
        self.now = START_NOW + 3600  # the very second of the end
        self.shut(run, "süresi doldu; işi Kalanlar'a başka sözlerle yeniden ekle")

    def test_neg_a_large_plan_has_no_button(self):
        self.boot(intake=LiveIntake(lambda mode, facts: {**facts, "plan_size": "large"} if mode in ("intake", "show") else facts))
        self.shut(self.approve(), "yalnız küçük bir plan")

    def test_neg_a_plan_without_corrections_has_no_button(self):
        intake = LiveIntake()
        intake.facts = {"corrections": "0"}
        self.boot(intake=intake)
        self.shut(self.approve(), "düzeltme hakkı vermiyor")

    def test_neg_a_missing_program_writes_no_mark(self):
        self.boot()
        run = self.offered()
        for word in ("no_program", "no_reviewer"):
            with self.subTest(word):
                self.programs = word
                self.click(run)
                self.noted(run, job_sources.live_why(f"live: {word}"))
                self.nothing_runs()
        self.programs = None
        self.click(run)  # the claim was given back: nothing had begun
        self.assertTrue(until(self.runs))

    def test_neg_a_second_click_during_the_checks_is_refused(self):
        inside, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)
        self.boot(live_programs=lambda: inside.set() or go_on.wait(30) and None)
        run = self.offered()
        self.click(run)
        self.assertTrue(inside.wait(30))
        self.noted(run, "Gerçek çalıştırma başlatılıyor")
        self.assertNotIn("go", self.row(run))
        self.refused(run, "going")
        self.assertIsInstance(self.press("stop_job", job_id=run), port.Refusal)  # it is being started now
        go_on.set()
        self.assertTrue(until(self.runs))
        self.assertEqual(len(self.runs()), 1)

    def test_neg_eight_clicks_at_once_start_one_run(self):
        self.boot(own={})
        run, key, gate, got = self.offered(), self.own["key"], threading.Barrier(8), []

        def press(over_http):
            gate.wait(30)
            got.append(self.ask(key, net_server.LOOPBACK, "work_go", job_id=run)[1] if over_http
                       else self.press("work_go", job_id=run))
        threads = [threading.Thread(target=press, args=(n % 2 == 0,)) for n in range(8)]
        for step in (threading.Thread.start, threading.Thread.join):
            for thread in threads:
                step(thread)
        self.assertEqual((len(got), sum(type(one) is port.Refusal for one in got)), (8, 7), got)
        self.assertTrue(until(self.runs))
        self.starts._pump()
        self.assertEqual((len(self.runs()), self.mark()["run"]), (1, run))

    def test_the_mark_holds_the_moment_of_the_start(self):  # V2RESTARTKEEP3: not that of the click, which waits for it
        def programs():
            self.now = START_NOW + 900  # the checks after the click took their time
        self.boot(live_programs=programs)
        self.now = START_NOW + 60
        self.click(self.offered())
        self.assertTrue(until(self.runs))
        self.assertEqual(datetime.fromisoformat(self.mark()["at"]).timestamp(), START_NOW + 900)

    def test_neg_a_cancel_in_the_queue_drops_the_mark(self):
        self.boot()
        run = self.offered()
        self.starve()
        self.click(run)
        self.noted(run, "bellek ya da disk")
        self.assertEqual(self.mark()["run"], run)
        self.assertNotIsInstance(self.press("stop_job", job_id=run), port.Refusal)
        self.nothing_runs()
        self.assertEqual(self.row(run), {})

    def test_neg_a_yes_that_runs_out_in_the_queue_drops_the_mark(self):
        self.boot()
        run = self.offered()
        self.starve()
        self.click(run)
        self.noted(run, "bellek ya da disk")
        self.now = START_NOW + 3600
        self.shut(run, "süresi doldu")

    def test_neg_a_yes_that_runs_out_right_before_the_start_starts_nothing(self):
        self.boot()
        run = self.offered()

        def sense():  # asked by the queue after its own look at the expiry, right before the start
            self.now = START_NOW + 3600
            return tsh.room()
        self.starts._sense = sense
        self.click(run)
        self.shut(run, "süresi doldu")
        self.assertTrue(any("başlatılamadı: onayın süresi doldu" in r.text for r in self.view().rows))

    def test_neg_a_queue_that_raises_leaves_a_way_out(self):
        self.boot(names=("Tarif defteri", "Not defteri"))
        one, two = self.offered(0), self.offered(1)
        with mock.patch.object(self.starts._queue, "submit", side_effect=OSError("disk")):
            self.click(one)
            self.noted(one, job_sources.LIVE_OTHER)
        self.assertEqual(self.mark()["run"], one)
        self.refused(one, "going")  # once only: it may have begun
        self.assertNotIsInstance(self.press("stop_job", job_id=one), port.Refusal)
        self.nothing_runs()
        self.assertEqual(self.row(one), {})
        self.refused(one, "going")
        self.click(two)
        self.assertTrue(until(self.runs))
        self.assertEqual((self.mark()["run"], len(self.runs())), (two, 1))

    def test_neg_a_queue_that_raises_late_is_given_up_only_when_nothing_lives(self):
        for held in (True, False):
            with self.subTest(held=held):
                self.boot()
                run, submit = self.offered(), self.starts._queue.submit
                if held:
                    self.starve()

                def late(run_id):
                    submit(run_id)
                    self.starts._queue.pump()
                    raise OSError("disk")
                with mock.patch.object(self.starts._queue, "submit", side_effect=late):
                    self.click(run)
                    self.noted(run, job_sources.LIVE_OTHER)
                got = self.press("stop_job", job_id=run)
                if held:
                    self.assertNotIsInstance(got, port.Refusal)
                    self.assertFalse(self.starts._queue.waiting())  # it can never start any more
                    self.starts._sense = tsh.room
                    self.nothing_runs()
                else:  # its child lives: the mark is still in use
                    self.assertIsInstance(got, port.Refusal)
                    self.assertEqual((len(self.runs()), self.mark()["run"]), (1, run))
                self.host.stop(5.0)

    def test_neg_a_store_that_raises_keeps_the_claim(self):
        self.boot()
        run = self.offered()
        with mock.patch.object(self.starts._runs, "open_trial", side_effect=OSError("disk")) as store:
            self.click(run)
            self.noted(run, job_sources.LIVE_OTHER)
            self.refused(run, "going")
            self.assertEqual(store.call_count, 1)
        self.assertNotIn("go", self.row(run))
        self.nothing_runs()

    def test_neg_after_a_restart_the_start_press_says_how_to_start_it_again(self):
        self.boot()
        run = self.offered()
        self.host.stop(5.0)
        self.now += 7200  # V2RESTARTKEEP3: his yes ran out meanwhile; a good one comes back (test_face_restart_keep)
        self.boot(root=self.root, intake=LiveIntake(
            lambda mode, facts: {"end": "already_taken"} if mode in ("intake", "show") else facts))
        self.refused(run, "not_offered")
        self.assertTrue(until(lambda: run[5:] in (self.view().remaining_ids or ())))  # the new service has read the list
        self.press("remaining_start", item_id=run[5:21])
        said = "yeniden başlatmak için işi Kalanlar'a başka sözlerle yeniden ekle"
        self.assertTrue(until(lambda: any(said in r.text for r in self.view().rows)), [r.text for r in self.view().rows])
        self.nothing_runs()

    def test_neg_without_the_folders_there_is_no_click(self):
        self.folders.update(dict.fromkeys(ROOTS, ""))
        self.boot()
        run = self.approve()
        self.assertTrue(until(self.runs))
        self.assertIsInstance(self.press("work_go", job_id=run), port.Refusal)
        self.assertFalse(set(job_sources.LIVE_FLAGS) & set(self.runs()[0]))
        self.assertIsNone(self.mark())

    def test_neg_a_work_or_delivery_folder_inside_the_code_is_refused(self):
        code = self.temp / "code"
        (code / "in").mkdir(parents=True)
        self.patch(service_host, "CODE", code)
        for name, said in (("live_work_root", "kayıt klasörü JARVIS koduyla iç içe"),
                           ("live_delivery_root", "teslim klasörü JARVIS koduyla iç içe")):
            with self.subTest(name), mock.patch.dict(self.folders, {name: str(code / "in")}):
                self.boot()
                self.shut(self.approve(), said)
                self.host.stop(5.0)

    def test_the_click_in_the_built_service_reaches_the_live_ports(self):
        intake = LiveIntake()
        intake.facts = {"until": str(START_NOW + 86400)}
        self.boot(intake=intake)
        run = self.offered()
        self.now += 3 * 3600  # longer after the yes than a whole run may last
        self.click(run)
        self.assertTrue(until(self.runs))
        argv = self.runs()[0]
        pairs = dict(zip(argv[4::2], argv[5::2]))
        self.assertEqual([pairs[flag] for flag in job_sources.LIVE_FLAGS], [self.folders[name] for name in ROOTS])
        live, seen = work_proc._Live(pairs, {"held_lease": object()}), []
        root = self.temp / "live_delivery_root" / "tarif-defteri"
        job = NS(), NS(), root
        world = {"writer_command": "x", "reviewer_exe": "y", "writer_runner": NS(), "reviewer_runner": NS()}
        rows = [NS(seq=1, payload_json="{}")]  # the run's own record; the first live start writes its click to it
        ledger = NS(work_events=lambda asked: list(rows), append_work_event=rows.append)
        with mock.patch.object(work_proc, "_latest", return_value={"plan_hash": HASH}), \
                mock.patch.object(work_proc._Live, "_store", return_value=ledger), \
                mock.patch.object(work_proc._Live, "_load", return_value=job), \
                mock.patch.object(work_proc, "_finish_misfit", return_value=None), \
                mock.patch.object(work_proc, "_live_world", return_value=world), \
                mock.patch("jarvis.work_planner.brief_facts", return_value=("", {})), \
                mock.patch("jarvis.clarify.render_readback", return_value="brief"), \
                mock.patch("jarvis.work_live_boot.small_job_budget", return_value=object()), \
                mock.patch.object(work_live_ports, "live_ports", side_effect=lambda **kw: seen.append(kw) or "ports"):
            live.prepare(run)
            self.assertEqual((live._reason, live._ports), (None, "ports"))
            (self.state / job_sources.TRIAL_FILE).unlink()  # the control: the same child without the mark of the click
            shut = work_proc._Live(pairs, {})
            shut.prepare(run)
        self.assertEqual((shut._reason, shut._ports), ("live: closed", None))
        self.assertEqual([(kw["run_id"], kw["stage_root"], kw["work_root"]) for kw in seen],
                         [(run, Path(self.folders[ROOTS[0]]), Path(self.folders[ROOTS[1]]))])
        self.assertEqual(work_live_ports._moment(seen[0]["started"]).timestamp(), START_NOW + 3 * 3600)  # the time counts from it
        self.assertEqual([(row.seq, json.loads(row.payload_json)) for row in rows[1:]],
                         [(2, {work_proc.LIVE_CLICK: seen[0]["started"]})])


class LiveRowsTest(LiveCase):
    """HOSTPACK1: the three points of JOBFAULTS1 for a job that waits for its click or runs live."""

    texts, starve = tsh.StartHostTest.texts, ClickTest.starve

    def stop_as_it_starts(self, moment, local):
        """He presses Durdur on a row; before the queue hears of it the run starts, at the click or after the hold."""
        self.boot(own={})
        run, starts, cancels = self.offered(), self.starts, []
        room, real = starts._sense, starts.cancel
        if moment == "queue":
            self.starve()
            self.click(run)
            self.noted(run, "bellek ya da disk")

        def cancel(run_id):
            if moment == "click":
                self.click(run)
            starts._sense, starts._held = room, False
            starts._pump()
            self.assertTrue(until(self.runs))
            cancels.append(real(run_id))
            return cancels[-1]
        with mock.patch.object(starts, "cancel", cancel):
            if local:
                self.assertNotIsInstance(self.press("stop_job", job_id=run), port.Refusal)
            else:
                registry = self.host._registry
                nitro = registry.pair(registry.issue_code(START_NOW), "Nitro", START_NOW).key
                self.assertEqual(self.ask(nitro, TAIL, "stop_job", job_id=run), (200, None))
        self.assertEqual([getattr(c, "reason", c) for c in cancels], ["not_waiting"])
        row, = self.view().jobs["running"]
        self.assertEqual((row["id"], row["title"], row["state"]), (starts.running(run), "Tarif defteri", "durduruluyor"))
        self.assertIn(job_sources.LIVE_FLAGS[0], self.runs()[0])  # it is the real run that is being stopped
        self.assertNotIn("“Tarif defteri” sıradan çıkarıldı; hiç başlamadı.", self.texts())
        starts._pump()
        self.assertEqual((len(self.runs()), starts.waiting(), self.row(run)), (1, (), {}))
        self.refused(run, "running")  # its own run is still alive, being stopped
        self.assertEqual(self.host.stop(5.0), "stopped")

    def test_neg_a_stop_in_the_moment_a_live_run_starts_stops_it_once(self):
        for moment, local in (("click", True), ("click", False), ("queue", True), ("queue", False)):
            with self.subTest(moment=moment, local=local):
                self.stop_as_it_starts(moment, local)

    def test_a_failed_plan_names_its_reason_with_the_live_folders_set(self):
        failed = {"end": "plan_failed", "refusals": ["model_error", "no_slices"]}
        self.boot(intake=LiveIntake(lambda mode, facts: failed if mode == "intake" else facts))
        self.item()
        tsh.put_brief(self.root, self.view().remaining_ids[0])
        self.press("remaining_start", item_id=self.view().remaining_ids[0])
        said = "“Tarif defteri” başlatılamadı: plan çıkarılamadı (plan modeli yanıt vermedi)."
        self.assertTrue(until(lambda: said in self.texts()), self.texts())
        self.assertEqual((self.view().jobs.get("queued", ()), self.view().open_cards), ((), frozenset()))
        self.nothing_runs()

    def test_neg_a_phone_send_beside_a_live_job_is_no_job_of_the_day(self):
        self.patch(tsh, "service_config", NS(ServiceConfig=lambda port: service_config.ServiceConfig(
            port=port, telegram_enabled=True, **self.folders)))
        self.enterContext(mock.patch.object(job_sources.make, "__defaults__",  # the job records on the day of the test
                                            (lambda: self.now, *job_sources.make.__defaults__[1:])))
        clients = []
        tg = dict.fromkeys(service_host.TELEGRAM_KEYS, object())
        tg.update(redact=None, client=NS(call=lambda _m, _b: NS()))
        self.boot(telegram=lambda *_a: tg, phone_step=lambda _l, _g, client, *_a, **_k: clients.append(client),
                  phone_interval=0.01)
        self.assertTrue(until(lambda: clients))
        run = self.offered()
        for name in ("waits for its click", "runs live"):
            with self.subTest(name):
                before = self.host.day_text(self.now)
                clients[-1].call("sendMessage", {"text": "gizli"})
                self.assertIn("Telefona mesaj", [j.title for j in self.host._jobs.jobs()])  # the send went the wrapped way
                self.assertEqual(self.host.day_text(self.now), before)
            if name != "runs live":
                self.click(run)
                self.assertTrue(until(lambda: self.view().jobs["running"]))
        self.assertIn("Tarif defteri — sürüyor", before)  # the live run itself is a job of the day


class ChildTest(twi.IntakeBase):
    """The real child of the click, started as the service starts it, over a ledger in TEMP."""

    def ask(self, plan_hash):
        report = self.dir / "go.json"
        report.unlink(missing_ok=True)
        root = str(Path(job_sources.__file__).resolve().parents[1])
        clock = (f"import sys;sys.path.insert(0,{root!r});from datetime import datetime;from jarvis import work_intake;"
                 f"work_intake.read_approval.__kwdefaults__['clock']=lambda: datetime.fromisoformat({self.now.isoformat()!r});")
        done = subprocess.run([sys.executable, "-I", "-c", clock + job_sources.GO_CODE, "--run", twi.RUN, "--plan-hash", plan_hash,
                               "--db", str(self.db), "--report", str(report)], capture_output=True, timeout=60)
        return done.returncode, job_sources.read_intake_report(report)

    def test_the_real_child_tells_the_four_facts_only_after_the_yes(self):
        plan_hash = self.intake()["plan_hash"]
        self.assertEqual((1, {"end": "not_known"}), self.ask(plan_hash))
        self.approve(plan_hash)
        code, told = self.ask(plan_hash)
        self.assertEqual((0, "approved", twi.RUN, plan_hash), (code, told["end"], told["run"], told["plan_hash"]))
        self.assertEqual({"end", "run", "plan_hash", *job_sources.INTAKE_MORE}, set(told))
        self.assertEqual("proj", told["folder"])
        self.assertGreater(int(told["until"]), self.now.timestamp())
        self.assertEqual((1, {"end": "not_known"}), self.ask("0" * 64))


if __name__ == "__main__":
    unittest.main()
