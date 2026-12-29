"""VXMARK1: the click "Gerçekten çalıştır" on this PC opens the real run of ONE approved job.

Everything runs on service_host.build over a temporary root. The children are fakes: no Claude, no Codex, no network."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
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
            "En çok 3 oturum ve 2 düzeltme. Başlasın mı?")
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
        path = self.state / job_sources.TRIAL_FILE
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def nothing_runs(self):
        for _ in range(3):
            self.starts._pump()
        self.assertEqual((self.runs(), self.mark()), ([], None))

    def refused(self, run, reason, name="work_go"):
        self.assertEqual(self.press(name, job_id=run), port.Refusal(reason))

    def click(self, run):
        self.assertNotIsInstance(self.press("work_go", job_id=run), port.Refusal)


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
        self.assertIn(got.reason, ("going", "not_offered"))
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

    def test_the_click_in_the_built_service_reaches_the_live_ports(self):
        self.boot()
        run = self.offered()
        self.click(run)
        self.assertTrue(until(self.runs))
        argv = self.runs()[0]
        pairs = dict(zip(argv[4::2], argv[5::2]))
        self.assertEqual([pairs[flag] for flag in job_sources.LIVE_FLAGS], [self.folders[name] for name in ROOTS])
        live, seen = work_proc._Live(pairs, {"held_lease": object()}), []
        root = self.temp / "live_delivery_root" / "tarif-defteri"
        job = NS(), NS(), root
        with mock.patch.object(work_proc, "_latest", return_value={"plan_hash": HASH}), \
                mock.patch.object(work_proc._Live, "_store", return_value=object()), \
                mock.patch.object(work_proc._Live, "_load", return_value=job), \
                mock.patch.object(work_proc, "_finish_misfit", return_value=None), \
                mock.patch.object(work_proc, "_live_world", return_value={"writer_command": "x", "reviewer_exe": "y"}), \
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
