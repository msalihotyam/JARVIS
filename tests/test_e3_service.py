"""E3SERVICE1: the alert ladder inside the service, on the host that service_host.build makes, for both PCs."""
import contextlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import attn_ledger, attn_run, attn_tg, day_summary, job_sources, work_proc
from jarvis import job_registry as jr
from jarvis.face import port, service_host, wire
from tests import test_face_host_parity as parity_mod
from tests.test_attn_events import MS, NOW, job
from tests.test_face_host_feed import NOW as HOST_NOW
from tests.test_face_local_service import until
from tests.test_face_net_server import req
from tests.test_job_sources import Child

ID = "data_loss_risk:disk1"
ALERT_ROW = {row.name: row for row in parity_mod.ROWS}["alert"]
HERE = (lambda: 1000, lambda: False, lambda: 5)
AWAY = (lambda: 10**7, lambda: True, lambda: 5)
NIGHT = NOW - 8 * 3600  # 04:00 in Istanbul
EVENING = HOST_NOW + 11 * 3600  # 22:00 in Istanbul


def leave():
    raise SystemExit(3)


def ladder_live(case):
    """The mode after the silent trial. It is not reachable in the product: attn_run and attn_tg only know "shadow"."""
    for module in (attn_run, attn_tg):
        patch = mock.patch.object(module, "MODES", ("shadow", "live"))
        patch.start()
        case.addCleanup(patch.stop)


class HostCase(parity_mod.ParityCase):
    recovered = {"end": "done", "runs": []}  # the report of the recovery child of runs()

    def setUp(self):
        patch = mock.patch.object(parity_mod, "ROWS", ())  # no other traffic on the host
        patch.start()
        self.addCleanup(patch.stop)

    def up(self, mode="shadow", focus=HERE, **more):
        run = self.start(attention_mode=mode, attention_focus=focus, **more)
        run.ledger = run.root / "talk" / "state" / "attention.jsonl"
        return run

    def urgent(self, run, key=ID, step="ring"):
        self.assertIs(True, attn_ledger.raise_alert(run.ledger, key, "A", HOST_NOW))
        run.host._attention.changed()
        self.assertTrue(until(lambda: self.has(run, key, step)), run.host._attention._loop.problems)

    def runs(self, jobs, root, state, boot):
        """The real WorkRuns of the service; its child is a fake whose report the test writes."""
        self.launched = []
        jobs._clock = lambda: HOST_NOW  # the time of the ladder of this service

        def launch(argv):
            child, path, self.argv = Child(), Path(argv[argv.index("--report") + 1]), argv
            if "--run" not in argv:  # the recovery child of a start: it is over at once
                path.write_text(json.dumps(self.recovered), "utf-8")
                child.live = False
            self.launched.append((child, path))
            return child
        return job_sources.WorkRuns(jobs, root, state, boot, launch=launch, available=lambda: True, poll=0.01)

    def end_run(self, run, run_id, title=None, **report):
        """A run of the service whose child ended with this report; returns its job id."""
        job_id = run.host._work.start(run_id, title)
        self.assertIsInstance(job_id, str)
        child, path = self.launched[-1]
        path.write_text(json.dumps({"runs": [], **report}), "utf-8")
        child.live = False
        self.assertTrue(until(lambda: any(j.id == job_id and j.ended is not None for j in run.host._jobs.jobs())))
        run.host._attention.changed()
        return job_id

    def told(self, run):
        """{alert id: its state} of what the ladder stored."""
        known = attn_ledger.load(run.ledger)
        return {key: alert.state for key, alert in known.items()} if type(known) is dict else known

    def has(self, run, key, step):
        known = attn_ledger.load(run.ledger)
        return type(known) is dict and key in known and step in {name for name, _ in known[key].steps}

    def views(self, run):
        return run.remote_view(), run.local_view()

    def raw(self, run):
        return run.ask(req("GET", "/view?since=0", key=run.key))


class ShadowTest(HostCase):
    def quiet(self, mode):
        run = self.up(mode)
        before = self.raw(run)
        self.urgent(run)
        run.host._attention.changed()  # reads the ledger again: the recorded ring is still not shown
        for view in self.views(run):
            self.assertEqual(("idle", None), (view.ring, view.alert))
        self.assertEqual(before, self.raw(run))
        loop = run.host._attention._loop
        self.assertTrue(until(lambda: loop.last is not None))  # the step is in the ledger before its pass is over
        self.assertEqual("shadow", loop.last.mode)
        return run

    def test_neg_shadow_leaves_ring_unchanged(self):
        self.quiet("shadow")

    def test_neg_live_is_not_reachable_from_the_part(self):
        for mode in ("live", ["live"], None):
            with self.subTest(mode=mode):
                self.quiet(mode)

    def test_neg_the_default_part_is_shadow(self):
        parts = service_host.default_parts()
        self.assertEqual("shadow", parts["attention_mode"])
        self.assertIsNone(parts["attention_runs"]())  # nobody knows the runs yet: not "there are none"

    def test_neg_missing_run_facts_are_said_once_per_start(self):
        for known, said in ((False, 1), (False, 1), (True, 0)):  # since E3FACTS1 the part "work" knows its runs
            with self.subTest(known=known), \
                    contextlib.nullcontext() if known else mock.patch.object(job_sources.WorkRuns, "attention", lambda _self: None):
                run = self.up(work=self.runs)
                self.urgent(run)
                run.host._attention._loop.changed()
                self.assertEqual(said, sum("iş koşularının bilgisi yok" in line for line in run.lines))
                self.assertFalse([p for p in run.host._attention._loop.problems if p.startswith(("runs", "waiting"))])

    def test_neg_the_windows_survive_a_broken_ladder(self):
        good = {"id": ID, "tier": "A", "text": "x", "step": "ring"}
        press = {"name": "alert_seen", "alert_id": ID}
        run = self.up()
        said = lambda ladder: (setattr(run.service._inner, "_attention", ladder), run.service._inner.redraw(),  # noqa: E731
                               run.service.send(press, port.LOCAL_DEVICE))[2]
        for name, shown in (("none", lambda: None), ("odd", lambda: {"id": "x y\n", "tier": "Z", "text": 5}), ("type", lambda: [good]),
                            ("more", lambda: {**good, "tier": "Z"}), ("raises", leave_plainly)):
            with self.subTest(shown=name):
                said(NS(command=lambda: None, shown=lambda: dict(good), seen=lambda _id: attn_ledger.Refused("unreadable")))
                self.assertEqual([good, good], [view.alert for view in self.views(run)])  # it was there and has to go
                self.assertIsInstance(said(NS(command=lambda: None, shown=shown, seen=lambda _id: True)), port.Refusal)
                self.assertEqual([None, None], [view.alert for view in self.views(run)])
        shown = lambda: dict(good)  # noqa: E731
        with self.subTest("command raises"):
            self.assertIsInstance(said(NS(command=leave_plainly, shown=shown, seen=lambda _id: True)), port.Command)
        for name, seen, reason in (("raises", lambda _id: leave_plainly(), "save_failed"), ("odd", lambda _id: 1, "save_failed"),
                                   ("refused", lambda _id: attn_ledger.Refused("unreadable"), "unreadable")):
            with self.subTest(seen=name):
                self.assertEqual(port.Refusal(reason), said(NS(command=lambda: None, shown=shown, seen=seen)))
                self.assertEqual([good, good], [view.alert for view in self.views(run)])
        run.service._inner._attention = None  # the ladder went away and the view still shows the alert
        self.assertEqual(port.Refusal("not_available"), run.service.send(press, port.LOCAL_DEVICE))

    def test_neg_a_list_that_fails_leaves_the_day_text(self):
        run = self.up()
        run.host._attention.unseen_lines = lambda _wall: leave_plainly()
        self.assertEqual("Bugün kayıtlı iş yok.", run.host.day_text(HOST_NOW))

    def test_neg_alert_error_does_not_stop_the_service(self):
        for name, more, problem in (
                ("runs", {"attention_runs": leave}, "runs:source_failed"),
                ("focus", {"focus": (leave, leave, leave)}, None),
                ("screen", {"screen": lambda _t: leave()}, None)):
            with self.subTest(broken=name):
                run = self.up(**more)
                self.urgent(run)  # the loop still runs
                if problem:
                    loop = run.host._attention._loop
                    self.assertTrue(until(lambda: problem in loop.problems), loop.problems)
                self.assertEqual("idle", run.local_view().ring)
                self.assertEqual(200, self.raw(run)[0])

    def test_neg_a_ladder_that_cannot_be_built_is_said_and_the_service_runs(self):
        run = self.up(focus=None)
        self.assertIsNone(run.host._attention)
        self.assertEqual(1, sum("uyarılar başlatılamadı" in line for line in run.lines))
        self.assertEqual("idle", run.local_view().ring)
        self.assertEqual(200, self.raw(run)[0])
        self.assertEqual("Bugün kayıtlı iş yok.", run.host.day_text(HOST_NOW))

    def test_neg_a_ladder_that_does_not_start_is_said(self):
        for name, start in (("refused", lambda _self: False), ("raises", lambda _self: leave_plainly())):
            with self.subTest(name), mock.patch.object(service_host._Attention, "start", start):
                run = self.up()
                self.assertEqual(1, sum("uyarılar başlatılamadı" in line for line in run.lines))
                self.assertEqual("idle", run.local_view().ring)

    def test_neg_test_service_never_uses_the_real_ledger_path(self):
        used, checkout = [], Path(service_host.__file__).resolve().parents[2]
        real, there = attn_ledger.load, (checkout / "talk" / "state" / "attention.jsonl").exists()

        def load(path):
            used.append(Path(path))
            return real(path)

        with mock.patch.object(attn_ledger, "load", load):
            run = self.up()
            self.urgent(run)
        self.assertTrue(used)
        self.assertEqual({run.ledger.resolve()}, {path.resolve() for path in used})
        self.assertEqual(run.root.resolve() / "build" / "pano", run.host._attention._pano)
        self.assertEqual(there, (checkout / "talk" / "state" / "attention.jsonl").exists())

    def test_the_loop_starts_and_ends_with_the_service(self):
        run = self.up()
        ladder = run.host._attention
        self.assertIs(False, ladder._loop.start())  # it runs already
        run.host.stop(5.0)
        self.assertIsNone(run.host._attention)
        self.assertFalse([t for t in threading.enumerate() if t.name in ("attention", "attn-close")])

    def test_neg_a_ladder_that_does_not_end_keeps_the_stop_open(self):
        run = self.up()
        gate, real, closes = threading.Event(), run.host._attention.close, []
        self.addCleanup(gate.set)
        run.host._attention.close = lambda: (closes.append(1), gate.wait(30), real())
        stopped, quiet = [], run.host._quiet_stop
        run.host._quiet_stop = lambda part, *more: (stopped.append(part), quiet(part, *more))[1]
        self.assertEqual("still_running", run.host.stop(0.2))
        self.assertNotIn(run.service, stopped)  # the ladder may still ask it to draw
        gate.set()
        self.assertNotEqual("still_running", run.host.stop(5.0))
        self.assertEqual([1], closes)  # the second stop waits for the first close

    def test_neg_the_ladder_ends_while_the_rest_stops_and_needs_no_time_of_its_own(self):
        run = self.up()
        done, real, saw = threading.Event(), run.host._attention.close, []
        run.host._attention.close = lambda: (real(), done.set())
        run.host._save_jobs = lambda _end: saw.append(done.wait(20))  # a step that comes before the ladder is waited for
        run.host.stop(5.0)
        self.assertIs(True, saw[0])

    def test_neg_a_stop_without_a_thread_for_the_ladder_is_open_and_tried_again(self):
        run, real = self.up(), threading.Thread

        def none_left(*args, **more):
            if more.get("name") == "attn-close":
                raise RuntimeError("can't start new thread")
            return real(*args, **more)

        saved = []
        run.host._save_jobs = lambda _end: saved.append(1)
        with mock.patch.object(service_host.threading, "Thread", none_left):
            self.assertEqual("still_running", run.host.stop(5.0))
        self.assertEqual([1], saved)  # the rest stops all the same
        self.assertIsNotNone(run.host._attention)
        self.assertEqual("stopped", run.host.stop(5.0))


class RunFactsTest(HostCase):
    """E3FACTS1: what the child of a run reports reaches the ladder of the built service, and nothing else of it."""

    def told_after(self, run, run_id, *wanted, **report):
        """Ends run_id with this report and waits for exactly these alerts {id: state}."""
        job_id = self.end_run(run, run_id, **report)
        wanted = {key.replace("JOB", job_id): state for key, state in dict(wanted).items()}
        until(lambda: self.told(run) == wanted)
        run.host._attention.changed()  # and one more pass changes nothing
        self.assertEqual(wanted, self.told(run), run.host._attention._loop.problems)
        return job_id

    def again(self, run, recovered):
        """The service starts again over the same folder."""
        run.host.stop(5.0)
        self.recovered = recovered
        db = run.host._work._db  # E3FACTS1FIX: under the TEMP root of this test; without the file no recovery child starts
        db.parent.mkdir(parents=True, exist_ok=True)
        db.touch()
        with mock.patch.object(parity_mod, "make_root", lambda _case: run.root):
            run = self.up(work=self.runs)
        self.assertEqual([f"recover-{run.host._work._boot}.json"], [path.name for _child, path in self.launched])
        return run

    def waits_then_restart(self, recovered):
        """r1 waits for his acceptance and its alert is open; then the service starts again with this recovery report."""
        at = (HOST_NOW - 60) * 1000
        key = f"run_decision:r1:{at}"
        run = self.up(work=self.runs)
        self.told_after(run, "r1", (key, "open"), end="done", waits=[["r1", "acceptance", at]])
        return self.again(run, recovered), key

    def test_neg_an_unknown_run_state_gives_no_alert(self):
        at = HOST_NOW * 1000
        for waits in ([["r1", "unknown", 0]], [["r1", "paused", at]], [["r2", "blocked", at]], [["r1", "blocked", "x"]], "blocked"):
            with self.subTest(waits=waits):
                run = self.up(work=self.runs)
                self.told_after(run, "r1", end="failed", waits=waits)  # neither the wait nor "failed"
                loop = run.host._attention._loop
                self.assertTrue(until(lambda: "runs:bad_row" in loop.problems), loop.problems)
                self.assertEqual(1, loop.problems.count("runs:bad_row"))
                self.assertEqual({}, self.told(run))
                self.assertIsNone(run.host._attention.shown())

    def test_neg_a_waiting_run_is_not_told_as_finished(self):
        run, at = self.up(work=self.runs), (HOST_NOW - 60) * 1000
        self.told_after(run, "r1", (f"run_decision:r1:{at}", "open"), end="done", waits=[["r1", "acceptance", at]])
        self.told_after(run, "r2", (f"run_decision:r1:{at}", "open"), ("job_done:JOB:%d" % (HOST_NOW * 1000), "open"), end="done")

    def test_neg_a_restart_gives_no_second_alert(self):
        at = (HOST_NOW - 60) * 1000
        waits = [["r1", "acceptance", at]]
        key = f"run_decision:r1:{at}"
        run = self.up(work=self.runs)
        self.told_after(run, "r1", (key, "open"), end="done", waits=waits)
        self.assertTrue(until(lambda: self.has(run, key, "toast")))
        steps = attn_ledger.load(run.ledger)[key].steps
        run = self.again(run, {"end": "done", "runs": ["r1"], "waits": waits})
        # E3FACTS1FIX: the recovery child handed the wait over, before any resumed child ended
        self.assertEqual([("r1", "acceptance", at)], [(f.run_id, f.word, f.at_ms) for f in run.host._work.facts()])
        self.told_after(run, "r1", (key, "open"), end="done", waits=waits)  # the resumed child: the same wait
        self.assertEqual(steps, attn_ledger.load(run.ledger)[key].steps)  # no step was given twice

    def test_an_answer_given_before_a_restart_is_over(self):
        now = HOST_NOW * 1000
        for name, recovered, end in (("named", {"end": "done", "runs": ["r1"]}, "done"),  # CLREV F1 (a)
                                     ("left_out", {"end": "done", "runs": []}, "done"),  # CLREV F1 (b)
                                     ("failed", {"end": "done", "runs": []}, "failed")):
            with self.subTest(name):
                run, key = self.waits_then_restart(recovered)
                self.assertEqual((), run.host._work.facts())  # nothing in memory tells of the wait
                lost = [(f"job_unknown_outcome:{j.id}:{now}", "open") for j in run.host._jobs.jobs() if j.state == "unknown_outcome"]
                self.assertEqual(len(recovered["runs"]), len(lost))
                # the resumed child, after his answer
                self.told_after(run, "r1", (key, "over"), (f"job_{end}:JOB:{now}", "open"), *lost, end=end)
                remote, local = self.views(run)  # both windows of the service; shadow shows nobody anything
                self.assertEqual((None, None), (remote.alert, local.alert))

    def test_neg_an_end_that_says_nothing_of_the_wait_keeps_the_alert_open_after_a_restart(self):
        for end in ("interrupted", "busy", "no_db"):
            with self.subTest(end):
                run, key = self.waits_then_restart({"end": "done", "runs": []})
                # the alert of the failed job proves a pass of the ladder after that end
                self.told_after(run, "r1", (key, "open"), ("job_failed:JOB:%d" % (HOST_NOW * 1000), "open"), end=end)
                self.assertEqual((), run.host._work.facts())

    def end_raw(self, run, run_id, write):
        """Ends run_id with what ``write(path)`` leaves at the place of its report; its job id."""
        job_id = run.host._work.start(run_id, None)
        self.assertIsInstance(job_id, str)
        child, path = self.launched[-1]
        write(path)
        child.live = False
        self.assertTrue(until(lambda: any(j.id == job_id and j.ended is not None for j in run.host._jobs.jobs())))
        run.host._attention.changed()
        return job_id

    def unknown_end(self, run, key):
        """After an end whose wait nobody read: the alert is open, no other one began, and it is one named problem."""
        loop = run.host._attention._loop
        self.assertTrue(until(lambda: "runs:bad_row" in loop.problems), loop.problems)
        run.host._attention.changed()
        self.assertEqual(1, loop.problems.count("runs:bad_row"))
        self.assertEqual({key: "open"}, self.told(run))
        self.assertEqual(["unknown"], [fact.word for fact in run.host._work.facts()])
        remote, local = self.views(run)  # both windows of the service; shadow shows nobody anything
        self.assertEqual((None, None), (remote.alert, local.alert))

    def dead_child(self):
        """A real run child that cannot open the store: it writes its own report at ``path``."""
        def write(path):
            argv = self.argv[self.argv.index("--mode"):]  # what the service gave this child
            with mock.patch("jarvis.memory.SQLiteMemoryStore", side_effect=OSError("store")):
                self.assertEqual(1, work_proc.main(argv, drive=lambda *_a: {}, steps=lambda _c, _r: []))
            self.assertEqual("failed", json.loads(path.read_text("utf-8"))["end"])
        return write

    def test_neg_an_unread_wait_after_a_restart_closes_no_alert(self):
        run, key = self.waits_then_restart({"end": "done", "runs": []})
        self.assertEqual((), run.host._work.facts())  # nothing in memory tells of the wait
        self.end_raw(run, "r1", self.dead_child())
        self.unknown_end(run, key)

    def test_neg_a_damaged_report_closes_no_alert(self):
        for name, write in (("no report or killed", lambda _path: None),
                            ("empty", lambda path: path.write_bytes(b"")),
                            ("cut off", lambda path: path.write_bytes(b'{"end": "failed", "ru')),
                            ("not text", lambda path: path.write_bytes(b"\xff\xfe\x00")),
                            ("another end", lambda path: path.write_bytes(b'{"end": "fine", "runs": []}'))):
            with self.subTest(name):
                run, key = self.waits_then_restart({"end": "done", "runs": []})
                self.end_raw(run, "r1", write)
                self.unknown_end(run, key)

    def test_the_same_wait_is_told_again_after_an_unknown_end(self):
        run, key = self.waits_then_restart({"end": "done", "runs": []})
        at = int(key.rsplit(":", 1)[1])
        steps = attn_ledger.load(run.ledger)[key].steps
        self.end_raw(run, "r1", self.dead_child())
        self.unknown_end(run, key)
        self.told_after(run, "r1", (key, "open"), end="done", waits=[["r1", "acceptance", at]])
        self.assertEqual([("r1", "acceptance", at)], [(f.run_id, f.word, f.at_ms) for f in run.host._work.facts()])
        self.assertEqual(steps, attn_ledger.load(run.ledger)[key].steps)  # the same alert went on: no step again
        self.assertTrue(until(lambda: "runs:bad_row" not in run.host._attention._loop.problems))
        self.told_after(run, "r1", (key, "over"), ("job_done:JOB:%d" % (HOST_NOW * 1000), "open"), end="done")

    def test_neg_no_worker_text_reaches_the_ladder(self):
        run, at = self.up(work=self.runs), (HOST_NOW - 60) * 1000
        prose = "Worker-Prosa-7431"
        self.end_run(run, "r1", "Tarif defteri", end="failed", reason=prose, waits=[["r1", "blocked", at]])
        self.assertTrue(until(lambda: self.told(run) == {f"run_blocked:r1:{at}": "open"}), self.told(run))
        facts = run.host._work.facts()
        self.assertEqual((job_sources.RunFact("r1", "Tarif defteri", "blocked", at),), facts)
        for text in (run.ledger.read_text("utf-8"), str(facts), str(run.host._work.attention()), str(run.host._attention.shown())):
            self.assertNotIn(prose, text)
        self.assertNotIn("Tarif", run.ledger.read_text("utf-8"))

    def test_a_blocked_run_is_an_alert(self):
        at = (HOST_NOW - 60) * 1000
        for word, kind in (("blocked", "run_blocked"), ("decision", "run_decision")):
            with self.subTest(word):
                run, key = self.up(work=self.runs), f"{kind}:r1:{at}"
                before = self.raw(run)
                self.told_after(run, "r1", (key, "open"), end="failed", waits=[["r1", word, at]])
                self.assertTrue(until(lambda key=key, run=run: self.has(run, key, "ring")))
                remote, local = self.views(run)  # both windows of the service; shadow shows nobody anything
                self.assertEqual((None, None), (remote.alert, local.alert))
                self.assertEqual((200, 200), (before[0], self.raw(run)[0]))

    def test_an_answered_wait_is_over(self):
        at = (HOST_NOW - 60) * 1000
        for word, kind in (("acceptance", "run_decision"), ("blocked", "run_blocked")):
            with self.subTest(word):
                run, key = self.up(work=self.runs), f"{kind}:r1:{at}"
                self.told_after(run, "r1", (key, "open"), end="done", waits=[["r1", word, at]])
                self.told_after(run, "r1", (key, "over"), ("job_done:JOB:%d" % (HOST_NOW * 1000), "open"), end="done")

    def test_a_failed_run_is_an_alert(self):
        run = self.up(work=self.runs)
        key = "job_failed:%s:%d" % (self.told_after(
            run, "r1", ("job_failed:JOB:%d" % (HOST_NOW * 1000), "open"), end="failed"), HOST_NOW * 1000)
        self.assertTrue(until(lambda: self.has(run, key, "ring")))


class LiveTest(HostCase):
    """The ladder after his answer: the same wiring with the mode opened by the test alone."""

    def setUp(self):
        super().setUp()
        ladder_live(self)

    def gone(self, run):
        return all((view.ring, view.alert) == ("idle", None) for view in self.views(run))

    def test_ring_needs_you_until_seen(self):
        run = self.up("live")
        self.urgent(run, step="toast")
        self.assertTrue(until(lambda: run.local_view().alert is not None))
        for view in self.views(run):
            self.assertEqual("needs_you", view.ring)
            self.assertEqual((ID, "A"), (view.alert["id"], view.alert["tier"]))
        run.host._attention.changed()  # nothing but "seen" takes it away
        self.assertEqual(["needs_you"] * 2, [view.ring for view in self.views(run)])
        got = run.service.send({"name": "alert_seen", "alert_id": ID}, port.LOCAL_DEVICE)
        self.assertIsInstance(got, port.Command)
        self.assertTrue(self.gone(run))
        self.assertEqual("seen", attn_ledger.load(run.ledger)[ID].state)

    def test_the_parity_row_of_the_alert(self):
        row = ALERT_ROW._replace(absent=None)  # live shows what the table calls absent in shadow
        run = self.up("live")
        self.urgent(run, step="toast")
        self.assertTrue(until(lambda: run.local_view().alert is not None))
        with mock.patch.object(parity_mod, "ROWS", (row,)):
            self.assertEqual([], parity_mod.parity(run))

    def far_press(self, run, key=ID):
        """"Gördüm" from the Nitro: the refusal, or None when it was taken."""
        body = wire.encode_command(port.Command("alert_seen", alert_id=key))
        status, answer = run.ask(req("POST", "/command", body, run.key))
        self.assertEqual(200, status)
        return wire.decode_command_response(answer)[0]

    def test_neg_the_nitro_cannot_say_seen_for_an_alert_that_is_not_shown(self):
        run = self.up("live")
        self.assertEqual(port.Refusal("unknown_alert"), self.far_press(run))  # none is open yet
        self.urgent(run, step="toast")
        self.assertTrue(until(lambda: run.remote_view().alert is not None))
        self.assertEqual(port.Refusal("unknown_alert"), self.far_press(run, "data_loss_risk:disk2"))
        self.assertEqual("open", attn_ledger.load(run.ledger)[ID].state)
        self.assertEqual("needs_you", run.local_view().ring)

    def test_neg_a_revoked_nitro_leaves_the_ring(self):
        run = self.up("live")
        self.urgent(run, step="toast")
        self.assertTrue(until(lambda: run.remote_view().alert is not None))
        run.host._registry.revoke(run.device)
        body = wire.encode_command(port.Command("alert_seen", alert_id=ID))
        self.assertEqual((401, b""), run.ask(req("POST", "/command", body, run.key)))
        self.assertEqual("open", attn_ledger.load(run.ledger)[ID].state)
        self.assertEqual("needs_you", run.local_view().ring)

    def test_seen_from_the_second_pc_ends_the_ring(self):
        run = self.up("live")
        self.urgent(run, step="toast")
        self.assertTrue(until(lambda: run.remote_view().alert is not None))
        self.assertIsNone(self.far_press(run))
        self.assertTrue(self.gone(run))  # on both PCs
        self.assertEqual("seen", attn_ledger.load(run.ledger)[ID].state)
        self.assertEqual(port.Refusal("unknown_alert"), self.far_press(run))  # a second press finds nothing open

    def test_race_the_nitro_and_this_pc_say_seen_at_once(self):
        run = self.up("live")
        self.urgent(run, step="toast")
        self.assertTrue(until(lambda: run.local_view().alert is not None))
        gate, got, marks, real = threading.Barrier(2, timeout=20), {}, [], attn_ledger.mark_seen

        def mark(path, key, at):
            marks.append(real(path, key, at))
            return marks[-1]

        def far():
            gate.wait()
            got["far"] = self.far_press(run) is None

        def here():
            gate.wait()
            got["here"] = type(run.service.send({"name": "alert_seen", "alert_id": ID}, port.LOCAL_DEVICE)) is port.Command

        with mock.patch.object(attn_ledger, "mark_seen", mark):
            threads = [threading.Thread(target=one) for one in (far, here)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual([False, True], sorted(got.values()))
        self.assertEqual(1, marks.count(True))
        self.assertTrue(self.gone(run))

    def test_neg_seen_for_another_or_no_alert_is_refused(self):
        run = self.up("live")
        command = {"name": "alert_seen", "alert_id": ID}
        self.assertIsInstance(run.service.send(command, port.LOCAL_DEVICE), port.Refusal)
        self.urgent(run, step="toast")
        self.assertTrue(until(lambda: run.local_view().alert is not None))
        got = run.service.send({**command, "alert_id": "data_loss_risk:disk2"}, port.LOCAL_DEVICE)
        self.assertIsInstance(got, port.Refusal)
        self.assertEqual("needs_you", run.local_view().ring)

    def test_a_valid_command_alone_says_that_he_is_here(self):
        run, press = self.up("live"), {"name": "alert_seen", "alert_id": ID}
        with mock.patch.object(run.host._attention, "command") as here:
            self.assertIsInstance(run.service.send(press, port.LOCAL_DEVICE), port.Refusal)  # nothing is shown yet
            self.assertEqual(0, here.call_count)
            self.urgent(run, step="toast")
            self.assertTrue(until(lambda: run.local_view().alert is not None))
            self.assertIsInstance(run.service.send(press, port.LOCAL_DEVICE), port.Command)
            self.assertEqual(1, here.call_count)

    def test_race_two_windows_say_seen_once(self):
        run = self.up("live")
        self.urgent(run, step="toast")
        self.assertTrue(until(lambda: run.local_view().alert is not None))
        gate, got, calls, real = threading.Barrier(2, timeout=20), [], [], attn_ledger.mark_seen

        def mark(path, key, at):
            answer = real(path, key, at)
            calls.append(answer)
            return answer

        def press():
            gate.wait()
            got.append(run.service.send({"name": "alert_seen", "alert_id": ID}, port.LOCAL_DEVICE))

        with mock.patch.object(attn_ledger, "mark_seen", mark):
            threads = [threading.Thread(target=press) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual({port.Command, port.Refusal}, {type(answer) for answer in got})
        self.assertEqual(1, calls.count(True))
        self.assertTrue(self.gone(run))

    def test_race_the_nitro_reads_while_this_pc_says_seen(self):
        run = self.up("live")
        stop, bad = threading.Event(), []

        def watch():
            while not stop.is_set():
                view = run.remote_view()
                if (view.ring == "needs_you") != (view.alert is not None):
                    bad.append(view.ring)

        thread = threading.Thread(target=watch)
        thread.start()
        try:
            for n in range(3):
                key = f"data_loss_risk:disk{n}"
                self.urgent(run, key, "toast")
                self.assertTrue(until(lambda key=key: (run.local_view().alert or {}).get("id") == key))
                self.assertIsInstance(run.service.send({"name": "alert_seen", "alert_id": key}, port.LOCAL_DEVICE), port.Command)
        finally:
            stop.set()
            thread.join(30)
        self.assertEqual([], bad)
        self.assertTrue(self.gone(run))

    def test_a_restart_keeps_the_ring_and_a_closed_alert_leaves_it(self):
        run = self.up("live")
        self.urgent(run, step="toast")
        ladder = run.host._attention
        self.assertTrue(until(lambda: ladder.shown() is not None))
        ladder._alerts.clear()  # as after a start
        with mock.patch.object(attn_ledger, "load", lambda _p: attn_ledger.Refused("unreadable")):
            ladder._reload()
        self.assertIsNone(ladder.shown())
        ladder._reload()
        self.assertEqual(ID, run.local_view().alert["id"])
        with mock.patch.object(attn_ledger, "load", lambda _p: attn_ledger.Refused("unreadable")):
            ladder._reload()  # not readable now: what is shown stays
        self.assertEqual("needs_you", run.local_view().ring)
        self.assertIs(True, attn_ledger.mark_seen(run.ledger, ID, HOST_NOW))  # closed by the ladder, not by a window
        ladder._reload()
        self.assertTrue(self.gone(run))


class TimerTest(HostCase):
    def test_runs_with_telegram_off(self):
        ladder_live(self)
        run = self.up("live", day_interval=0.01)
        self.assertIsNone(run.host._tg)
        self.assertIs(True, attn_ledger.raise_alert(run.ledger, ID, "A", HOST_NOW))  # nobody wakes the loop: the timer does
        self.assertTrue(until(lambda: self.has(run, ID, "toast")))
        self.assertTrue(until(lambda: "telegram:no_output" in run.host._attention._loop.problems))
        self.assertEqual("needs_you", run.local_view().ring)

    def evening(self, mode):
        run = self.up(mode, day_interval=0.01, wall=lambda: EVENING, focus=AWAY)
        found = []

        def sent():
            found[:] = [row for row in run.host._log.read() if "daysum" in str(row)]
            return bool(found)

        self.assertTrue(until(sent))
        return run, str(found)

    def test_summary_lists_unseen_and_is_sent_on_an_empty_day(self):
        ladder_live(self)
        real = parity_mod.make_root

        def with_alert(case):
            root = real(case)
            self.assertIs(True, attn_ledger.raise_alert(root / "talk" / "state" / "attention.jsonl", ID, "A", EVENING - 60))
            return root

        with mock.patch.object(parity_mod, "make_root", with_alert):
            _run, text = self.evening("live")
            self.assertIn(day_summary.EMPTY, text)
            self.assertIn(day_summary.UNSEEN_HEAD, text)
            _run, text = self.evening("shadow")  # nobody was shown one: nothing is told before his answer
            self.assertIn(day_summary.EMPTY, text)
            self.assertNotIn(day_summary.UNSEEN_HEAD, text)

    def test_an_empty_day_without_alerts_is_sent_too(self):
        _run, text = self.evening("shadow")
        self.assertIn(day_summary.EMPTY, text)
        self.assertNotIn(day_summary.UNSEEN_HEAD, text)

    def test_neg_an_unreadable_list_is_said_in_the_summary(self):
        ladder_live(self)
        run = self.up("live")
        with mock.patch.object(attn_ledger, "load", lambda _p: attn_ledger.Refused("unreadable")):
            self.assertIn("Uyarı listesi okunamadı.", run.host.day_text(HOST_NOW))


class PartTest(unittest.TestCase):
    """service_host._Attention alone, one pass at a time and without its thread; the ledger and the ladder are real."""

    def setUp(self):
        place = tempfile.TemporaryDirectory()
        self.addCleanup(place.cleanup)
        self.root = Path(place.name)
        self.ledger = self.root / "talk" / "state" / "attention.jsonl"
        self.groups = self.ledger.with_name("attention_groups.json")
        self.ledger.parent.mkdir(parents=True)
        self.jobs, self.clock, self.now, self.drawn = [], 100.0, NOW, []

    def part(self, mode="shadow", focus=HERE, tg=None, bound=True, say=None, **more):
        parts = {"attention_mode": mode, "clock": lambda: self.clock, "wall": lambda: self.now, "attention_focus": focus,
                 "attention_runs": lambda: ((), ()), "screen": lambda text: (False, "deny") if "Dora" in text else (True, ""),
                 **more}
        part = service_host._Attention(self.root, parts, NS(jobs=lambda: tuple(self.jobs)), tg, *([say] if say else []))
        if bound:
            part.bind(lambda: self.drawn.append(1))
        return part

    def go(self, part, now=None):
        self.now = NOW if now is None else now
        result, problems = part._loop._pass(self.now)
        self.assertIsNotNone(result, problems)
        return result

    def known(self):
        return attn_ledger.load(self.ledger)

    def finished(self, count, kind="conveyor_slice", at=MS - 60_000):
        return [jr.make_job(f"j{n}", kind, f"t{n}", "done", None, False, at - 1000, at + n * 1000) for n in range(count)]

    def test_neg_shadow_never_calls_telegram_and_live_does(self):
        sent = []
        tg = {"chat_id": 7, "redact": lambda text: NS(flagged=False, text=text), "client": NS(call=lambda *a, **k: sent.append(a))}
        for mode, calls in (("shadow", 0), ("live", 1)):
            with self.subTest(mode):
                sent.clear()
                if mode == "live":
                    ladder_live(self)
                key = f"data_loss_risk:{mode}"
                self.assertIs(True, attn_ledger.raise_alert(self.ledger, key, "A", NOW))
                part = self.part(mode, tg=tg)
                for later in range(3):
                    self.go(part, NOW + later)
                self.assertEqual(calls, len(sent))
                self.assertEqual(mode == "live", part.shown() is not None)

    def test_neg_an_exit_in_a_source_is_named_and_the_loop_goes_on(self):
        for name, call in (("jobs", "_job_rows"), ("runs", "_run_rows"), ("waiting", "_waiting"), ("quota", "_quota")):
            with self.subTest(name), mock.patch.object(service_host._Attention, call, lambda _: leave()):
                self.assertIn(f"{name}:source_failed", self.part()._loop._pass(NOW)[1])
        self.assertIsNotNone(self.part()._loop._pass(NOW)[0])

    def test_neg_a_row_that_is_no_job_does_not_silence_the_others(self):
        for odd in (None, 7, "j", {}, job("done", "conveyor_slice", "t", "x", 1)):
            with self.subTest(type(odd).__name__):
                self.jobs = [odd, *self.finished(1)]
                self.assertEqual(2, len(self.part()._job_rows()))

    def test_neg_a_question_or_a_phone_send_never_gets_into_the_ledger(self):
        self.jobs = [jr.make_job(f"{kind}-{state}", kind, "t", state, None, False, MS - 9000, MS - 5000)
                     for kind in ("brain_turn", "send_to_phone", "phone_media") for state in ("done", "failed", "stopped")]
        self.passes(self.part())
        self.assertEqual({}, self.known())
        self.jobs.append(self.ended("slice", MS - 60_000))  # older than all of them: told alone, with no number of theirs
        self.passes(self.part(), now=NOW + 10)
        self.assertEqual([f"job_done:slice:{MS - 60_000}"], list(self.known()))
        self.assertNotIn("brain_turn", self.groups.read_text(encoding="utf-8") if self.groups.exists() else "")

    def test_several_finished_jobs_ring_once_with_their_number(self):
        ladder_live(self)
        self.jobs = self.finished(3)
        part = self.part("live")
        for later in range(4):
            self.go(part, NOW + later)
        self.assertEqual(["job_done:j2:" + str(MS - 58_000)], list(self.known()))
        self.assertEqual("3 iş bitti.", part.shown()["text"])
        self.jobs += self.finished(4)[3:]  # a new one later is told alone
        self.go(part, NOW + 5)
        self.assertEqual(2, len(self.known()))
        self.assertEqual("Bir iş tamamlandı.", part._text("job_done:j3:" + str(MS - 57_000)))

    def test_neg_finished_jobs_wait_while_he_is_away_or_at_night(self):
        self.jobs = self.finished(2, at=(NIGHT - 60) * 1000)
        for name, focus, now in (("away", AWAY, NIGHT + 7 * 3600), ("night", HERE, NIGHT)):
            with self.subTest(name):
                self.go(self.part(focus=focus), now)
                self.assertEqual({}, self.known())
        self.go(self.part(), NIGHT + 7 * 3600)  # he is back in the morning
        self.assertEqual(1, len(self.known()))

    def test_neg_a_restart_does_not_tell_the_others_of_a_group_again(self):
        self.jobs = self.finished(3)
        self.go(self.part())
        after = self.part()
        for later in range(3):
            self.go(after, NOW + 10 + later)
        lead, = self.known()
        attn_ledger.mark_seen(self.ledger, lead, NOW + 20)  # seen today: its others stay told
        self.passes(after, now=NOW + 30)
        self.assertEqual(1, len(self.known()))

    def test_neg_only_a_told_job_holds_back_the_older_jobs(self):
        attn_ledger.raise_alert(self.ledger, "data_loss_risk:9999999999999", "A", NOW)
        self.jobs = self.finished(1)
        self.passes(self.part())
        self.assertIn(f"job_done:j0:{MS - 60_000}", self.known())

    def test_neg_no_list_of_jobs_is_no_broken_list(self):
        part = self.part()
        part._jobs = None
        self.assertNotIn("jobs:source_failed", part._loop._pass(NOW)[1])
        self.assertEqual((), part._job_rows())

    def test_neg_a_job_older_than_a_day_does_not_ring(self):
        self.jobs = self.finished(1, at=MS - (attn_run.OLD_S + 1) * 1000)
        self.go(self.part())
        self.assertEqual({}, self.known())
        self.jobs = self.finished(1, at=MS - (attn_run.OLD_S - 60) * 1000)
        self.go(self.part())
        self.assertEqual(1, len(self.known()))

    def test_neg_a_run_that_waits_for_him_is_not_told_as_finished(self):
        self.jobs = [job("done", "work_run", "r1", "j1"), job("done", "work_run", "r2", "j2")]
        ids = lambda part: [row.id for row in part._job_rows()]  # noqa: E731
        self.assertEqual(["j2"], ids(self.part(attention_runs=lambda: ((), ("r1",)))))
        self.assertEqual([], ids(self.part(attention_runs=leave_plainly)))  # nobody knows: none of them
        self.jobs = [job("done", "conveyor_slice", "r1", "j3")]
        self.assertEqual(["j3"], ids(self.part(attention_runs=leave_plainly)))

    def test_neg_a_broken_ledger_gives_no_job(self):
        self.jobs = self.finished(1)
        self.ledger.write_bytes(b"{broken\n{}\n")
        self.assertEqual((), self.part()._job_rows())

    def test_dora_is_false_only_for_a_title_that_the_screen_passes(self):
        for title, kind, dora in (("plain", "conveyor_slice", False), ("Dora plan", "conveyor_slice", True), ("r1", "work_run", True)):
            with self.subTest(title):
                self.jobs = [job("done", kind, title, "j1")]
                part = self.part()
                part._job_rows()
                self.assertIs(dora, part._dora(f"job_done:j1:{MS - 5000}"))
        self.assertIs(True, self.part(screen=lambda _title: (True, ""))._dora("job_done:other:1"))

    def test_the_command_age_counts_from_the_start_and_then_from_the_last_command(self):
        part = self.part()
        self.clock += 90
        self.assertEqual(90_000, part._command_age())
        part.command()
        self.clock += 2
        self.assertEqual(2_000, part._command_age())

    def test_neg_without_a_view_nothing_was_shown(self):
        notice = attn_run.Notice(ID, "A", "x", False)
        part = self.part(bound=False)
        self.assertIs(False, part._ring(notice))
        self.assertIsNone(part.shown())
        part.bind("not a call")
        self.assertIs(False, part._toast(notice))
        part = self.part()
        self.assertIs(True, part._ring(notice))
        self.assertEqual(([1], "ring"), (self.drawn, part.shown()["step"]))

    def test_the_most_urgent_alert_is_shown_first_then_the_oldest(self):
        part = self.part()
        for key, tier in (("job_done:a:1", "C"), ("run_blocked:r:1", "B"), ("data_loss_risk:x", "A"), ("data_loss_risk:y", "A")):
            part._ring(attn_run.Notice(key, tier, "x", False))
        self.assertEqual("data_loss_risk:x", part.shown()["id"])

    def passes(self, part, count=3, now=NOW):
        for later in range(count):
            self.go(part, now + later)

    def ended(self, name, at, kind="conveyor_slice"):
        return jr.make_job(name, kind, name, "done", None, False, at - 1000, at)

    def same_end(self, *names):
        return [self.ended(name, MS - 60_000) for name in names]

    def test_neg_nobody_knows_the_runs_so_no_finished_run_is_told_and_that_is_said_once(self):
        lines = []
        self.jobs = [job("done", "work_run", "r1", "j3"), job("done", "conveyor_slice", "t", "j2")]
        part = self.part(attention_runs=service_host.default_parts()["attention_runs"], say=lines.append)
        for later in range(3):
            self.assertEqual([], [p for p in part._loop._pass(NOW + later)[1] if p.startswith(("runs", "waiting"))])
        self.assertEqual([f"job_done:j2:{MS - 5000}"], list(self.known()))
        self.assertNotIn("j3", self.groups.read_text(encoding="utf-8") if self.groups.exists() else "")
        self.assertEqual(["uyarılar: iş koşularının bilgisi yok"], lines)
        for name, source in (("raises", leave_plainly), ("exits", leave), ("odd", lambda: 5), ("short", lambda: ((),))):
            with self.subTest(name):
                part = self.part(attention_runs=source, say=lines.append)
                for later in range(2):  # a broken source is no known gap: it is named in every pass
                    problems = part._loop._pass(NOW + later)[1]
                    self.assertLessEqual({"runs:source_failed", "waiting:source_failed"}, set(problems))
                    self.assertNotIn("jobs:source_failed", problems)  # the other jobs are told as before
                for asked in (part._run_rows, part._waiting):
                    with self.assertRaisesRegex(RuntimeError, "^runs$"):
                        asked()
        self.assertEqual(1, len(lines))

    def test_neg_waiting_ids_of_an_odd_form_are_named_and_hide_every_run(self):
        self.jobs = [job("done", "work_run", "r1", "j1"), job("done", "work_run", "zz", "j2")]
        for odd in ("r1", b"r1", {"r1": 1}, ["r1", 5], [["r1"]], (name for name in ("r1",)), 7):
            with self.subTest(type(odd).__name__):
                part = self.part(attention_runs=lambda odd=odd: ((), odd))
                self.assertEqual([], [row.id for row in part._job_rows()])
                self.assertLessEqual({"runs:source_failed", "waiting:source_failed"}, set(part._loop._pass(NOW)[1]))
        with self.subTest("runs"):
            self.assertIn("runs:source_failed", self.part(attention_runs=lambda: ("ab", ()))._loop._pass(NOW)[1])
        for kind in (list, tuple, set, frozenset):
            with self.subTest(kind.__name__):
                part = self.part(attention_runs=lambda kind=kind: ((), kind(["r1"])))
                self.assertEqual(["j2"], [row.id for row in part._job_rows()])
                self.assertEqual(("r1",), part._waiting())

    def test_neg_the_jobs_not_to_tell_are_withheld_by_their_id_and_an_odd_form_hides_every_run(self):
        self.jobs = [job("done", "work_run", "r1", "j1"), job("done", "work_run", "r1", "j2"), job("done", "work_run", "r2", "j3")]
        for kind in (list, tuple, set, frozenset):
            with self.subTest(kind.__name__):
                part = self.part(attention_runs=lambda kind=kind: ((), ("r1",), kind(["j1"])))
                self.assertEqual(["j3"], [row.id for row in part._job_rows()])
                self.assertEqual([1], [len(others) for others in part._groups.values()])  # with j2: an answered wait's next job
        for odd in ("j1", b"j1", None, {"j1": 1}, ["j1", 5], [["j1"]], (name for name in ("j1",)), 7):
            with self.subTest(type(odd).__name__):
                part = self.part(attention_runs=lambda odd=odd: ((), (), odd))
                self.assertEqual((), tuple(part._job_rows()))
                self.assertLessEqual({"runs:source_failed", "waiting:source_failed"}, set(part._loop._pass(NOW)[1]))
        with self.subTest("four parts"):
            part = self.part(attention_runs=lambda: ((), (), (), ()))
            self.assertEqual((), tuple(part._job_rows()))
            self.assertIn("runs:source_failed", part._loop._pass(NOW)[1])

    def test_neg_a_job_that_ends_after_the_pass_took_its_time_is_grouped_by_the_next(self):
        self.jobs = [self.ended("late", MS + 5_000)]
        part = self.part()
        self.now = NOW
        self.assertEqual((), tuple(part._job_rows()))  # given on, the ladder would raise it alone some seconds later
        self.go(part, NOW)
        self.assertEqual({}, self.known())
        self.jobs.append(self.ended("later", MS + 6_000))
        self.go(part, NOW + 7)
        self.assertEqual(["2 iş bitti."], [part._text(key) for key in self.known()])
        with self.subTest("a clock far off is still named"):
            self.jobs = [self.ended("far", MS + 3_600_000)]
            self.assertEqual(["far"], [row.id for row in self.part()._job_rows()])

    def test_neg_groups_that_cannot_be_read_at_the_start_tell_no_job_and_stay_on_disk(self):
        self.jobs = self.finished(2)
        self.go(self.part())
        self.assertEqual(1, len(self.known()))
        before, real = self.groups.read_bytes(), open
        self.addCleanup(attn_run._GROUPS_LOST.clear)

        def locked(path, *args, **more):
            if str(path) == str(self.groups):
                raise PermissionError(13, "locked")
            return real(path, *args, **more)
        self.now = NOW + 5
        with mock.patch("builtins.open", locked):
            part = self.part()
            named = [part._loop._pass(NOW + 5 + n)[1] for n in range(3)]
        self.assertEqual([1, 0, 0], [list(problems).count("groups:not_read") for problems in named])
        self.assertTrue(all("jobs:source_failed" in problems for problems in named))
        self.assertEqual((1, before), (len(self.known()), self.groups.read_bytes()))
        self.go(part, NOW + 9)  # readable again: the told group is known, so none of its jobs is told alone
        self.assertEqual(1, len(self.known()))
        self.assertEqual(before, self.groups.read_bytes())

    def test_race_an_alert_seen_during_a_pass_is_not_drawn_again_by_its_late_ring(self):
        ladder_live(self)
        attn_ledger.raise_alert(self.ledger, ID, "A", NOW)
        part, other = self.part("live"), "data_loss_risk:disk2"
        self.now = NOW
        part._job_rows()  # the pass begins
        self.assertIs(True, part.seen(ID))
        drawn = len(self.drawn)
        for step in (part._ring, part._toast):
            self.assertIs(False, step(attn_run.Notice(ID, "A", "x", False)))
        self.assertEqual((None, drawn), (part.shown(), len(self.drawn)))
        self.assertIs(True, part._ring(attn_run.Notice(other, "A", "x", False)))  # only the seen one is held back
        self.assertEqual(other, part.shown()["id"])
        part._job_rows()  # a pass that begins after it has the newer ledger
        self.assertIs(True, part._ring(attn_run.Notice(ID, "A", "x", False)))

    def test_race_an_older_read_never_replaces_what_is_shown_since(self):
        ladder_live(self)
        real, other = attn_ledger.load, "data_loss_risk:disk2"
        after = {"a newer read": (lambda part: (attn_ledger.mark_seen(self.ledger, ID, NOW + 2), part._reload()), []),
                 "a ring": (lambda part: part._ring(attn_run.Notice(other, "A", "x", False)), [ID, other]),
                 "seen": (lambda part: part.seen(ID), [])}
        for name, (newer, left) in after.items():
            with self.subTest(name):
                self.setUp()
                attn_ledger.raise_alert(self.ledger, ID, "A", NOW)
                part, once = self.part("live"), [1]
                self.go(part)
                part._reload()
                self.assertEqual([ID], list(part._alerts))

                def load(path):
                    old = real(path)
                    if once:
                        once.clear()
                        newer(part)  # the other thread is faster
                    return old
                with mock.patch.object(attn_ledger, "load", load):
                    part._reload()
                self.assertEqual(left, list(part._alerts))
                self.assertEqual([], once)

    def test_neg_a_screen_that_ends_passes_nothing(self):
        ladder_live(self)
        self.jobs = self.finished(1)
        for screen in (lambda _title: leave(), lambda _title: leave_plainly(), lambda _title: (True,), lambda _title: None):
            part = self.part("live", screen=screen)
            part._job_rows()
            key = f"job_done:j0:{MS - 60_000}"
            self.assertIs(True, part._dora(key))
            self.assertIn("iş", part._text(key).lower())

    def test_neg_a_refused_seen_leaves_the_ring(self):
        part = self.part()
        part._ring(attn_run.Notice(ID, "A", "x", False))
        for got in (attn_ledger.Refused("unreadable"), False, None, 1):
            with self.subTest(got=got), mock.patch.object(part._loop, "seen", lambda _id, got=got: got):
                self.assertIs(got, part.seen(ID))
                self.assertEqual(ID, part.shown()["id"])

    def test_neg_an_alert_that_was_never_rung_is_not_shown_after_a_restart(self):
        ladder_live(self)
        attn_ledger.raise_alert(self.ledger, ID, "A", NOW)
        part = self.part("live")
        part._reload()
        self.assertIsNone(part.shown())
        self.go(self.part("live"))
        part._reload()
        self.assertEqual(ID, part.shown()["id"])

    def test_neg_an_old_job_is_not_counted_in_the_line_of_the_new_ones(self):
        self.jobs = [*self.finished(2), self.ended("old", MS - (attn_run.OLD_S + 1) * 1000)]
        part = self.part()
        self.go(part)
        lead, = self.known()
        self.assertEqual("2 iş bitti.", part._text(lead))

    def test_neg_jobs_that_ended_together_are_not_told_again_after_a_restart(self):
        self.jobs = self.same_end("a", "b", "c")
        self.passes(self.part())
        told = list(self.known())
        self.assertEqual([f"job_done:c:{MS - 60_000}"], told)
        self.passes(self.part(), now=NOW + 10)
        self.assertEqual(told, list(self.known()))

    def test_the_number_of_a_group_outlives_a_restart(self):
        ladder_live(self)
        self.jobs = self.finished(3)
        self.passes(self.part("live"))
        part = self.part("live")
        part._reload()
        self.assertEqual("3 iş bitti.", part.shown()["text"])
        self.assertEqual(("3 iş bitti.",), part.unseen_lines(NOW + 5))
        self.groups.unlink()  # an older build wrote none: no number is made up and nothing is told twice
        part = self.part("live")
        self.passes(part, now=NOW + 20)
        part._reload()
        self.assertEqual("İş bitti.", part.shown()["text"])
        self.assertEqual(1, len(self.known()))

    def test_neg_a_broken_group_file_is_as_good_as_none(self):
        self.jobs = self.finished(3)
        self.passes(self.part())
        lead, = self.known()
        for raw in (b"", b"{", b"\xff\xfe", b"[]", b"5", b"null", b"[" * 100_000,
                    (b'{"%s": ["job_done:j0:1"]}' % lead.encode()).ljust(attn_run.GROUPS_CAP + 1),
                    b'{"%s": 5}' % lead.encode(), b'{"%s": [1]}' % lead.encode(), b'{"%s": "ab"}' % lead.encode()):
            with self.subTest(raw[:20]):
                self.groups.write_bytes(raw)
                part = self.part()
                self.passes(part, now=NOW + 10)
                self.assertEqual("İş bitti.", part._text(lead))
                self.assertEqual([lead], list(self.known()))
        self.groups.write_bytes(b'{"x": 5, "%s": ["job_done:j0:1", "job_done:j0:1"]}' % lead.encode())  # one bad row, one good
        self.assertEqual("2 iş bitti.", self.part()._text(lead))

    def test_neg_a_group_that_cannot_be_saved_is_tried_again(self):
        self.jobs = self.finished(3)
        self.groups.mkdir()
        part = self.part()
        self.now = NOW
        self.assertIn("jobs:source_failed", part._loop._pass(NOW)[1])
        self.assertEqual({}, self.known())  # nothing is told before its group is on disk
        self.assertEqual([], [path.name for path in self.ledger.parent.glob("*.tmp")])
        self.groups.rmdir()
        self.go(part, NOW + 1)
        self.assertEqual("3 iş bitti.", part._text(next(iter(self.known()))))
        self.assertEqual(1, len(attn_run.load_groups(self.groups)))

    def test_neg_a_late_older_job_is_told_after_a_restart_when_the_group_could_not_be_saved(self):
        early = self.ended("r1", MS - 90_000, "work_run")
        self.jobs, waiting = [early, *self.finished(1)], ["r1"]
        self.groups.mkdir()
        self.now = NOW
        self.part(attention_runs=lambda: ((), tuple(waiting)))._loop._pass(NOW)
        self.groups.rmdir()
        self.passes(self.part(attention_runs=lambda: ((), tuple(waiting))), now=NOW + 5)
        waiting.clear()
        self.passes(self.part(attention_runs=lambda: ((), ())), now=NOW + 10)
        self.assertEqual({f"job_done:j0:{MS - 60_000}", f"job_done:r1:{MS - 90_000}"}, set(self.known()))

    def test_neg_a_group_that_cannot_be_forgotten_stops_no_job(self):
        self.jobs = self.finished(1)
        part, later = self.part(), NOW + 2 * attn_run.OLD_S
        self.go(part)
        attn_ledger.mark_seen(self.ledger, next(iter(self.known())), NOW + 1)
        with mock.patch.object(attn_run, "save_groups", return_value=False):
            self.now = later
            self.assertNotIn("jobs:source_failed", part._loop._pass(later)[1])

    def test_a_closed_group_is_forgotten_after_a_day_and_an_open_one_is_not(self):
        self.jobs = self.finished(2)
        self.go(self.part())
        lead, = self.known()
        part, later = self.part(), NOW + 2 * attn_run.OLD_S
        self.go(part, later)
        self.assertEqual([lead], list(attn_run.load_groups(self.groups)))
        attn_ledger.mark_seen(self.ledger, lead, later)
        self.go(part, later + 1)
        self.assertEqual({}, attn_run.load_groups(self.groups))
        self.assertEqual(1, len(self.known()))
        self.groups.write_bytes(b'{"job_done:zz:1": ["job_done:x:1"]}')  # no alert of the ledger has this name
        self.go(self.part(), later + 2)
        self.assertEqual({}, attn_run.load_groups(self.groups))

    def test_neg_a_crash_between_the_group_and_the_ledger_loses_no_job(self):
        self.jobs, held = self.same_end("a", "b"), []

        def crash(*_args, **_more):
            held.append(attn_run.load_groups(self.groups))
            raise SystemExit(3)
        with mock.patch.object(attn_ledger, "raise_alert", crash), self.assertRaises(SystemExit):
            self.part()._loop._pass(NOW)
        self.assertEqual([1], [len(groups) for groups in held])  # the members were on disk before the told job
        self.assertEqual({}, self.known())
        part = self.part()
        self.passes(part)
        lead, = self.known()
        self.assertEqual("2 iş bitti.", part._text(lead))

    def test_a_run_that_waited_is_told_when_it_is_accepted_after_a_later_job(self):
        early = self.ended("r1", MS - 90_000, "work_run")
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.setUp()
                self.jobs, waiting = [early, *self.finished(1)], ["r1"]
                part = self.part(attention_runs=lambda: ((), tuple(waiting)))
                self.passes(part)
                self.assertEqual([f"job_done:j0:{MS - 60_000}"], list(self.known()))
                waiting.clear()
                self.passes(self.part() if restart else part, now=NOW + 10)
                self.assertEqual(2, len(self.known()))

    def test_neg_the_mode_is_live_only_for_a_known_name(self):
        for mode in ("live", None, 1, [], "", "SHADOW"):
            with self.subTest(mode):
                self.assertIs(False, self.part(mode).live)
        ladder_live(self)
        self.assertEqual([True, False, False], [self.part(mode).live for mode in ("live", "shadow", "other")])


def leave_plainly():
    raise OSError("no runs")


if __name__ == "__main__":
    unittest.main()
