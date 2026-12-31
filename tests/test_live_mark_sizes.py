"""VYSIZE1: with "trial_passed": true in service.json the click on this PC also starts an approved medium or large plan.

Everything runs on service_host.build over a temporary root. The children are fakes: no Claude, no Codex, no network."""
import dataclasses
import json
import threading
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import job_sources, work_live_ports, work_plan, work_proc
from jarvis.clarify import AcceptanceExample, ProjectBrief
from jarvis.face import net_server, port, service_config, service_host
from jarvis.work_controls import Budget
from tests import test_live_chain as chain
from tests import test_live_mark as tlm
from tests.test_face_net_server import TAIL
from tests.test_face_service_host import HASH, START_NOW, until

UNREAD = "Planın bilgileri okunamadı"
ONLY_SMALL = "yalnız küçük bir plan"


class SizedIntake(tlm.LiveIntake):
    """The fake children for a plan of one size; ``drop``: facts of the click that its child does not tell."""

    def __init__(self, size, drop=()):
        super().__init__(lambda mode, facts: {**facts, "plan_size": size} if mode in ("intake", "show") else facts)
        self.drop = drop

    def __call__(self, argv):
        child = super().__call__(argv)
        if argv[3] == job_sources.GO_CODE and self.drop:
            path = Path(argv[argv.index("--report") + 1])
            told = json.loads(path.read_text(encoding="utf-8"))
            path.write_text(json.dumps({name: told[name] for name in told if name not in self.drop}), encoding="utf-8")
        return child


class SizedCase(tlm.LiveCase):
    passed = True  # the key of service.json in these tests

    def setUp(self):
        super().setUp()
        self.folders["trial_passed"] = self.passed

    def sized(self, size, drop=(), facts=None, **more):
        intake = SizedIntake(size, drop)
        intake.facts = facts or {}
        self.boot(intake=intake, **more)

    def shut(self, run, said):
        """The row says why, has no button, and a press starts nothing and writes no mark."""
        self.noted(run, said)
        self.assertNotIn("go", self.row(run))
        self.refused(run, "not_offered")
        self.nothing_runs()


class SizeGateTest(SizedCase):
    def test_neg_absent_false_or_text_true_admits_small_only(self):
        for text in ('{}', '{"trial_passed": false}', '{"trial_passed": "true"}', '{"trial_passed": 1}',
                     '{"trial_passed": null}', '{"trial_passed": [true]}', '{"trial_passed": {"on": true}}'):
            read = service_config.parse(text.encode())
            self.assertIsInstance(read, service_config.ServiceConfig, text)
            for size in ("medium", "large"):
                with self.subTest(text, size=size), mock.patch.dict(self.folders, trial_passed=read.trial_passed):
                    self.sized(size)
                    self.shut(self.approve(), ONLY_SMALL)
                    self.host.stop(5.0)
            with self.subTest(text, size="small"), mock.patch.dict(self.folders, trial_passed=read.trial_passed):
                self.sized("small")
                self.offered()
                self.host.stop(5.0)

    def test_neg_the_service_itself_takes_only_the_plain_true(self):
        """A config that did not come from the reader: the second check, in the built service."""
        for odd in ("true", 1, [True], None):
            with self.subTest(odd), mock.patch.dict(self.folders, trial_passed=odd):
                self.sized("large")
                self.shut(self.approve(), ONLY_SMALL)
                self.host.stop(5.0)

    def test_neg_a_key_written_twice_refuses_the_file(self):
        got = service_config.parse(b'{"trial_passed": false, "trial_passed": true}')
        self.assertIsInstance(got, service_config.Refusal)

    def test_neg_a_plan_without_a_budget_is_refused(self):
        for drop in (("sessions",), ("corrections",), ("sessions", "corrections", "until", "folder")):
            with self.subTest(drop):
                self.sized("large", drop)
                self.shut(self.approve(), UNREAD)
                self.host.stop(5.0)

    def test_neg_a_click_from_nitro_or_the_phone_is_refused(self):
        self.sized("large", own={})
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

    def test_neg_an_unapproved_plan_is_refused(self):
        self.sized("large")
        self.open_card()
        run = "item-" + self.view().remaining_ids[0]
        self.assertNotIn("go", self.row(run))
        self.refused(run, "not_offered")  # his card is open and he has not said yes
        self.nothing_runs()
        self.host.stop(5.0)
        for facts in ({"end": "not_approved"}, {"plan_hash": "f" * 64}, {"run": "item-other"}):
            with self.subTest(facts):  # the ledger does not hold a yes for this very plan
                self.sized("large", facts=facts)
                self.shut(self.approve(), UNREAD)
                self.host.stop(5.0)

    def test_neg_the_other_checks_of_the_click_still_hold_for_a_large_plan(self):
        self.sized("large", facts={"corrections": "0"})
        self.shut(self.approve(), "düzeltme hakkı vermiyor")
        self.host.stop(5.0)
        self.sized("large")
        run = self.offered()
        self.now = START_NOW + 3600
        self.starts._refresh()
        self.shut(run, "süresi doldu")
        self.now = START_NOW
        self.host.stop(5.0)
        with mock.patch.dict(self.folders, live_work_root=""):
            self.sized("large")
            self.shut(self.approve(), "kayıt klasörü")

    def test_neg_an_unknown_size_is_refused_with_the_key_on(self):
        self.sized("large")
        run = self.offered()
        for size, said in (("huge", ONLY_SMALL), ("", ONLY_SMALL), (None, UNREAD)):
            with self.subTest(size), mock.patch.dict(self.starts._facts[run], size=size):
                self.starts._refresh()
                self.shut(run, said)

    def test_the_key_is_read_once_at_the_start(self):
        with mock.patch.dict(self.folders, trial_passed=False):
            self.sized("large")
        self.folders["trial_passed"] = True
        self.host._config = dataclasses.replace(self.host._config, trial_passed=True)
        self.shut(self.approve(), ONLY_SMALL)  # written while it runs: the next start reads it
        self.host.stop(5.0)
        self.sized("large")
        self.offered()

    def test_an_ignored_value_is_counted_once(self):
        for text, want in (('{"trial_passed": "true"}', 1), ('{"trial_passed": 1}', 1), ('{"trial_passed": null}', 1),
                           ("{}", 0), ('{"trial_passed": false}', 0), ('{"trial_passed": true}', 0)):
            with self.subTest(text):
                read = service_config.parse(text.encode())
                self.assertEqual(read.trial_passed_ignored, bool(want))
                self.assertEqual(service_host.Host(self.temp, read, {})._counts["trial_passed_ignored"], want)
        self.assertEqual(service_host.Host(self.temp, NS(trial_passed_ignored=1), {})._counts["trial_passed_ignored"], 0)


class SizedRunTest(SizedCase):
    def test_the_question_never_names_fewer_sessions_than_the_run_may_use(self):
        """click_facts tells at most MAX_SESSIONS, but a medium or large run may use all that its plan allows."""
        self.assertEqual(service_host._TOLD_MOST, str(work_live_ports.MAX_SESSIONS))
        more = "En çok planında yazan sayıda oturum (10 veya daha fazla), parça başına"
        for size, told, want in (("small", "10", "En çok 10 oturum, parça başına"), ("medium", "10", more),
                                 ("large", "10", more), ("large", "9", "En çok 9 oturum, parça başına")):
            with self.subTest(size, told=told):
                self.sized(size, facts={"sessions": told})
                self.assertIn(want, self.row(self.offered())["go"])
                self.host.stop(5.0)

    def child(self, size, **caps):
        """The click in the built service, then the real child of that run up to its ports, over a real plan."""
        self.sized(size, facts={"until": str(START_NOW + 86400)})
        run = self.offered()
        self.click(run)
        self.assertTrue(until(self.runs))
        argv, root = self.runs()[0], self.temp / "live_delivery_root" / "tarif-defteri"
        live = work_proc._Live(dict(zip(argv[4::2], argv[5::2])), {"held_lease": object()})
        brief = ProjectBrief(
            goal="add two numbers", users="me", platform="Windows", target_location=str(root),
            definition_of_done="the sum is right",
            acceptance_examples=(AcceptanceExample("2 and 3 give 5", check="unit test"),),
            constraints="none", out_of_scope="a window", data_sensitivity="private", outgoing_or_money=False)
        plan = work_plan.Plan(
            goal="add two numbers", project_root=str(root),
            slices=(work_plan.PlanSlice("S1", "the sum", chain.TARGETS, ("contract-1",)),), targets=chain.TARGETS,
            connector_classes=(), operation_classes=("stage_write",),
            checks=(work_plan.PlanCheck("contract-1", ("python", "-m", "unittest", "tests.test_adder"), 60, 4096, ()),),
            budgets=work_plan.PlanBudget(**{"worker_sessions": 24, "revisions_per_slice": 2, "failed_slices": 1,
                                            "wall_clock_seconds": 7200, "model_calls": 9, **caps}),
            child_count=1, expires_at=4102444800, new_dependencies=())
        seen, ports = [], mock.Mock(return_value={"worker": None, "run_check": None})
        world = {"writer_command": "x", "reviewer_exe": "y", "writer_runner": NS(), "reviewer_runner": NS()}
        rows = self.rows = [NS(seq=1, payload_json="{}")]  # the run's own record; what a live start writes is kept here
        ledger = NS(work_events=lambda asked: list(rows), append_work_event=rows.append)
        for patch in (  # until the end of the test: the step reads the plan again
                mock.patch.object(work_proc, "_latest", return_value={"plan_hash": HASH}),
                mock.patch.object(work_proc._Live, "_store", return_value=ledger),
                mock.patch.object(work_proc._Live, "_load", return_value=(plan, brief, root)),
                mock.patch.object(work_proc, "_finish_misfit", return_value=None),
                mock.patch.object(work_proc, "_live_world", return_value=world),
                mock.patch("jarvis.clarify.render_readback", return_value="brief"),
                mock.patch.object(work_live_ports, "live_ports", side_effect=lambda **kw: seen.append(kw) or ports)):
            patch.start()
            self.addCleanup(patch.stop)
        live.prepare(run)
        return live, run, plan, seen

    def test_a_large_job_started_by_the_click_in_the_built_service_stays_in_its_budget(self):
        live, run, plan, seen = self.child("large")
        self.assertIsNone(live._reason)
        self.assertEqual([kw["budget"] for kw in seen], [Budget(24, 7200, 9)])  # the caps of the approved plan, no more
        self.assertEqual(live.budget, Budget(24, 7200, 9))
        with mock.patch("jarvis.work_live_boot.boot_ports", side_effect=lambda *a, **k: {"boot": 1}):
            self.assertEqual(live.deps(run, NS(ordinal=1))["model_call_cap"], 9)
            live.budget = Budget(24, 7200, 10)  # one call more than the plan: the step gets nothing to work with
            self.assertEqual(live.deps(run, NS(ordinal=1)), {})
        self.assertIn("budget: the job's budget allows 10 model calls, its plan 9", live._reason)

    def test_neg_a_mark_of_another_size_than_the_plan_starts_nothing(self):
        live, _run, _plan, seen = self.child("medium")
        self.assertEqual((live._reason, live._ports, seen), ("live: too_large", None, []))

    def test_a_click_marks_the_plan_with_its_size(self):
        self.assertIs(service_config.parse(b'{"trial_passed": true}').trial_passed, True)
        for size in ("small", "medium", "large"):
            with self.subTest(size):
                self.sized(size)
                run = self.offered()
                self.nothing_runs()  # the key alone starts nothing
                self.click(run)
                self.assertTrue(until(self.runs))
                self.assertEqual([self.mark()[name] for name in ("run", "plan_hash", "size")], [run, HASH, size])
                self.work.children[-1].close()
                self.assertTrue(until(lambda: self.mark() is None))
                self.host.stop(5.0)

    def test_neg_eight_clicks_at_once_and_one_from_nitro_start_one_large_run(self):
        self.sized("large", own={})
        registry = self.host._registry
        nitro = registry.pair(registry.issue_code(START_NOW), "nitro", START_NOW).key
        run, key, gate, got, far = self.offered(), self.own["key"], threading.Barrier(9), [], []

        def press(n):
            gate.wait(30)
            if n == 8:
                far.append(self.ask(nitro, TAIL, "work_go", job_id=run)[1])
            else:
                got.append(self.ask(key, net_server.LOOPBACK, "work_go", job_id=run)[1] if n % 2
                           else self.press("work_go", job_id=run))
        threads = [threading.Thread(target=press, args=(n,)) for n in range(9)]
        for step in (threading.Thread.start, threading.Thread.join):
            for thread in threads:
                step(thread)
        self.assertEqual(far, [port.Refusal("local_only")])
        self.assertEqual((len(got), sum(type(one) is port.Refusal for one in got)), (8, 7), got)
        self.assertTrue(until(self.runs))
        self.starts._pump()
        self.assertEqual((len(self.runs()), self.mark()["run"], self.mark()["size"]), (1, run, "large"))
