"""OWNWIN1: this PC's own window (loopback and the key that the service paired for this PC) from "Başlat" to the real run.

The service is service_host's own build in a temp home, the server is the real loopback one, the window is a FaceView over
a RemoteService. Fake are only the model answers, the child programs and the store of the key. The walk is TRIALWALK1's.
"""
import json
import os
import socket
import threading
import time
from types import SimpleNamespace as NS
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThreadPool, QTimer  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402

from jarvis import job_sources, start_dialog, work_intake, work_live_ports  # noqa: E402
from jarvis.face import keystore, net_client, net_server, port, service_config, view, wire  # noqa: E402
from tests import test_face_service_host as tsh  # noqa: E402
from tests import test_first_use_crash, test_first_use_day  # noqa: E402
from tests import test_live_mark  # noqa: E402
from tests import test_live_resume as tlr  # noqa: E402
from tests.test_face_net_server import TAIL  # noqa: E402
from tests.test_start_chain import NOW  # noqa: E402
from tests.test_work_plan import example  # noqa: E402
from tests.test_work_planner import FakePlanner, covering  # noqa: E402

JOB = ("kelime_say.py icinde say(metin) fonksiyonu: bir metindeki kelimeleri sayip sozluk dondursun; "
       "tests/test_kelime_say.py icinde unittest ile testi olsun.")
FACTS, REST = "ornek yanit bir", "ornek yanit iki"
RUNNING = "Bu iş zaten çalışıyor"
FAR = "127.0.0.2"
QUESTION = ("Claude bu işi kelime-sayaci klasöründe yazacak ve testlerini bu bilgisayarda çalıştıracak. "
            "En çok 10 oturum, parça başına en çok 5 düzeltme. Başlasın mı?")


def far_opener(to=None):
    """The client's own opener, but its connections leave from FAR (and go to the address to, when it is given)."""
    class Conn(net_client._Conn):
        def connect(self):
            self.source_address = (FAR, 0)
            self.host = to or self.host
            super().connect()

    class Handler(net_client._Handler):
        def http_open(self, req):
            return self.do_open(Conn, req)
    with mock.patch.object(net_client, "_Handler", Handler):
        return net_client.build_opener()


class TailnetTcp(socket.socket):
    """A real socket; the tailnet address, which a test machine does not have, is FAR for it."""

    def bind(self, address):
        super().bind((FAR if address[0] == tsh.REMOTE else address[0], address[1]))


class Kids:
    """The dialog, the planner, the approval and the facts of the click: real code, given model answers."""

    def __init__(self, target):
        self.target = target

    def propose(self, kind, context):
        if kind == "questions":
            return ([{"slot": "goal", "text": "Asil amac ne?"}, {"slot": "users", "text": "Kim kullanacak?"},
                     {"slot": "platform", "text": "Hangi platform?"}] if context["round"] == 1 else
                    [{"slot": slot, "text": f"{slot}?"} for slot in context["empty"]])
        return {FACTS: {"goal": "kelime saymak", "users": "Salih", "platform": "Windows",
                        "target_location": self.target},
                REST: {"definition_of_done": "say() sozluk dondurur", "constraints": "yok", "out_of_scope": "arayuz",
                       "acceptance_examples": [{"text": "iki kelime sayilir", "check": "test_say"}],
                       "data_sensitivity": "düşük", "outgoing_or_money": False}}.get(context["text"])

    def __call__(self, argv):
        code, rest = argv[3], argv[4:]
        if code == job_sources.GO_CODE:
            work_live_ports.main(rest)
        elif code == job_sources.DIALOG_CODE:
            start_dialog.main(rest, now=lambda: NOW, **({} if rest[0] == "--text-of" else {"propose": self.propose}))
        else:
            plan = {**example(), **covering("unit", "contract-1"), "project_root": self.target, "connector_classes": [],
                    "operation_classes": [], "expires_at": tsh.START_NOW + 7 * 86_400}
            work_intake.main(rest, plan_model=FakePlanner(json.dumps(plan)), clock=lambda: NOW)
        return tsh.OwnedChild()


class WindowCase(test_live_mark.LiveCase):
    """The service with its loopback server, and the windows that ask it."""

    def setUp(self):
        super().setUp()
        self.app = QGuiApplication.instance() or QGuiApplication([])
        self.keep, self.windows = {}, []
        (self.temp / "projeler").mkdir()  # the project's own folder is new: when it exists the plan is "medium"
        self.patch(tsh, "service_config", NS(ServiceConfig=self.config))
        self.store = NS(save=lambda key: self.keep.update(key=key), save_address=lambda *_a: None,
                        load=lambda *_a: keystore.DeviceKey(self.keep["key"]) if "key" in self.keep
                        else port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"))
        real = net_server.Server.handle_connection
        # A client of far_opener() connects from 127.0.0.2: at the server's door that is the other PC's address.
        self.patch(net_server.Server, "handle_connection",
                   lambda server, conn, peer: real(server, conn, TAIL if peer == FAR else peer))
        self.addCleanup(self.quiet)

    def config(self, port):
        self.port = port
        return service_config.ServiceConfig(port=port, **self.folders)

    def serve(self, **more):
        self.boot(intake=Kids(str(self.temp / "projeler" / "kelime-sayaci")), names=(), store=lambda: self.store, **more)
        self.own = self.connect(self.remote(self.keep["key"]))

    def remote(self, key, far=False):
        service = net_client.RemoteService("127.0.0.1", self.port, key, opener=far_opener() if far else None)
        self.addCleanup(service.close)
        return service

    def connect(self, service, mode="remote", host="127.0.0.1"):
        """A window as shell.py opens it."""
        window = view.FaceView(service, time.monotonic, wall=lambda: float(tsh.START_NOW))
        self.windows.append(window)  # a window that Python drops while Qt still uses it is a crash
        window.setConnection(mode, host)
        self.need(window, lambda: window._link == "ok" and window._vm is not None, "the window is connected")
        return window

    def nitro(self):
        """The window of another paired PC, whose requests come from its own address."""
        registry = self.host._registry
        paired = registry.pair(registry.issue_code(tsh.START_NOW), "nitro", tsh.START_NOW)
        return self.connect(self.remote(paired.key, far=True), host=TAIL), paired

    def quiet(self):
        for window in self.windows:
            for timer in window.findChildren(QTimer):
                timer.stop()
        QThreadPool.globalInstance().waitForDone(3000)
        self.app.processEvents()

    def pump(self, window, check, seconds=15.0):
        end = time.monotonic() + seconds
        while True:
            window.refresh()
            self.app.processEvents()
            got = check()
            if got or time.monotonic() > end:
                return got
            time.sleep(0.02)

    def need(self, window, check, what):
        got = self.pump(window, check)
        self.assertTrue(got, f"{what}: {str([r.text[:60] for r in getattr(window._vm, 'rows', ())][-2:])[:160]}")
        return got

    def settle(self, window):
        """Two whole pulls later: what the service said until now is in the window."""
        for _ in range(2):
            self.pump(window, lambda: False, 0.15)
            QThreadPool.globalInstance().waitForDone(3000)

    def type(self, window, text):
        """The composer: what a typed or a dictated text goes through."""
        window.last_refusal = None
        window.textEdited(text)
        window.send()
        self.need(window, lambda: window._c.text == "" or window.last_refusal, f"{text[:20]} is taken")
        self.assertIsNone(window.last_refusal)

    @staticmethod
    def reads(window, words):
        return any(words in row.text for row in window._vm.rows)

    @staticmethod
    def shown(window, run, part="queued"):
        return next((row for row in window._jobs.get(part, ()) if row.get("id") == run), {})

    @staticmethod
    def live(window, part):
        """The live job's row has an id of its own (work_run-...), not the one of the waiting row."""
        return next((row for row in window._jobs.get(part, ()) if row.get("kind") == "work_run"), {})

    @property
    def stage(self):
        return getattr(self.starts._talk, "stage", None)

    # ---- the walk

    def say_yes(self, window):
        """"yeni iş başlat", the job, its echo and the one "evet yaz": the row is in Kalanlar."""
        self.type(window, "yeni iş başlat")
        self.need(window, lambda: self.reads(window, "Yeni iş ne olsun"), "the question")
        self.type(window, JOB)
        self.need(window, lambda: self.reads(window, "Yeni iş olarak anladığım"), "the echo")
        self.type(window, "evet yaz")
        self.item_id = self.need(window, lambda: window._vm.remaining_ids, "the row in Kalanlar")[0]
        self.run_id = "item-" + self.item_id

    def write_row(self, window):
        """Only the row: the preparation that the same yes opens (VOICESTART1) is given up, the row stays."""
        self.say_yes(window)
        self.need(window, lambda: self.stage == "ask", "the dialog of the yes")
        self.answer(window, "vazgeç", None)
        self.need(window, lambda: self.starts._talk is None and self.item_id not in
                  self.starts._busy | self.starts._dialogs, "the end of the given-up dialog")  # until then a press is refused
        self.assertEqual(tuple(window._vm.remaining_ids), (self.item_id,))

    def press_start(self, window):
        self.assertIs(window.startAvailable, True)
        window.startRemaining(self.item_id)
        self.need(window, lambda: self.stage == "ask", "the dialog")

    def answer(self, window, text, after):
        self.type(window, text)
        self.need(window, lambda: self.stage == after, f"{text} -> {after}")

    def to_the_real_button(self, window, started=False):
        """Başlat, the typed answers, the card -> the waiting row holds "Gerçekten çalıştır"."""
        if not started:
            self.write_row(window)
            self.press_start(window)
        self.answer(window, "evet", "questions")
        self.answer(window, FACTS, "questions")
        self.need(window, lambda: self.reads(window, "definition_of_done"), "the second round")
        self.answer(window, REST, "readback")
        self.type(window, "evet")
        card = next(iter(self.need(window, lambda: window._vm.open_cards, "the plan card")))
        self.need(window, lambda: window._cards.get(card), "the card is drawn")
        window.cardTap(card, "approve")
        return self.need(window, lambda: self.shown(window, self.run_id).get("go"), "Gerçekten çalıştır")


class OwnWindowTests(WindowCase):
    def test_the_predator_window_goes_from_start_to_the_real_run(self):
        self.serve()
        window = self.own
        self.assertEqual(self.to_the_real_button(window), QUESTION)
        self.assertEqual((self.runs(), self.mark()), ([], None))  # his yes to the plan ran nothing
        window.goJob(self.run_id)
        self.need(window, self.runs, "the run")
        self.assertEqual((len(self.runs()), self.mark()["run"]), (1, self.run_id))
        row = self.need(window, lambda: self.live(window, "running"), "the running row")
        window.last_refusal = None
        self.assertIsNone(window.stopJob(row["id"]))
        self.need(window, lambda: self.live(window, "running").get("state") == "durduruluyor", "Durdur")
        self.work.children[-1].close()  # the fake child ends only here
        self.need(window, lambda: self.live(window, "done"), "the stopped run")
        self.assertIsNone(window.last_refusal)
        self.assertEqual(len(self.runs()), 1)

    def test_the_walk_from_an_empty_home_reaches_the_real_run(self):
        """LEDGERBIRTH1: a PC where the old application never ran: there is nothing at all under the root."""
        home = self.temp / "new-pc"
        home.mkdir()
        self.serve(root=home, default_cards=True)
        self.assertEqual([p.name for p in (home / "data").glob("jarvis.db*")], ["jarvis.db"])  # before any click
        self.assertEqual([line for line in self.said if "iş kaydı" in line], [])
        window = self.own
        self.assertEqual(self.to_the_real_button(window), QUESTION)
        self.assertEqual((self.runs(), self.mark()), ([], None))
        window.goJob(self.run_id)
        self.need(window, self.runs, "the run")
        self.assertEqual((len(self.runs()), self.mark()["run"]), (1, self.run_id))

    def test_two_clicks_make_one_child(self):
        self.serve()
        window = self.own
        self.to_the_real_button(window)
        window.goJob(self.run_id)
        self.need(window, self.runs, "the run")
        self.need(window, lambda: self.live(window, "running"), "the running row")
        mark = self.mark()
        window.goJob(self.run_id)  # its row left the list with the first click, or the service refuses it
        got = window._service.submit({"name": "work_go", "job_id": self.run_id})  # the click of a list one pull old
        self.assertEqual(got, port.Refusal("running"))
        self.settle(window)
        self.assertEqual((len(self.runs()), self.mark()), (1, mark))
        self.assertEqual(type(window)._REMAINING_NOTICES["running"], RUNNING)
        self.assertIn(RUNNING, self.host._service.view(port.LOCAL_DEVICE).rows[-1].text)

    def test_the_paired_window_and_the_in_process_window_click_at_once(self):
        self.serve()
        self.to_the_real_button(self.own)
        self.quiet()
        gate, got = threading.Barrier(2), {}
        clicks = {"paired": self.own._service.submit,
                  "in process": lambda command: self.host._service.send(command, port.LOCAL_DEVICE)}

        def click(name):
            gate.wait(10)
            got[name] = clicks[name]({"name": "work_go", "job_id": self.run_id})
        threads = [threading.Thread(target=click, args=(name,)) for name in clicks]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertTrue(tsh.until(self.runs))
        refused = [answer.reason for answer in got.values() if type(answer) is port.Refusal]
        self.assertEqual(len(refused), 1, str(got)[:80])
        self.assertIn(refused[0], ("going", "running"))
        self.assertEqual((len(self.runs()), self.mark()["run"]), (1, self.run_id))

    def test_the_in_process_window_is_unchanged(self):
        self.serve()
        self.quiet()
        window = self.connect(self.host._service, mode="local", host="")
        self.assertEqual(self.to_the_real_button(window), QUESTION)
        window.goJob(self.run_id)
        self.need(window, self.runs, "the run")
        self.need(window, lambda: self.live(window, "running"), "the running row")
        self.assertEqual((len(self.runs()), self.mark()["run"]), (1, self.run_id))
        window._can_start = False  # in process the service object says it, not the view
        window.refresh()
        self.assertIs(window._vm.can_start, True)
        self.assertIs(window.startAvailable, False)

    def test_both_buttons_work_from_the_own_window_over_loopback(self):
        """VZPACK1: "Devam et" on the row of a cut run, then his answer on the card of its stuck step."""
        run, root = tlr.RUN, self.temp / "after"
        (root / "talk" / "state").mkdir(parents=True)
        (root / "talk" / "state" / "remaining.json").write_text(
            json.dumps({"v": 1, "title": "Kalanlar", "updated": tsh.START_NOW, "rows": []}), encoding="utf-8")
        tlr.ResumeCase.ledger(root)
        tsh.put_brief(root, run[5:])
        self.patch(job_sources, "reviewer_present", return_value=True)
        self.serve(root=root, work=tlr.Children((run,)))
        window, (far, _paired) = self.own, self.nitro()
        go = {"name": "work_go", "job_id": run}
        self.assertEqual(self.need(window, lambda: self.shown(window, run).get("go"), "Devam et"), tlr.CUT_ASK)
        self.need(far, lambda: self.shown(far, run), "the row in the other window")
        self.assertNotIn("go", self.shown(far, run))
        self.assertIs(type(far._service.submit(go)), port.Refusal)
        self.assertEqual((self.work.asked, self.runs()), ([], []))

        window.goJob(run)
        self.need(window, self.runs, "the run goes on")
        self.assertEqual((self.work.asked, len(self.runs())), ([("resume", run)], 1))
        tlr.report(self.runs()[-1]).write_text(json.dumps(
            {"end": "failed", "runs": [run], "reason": "live: paused", "stuck": tlr.STUCK}), encoding="utf-8")
        self.work.children[-1].close()

        card = next(iter(self.need(window, lambda: window._vm.open_cards, "the stuck step asks")))
        self.need(window, lambda: window._cards.get(card), "the card is drawn")
        self.settle(far)
        self.assertNotIn(card, far._vm.open_cards)
        got = far._service.submit({"name": "card_tap", "card_id": card, "choice": "approve"})
        self.assertIs(type(got), port.Refusal)
        self.assertEqual(self.work.asked, [("resume", run)])

        window.cardTap(card, "approve")
        self.need(window, lambda: len(self.runs()) == 2, "one more round")
        self.settle(window)
        self.assertEqual((self.work.asked, len(self.runs())), ([("resume", run), ("again", run)], 2))
        self.assertNotIn(card, window._vm.open_cards)


class RestartWindowTests(WindowCase):
    """HOSTPACK6FIX: what stood in this PC's own window before a restart stands there after it, over loopback."""

    YESTERDAY, EDIT, EDITED = "dünkü liste", "bunu düzenle", "Kopyayı düzenledim."
    CUT = "yarım kaldı"

    def setUp(self):
        super().setUp()
        self.patch(job_sources.make, "__defaults__", (lambda: self.now, *job_sources.make.__defaults__[1:]))
        self.out = self.temp / "out"
        self.out.mkdir()
        self.brain = test_first_use_day.DayBrain(self.out)

    def start(self, root):
        self.serve(root=root, work=test_first_use_crash.RealSweep(), brain=lambda: self.brain,
                   out_root=lambda *_a: str(self.out), output_folder=str(self.out))
        return self.own

    def stop(self):
        self.quiet()
        self.assertEqual("stopped", self.host.stop(5.0))

    def ask(self, window, text, answer):
        self.type(window, text)
        self.need(window, lambda: self.reads(window, answer), answer)
        self.need(window, lambda: self.listed(window, text), f"{text}: the finished job")

    @staticmethod
    def listed(window, title):
        return [(row["state"], row["kind"]) for row in window._jobs.get("done", ()) if row["title"] == title]

    def chips(self, window):
        return [(row.text, [chip.name for chip in row.chips]) for row in window._vm.rows if row.chips]

    def cut_lines(self, window):
        return [row.text for row in window._vm.rows if self.CUT in row.text]

    def nothing_ran(self, window):
        """The restart drove no run, asked no card and no model."""
        self.assertLessEqual({argv[argv.index("--mode") + 1] for argv in self.work.calls}, {"recover", "cut"})
        self.assertEqual(([], [], ()), (self.runs(), self.work.asked, tuple(window._vm.open_cards)))
        self.assertEqual(2, len(self.brain.asked))

    def test_a_restart_over_the_remote_window_shows_file_job_and_cut_line(self):
        root = self.temp / "pc"
        (root / "talk" / "state").mkdir(parents=True)
        (root / "talk" / "state" / "remaining.json").write_text(
            json.dumps({"v": 1, "title": "Kalanlar", "updated": tsh.START_NOW, "rows": []}), encoding="utf-8")
        self.now = tsh.START_NOW - 86_400
        self.ask(self.start(root), self.YESTERDAY, "cevap")
        self.stop()
        self.now = tsh.START_NOW
        window = self.start(root)
        self.ask(window, self.EDIT, self.EDITED)
        chips = [(self.EDITED, [test_first_use_day.COPY])]
        self.assertEqual((chips, []), (self.chips(window), self.cut_lines(window)))
        job, edit = self.listed(window, self.YESTERDAY), self.listed(window, self.EDIT)
        self.assertEqual((1, 1), (len(job), len(edit)))
        self.stop()
        test_first_use_crash.cut_ledger(root, tlr.RUN)  # the power goes while this run works

        handed = test_first_use_crash.tellings(self)
        window = self.start(root)
        self.assertEqual([{tlr.RUN[5:21]: 1}], handed)  # the first start does hand it over
        self.need(window, lambda: self.cut_lines(window), "the line of the cut job")
        self.need(window, lambda: self.live(window, "done"), "the cut job in the list")
        for lines in (1, 0):
            with self.subTest(cut_lines=lines):
                self.settle(window)
                self.assertEqual(lines, len(self.cut_lines(window)), self.cut_lines(window))
                self.assertEqual(chips, self.chips(window))
                self.assertEqual((job, edit), (self.listed(window, self.YESTERDAY), self.listed(window, self.EDIT)))
                self.assertEqual("Sonuç bilinmiyor", self.live(window, "done").get("state"))
                self.assertEqual(1, sum(row["kind"] == "work_run" for row in window._jobs["done"]))
                self.nothing_ran(window)
            if lines:
                self.stop()
                handed.clear()
                window = self.start(root)
                self.assertEqual([], handed)  # no run for the line, so no late one either
                self.starts._pump()  # a whole round of the service before the window is read


class VoiceStartTests(WindowCase):
    """VOICESTART1 over the real wiring: the yes to "yeni iş" presses the start button of this PC's own window."""

    def presses(self, answer=None):
        """Every press that reaches the one entry of the start button, in order; an answer stands in for it."""
        real, got = self.starts.start, []

        def start(item_id, title):
            got.append(item_id)
            return real(item_id, title) if answer is None else answer
        self.patch(self.starts, "start", start)
        return got

    def test_small_job_starts_after_one_yes(self):
        self.serve()
        presses, window = self.presses(), self.own
        self.say_yes(window)
        self.need(window, lambda: self.stage == "ask", "the dialog, with no click on the button")
        self.need(window, lambda: self.reads(window, "hazırlığı başladı"), "the receipt")
        self.assertEqual(presses, [self.item_id])
        self.assertEqual(self.to_the_real_button(window, started=True), QUESTION)
        self.assertEqual((presses, self.runs(), self.mark()), ([self.item_id], [], None))

    def test_neg_large_job_waits_for_its_card(self):
        self.serve()
        (self.temp / "projeler" / "kelime-sayaci").mkdir()  # the folder is there: the plan is not a small one
        window = self.own
        self.say_yes(window)
        self.need(window, lambda: self.stage == "ask", "the dialog")
        self.need(window, lambda: self.reads(window, "plan kartını onaylamadan çalışmaz"), "the one short sentence")
        self.answer(window, "evet", "questions")
        self.answer(window, FACTS, "questions")
        self.need(window, lambda: self.reads(window, "definition_of_done"), "the second round")
        self.answer(window, REST, "readback")
        self.type(window, "evet")
        self.need(window, lambda: window._vm.open_cards, "the plan card")
        self.type(window, "evet yaz")  # the spoken yes is not an answer to the card
        self.settle(window)
        self.assertEqual(len(window._vm.open_cards), 1)
        self.assertIsNone(self.shown(window, self.run_id).get("go"))
        self.assertEqual((self.runs(), self.mark()), ([], None))

    def test_neg_quota_stop_keeps_it_in_kalanlar(self):
        self.serve()
        window = self.own

        def stopped(rest, **_more):
            raise OSError("the quota gate did not open")
        self.say_yes(window)
        self.need(window, lambda: self.stage == "ask", "the dialog")
        self.answer(window, "evet", "questions")
        self.answer(window, FACTS, "questions")
        self.need(window, lambda: self.reads(window, "definition_of_done"), "the second round")
        self.answer(window, REST, "readback")
        self.patch(work_intake, "main", stopped)
        self.type(window, "evet")
        self.need(window, lambda: self.reads(window, "başlatılamadı"), "the reason")
        self.assertEqual(tuple(window._vm.remaining_ids), (self.item_id,))
        self.assertEqual((tuple(window._vm.open_cards), self.runs(), self.mark()), ((), [], None))

    def test_neg_second_yes_starts_nothing(self):
        self.serve()
        presses, window = self.presses(), self.own
        self.write_row(window)
        self.type(window, "evet yaz")
        self.settle(window)
        self.assertEqual((presses, self.stage), ([self.item_id], None))

    def test_neg_yes_after_restart_starts_nothing(self):
        self.serve()
        presses, window = self.presses(), self.own
        self.type(window, "yeni iş başlat")
        self.need(window, lambda: self.reads(window, "Yeni iş ne olsun"), "the question")
        self.type(window, JOB)
        self.need(window, lambda: self.reads(window, "Kalanlar'a yazıp hazırlığını başlatayım mı"), "the echo")
        local = self.host._service
        while not hasattr(local, "_voice_pending"):
            local = local._inner
        local._voice_pending.clear()  # the questions live in memory only: this is what a restart leaves
        self.type(window, "evet yaz")
        self.settle(window)
        self.assertEqual((presses, self.stage, tuple(window._vm.remaining_ids)), ([], None, ()))

    def test_neg_remote_device_follows_the_button_rule(self):
        self.serve()
        presses = self.presses()
        window, paired = self.nitro()
        self.say_yes(window)
        self.settle(window)
        self.assertTrue(self.reads(window, "Yeni iş Kalanlar'a yazıldı"))
        self.assertFalse(self.reads(window, "hazırlığı"))  # neither asked nor told
        self.assertEqual((presses, self.stage), ([], None))
        press = {"name": "remaining_start", "item_id": self.item_id}
        self.assertEqual(window._service.submit(press), port.Refusal("local_only"))  # the button's own rule

    def test_neg_two_windows_say_yes_at_once_and_one_job_starts(self):
        self.serve()
        presses, window = self.presses(), self.own
        self.type(window, "yeni iş başlat")
        self.need(window, lambda: self.reads(window, "Yeni iş ne olsun"), "the question")
        self.type(window, JOB)
        self.need(window, lambda: self.reads(window, "Yeni iş olarak anladığım"), "the echo")
        self.quiet()
        gate = threading.Barrier(2)
        says = (self.own._service.submit, lambda command: self.host._service.send(command, port.LOCAL_DEVICE))

        def say(send):
            gate.wait(10)
            send({"name": "send_text", "text": "evet yaz"})
        threads = [threading.Thread(target=say, args=(send,)) for send in says]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.need(window, lambda: self.stage == "ask", "the one dialog")
        self.settle(window)
        self.assertEqual(len(presses), 1)  # the other window was asked nothing, so its yes answers nothing


class OtherWindowTests(WindowCase):
    def still_waits(self, stage=None):
        self.assertEqual((self.stage, self.runs(), self.mark()), (stage, [], None))

    def test_neg_a_paired_window_at_another_address_gets_no_start_and_no_go(self):
        self.serve()
        self.to_the_real_button(self.own)
        window, paired = self.nitro()
        row = self.need(window, lambda: self.shown(window, self.run_id), "the waiting row")
        self.assertIsNone(row.get("go"))
        self.assertIs(window.startAvailable, False)
        self.assertIs(window._vm.can_start, False)
        self.assertEqual(window.goJob(self.run_id), port.Refusal("not_offered"))
        near = self.connect(self.remote(paired.key))  # its key makes it another window, also from this PC
        self.need(near, lambda: self.shown(near, self.run_id), "the waiting row")
        for seen in (window, near):
            for command in ({"name": "work_go", "job_id": self.run_id},
                            {"name": "remaining_start", "item_id": self.item_id}):
                with self.subTest(near=seen is near, name=command["name"]):
                    self.assertEqual(seen._service.submit(command), port.Refusal("local_only"))
            self.assertIs(seen.startAvailable, False)
            self.assertIsNone(self.shown(seen, self.run_id).get("go"))
        self.still_waits()
        self.assertIsNone(self.row(self.run_id, self.host._service.view(paired.device.id)).get("go"))

    def test_neg_the_own_key_from_another_address_is_refused(self):
        self.serve()
        self.write_row(self.own)
        start = {"name": "remaining_start", "item_id": self.item_id}
        self.assertEqual(self.remote(self.keep["key"], far=True).submit(start), port.Refusal("unpaired"))
        looks = self.remote(self.keep["key"], far=True)
        looks.view()  # starts its poll
        self.assertTrue(tsh.until(lambda: looks.view() == port.Refusal("unpaired")))
        self.still_waits()
        self.press_start(self.own)  # the same key from this PC is the start: it was the address

    def test_neg_a_window_that_claims_can_start_by_itself_gets_nothing(self):
        self.serve()
        self.write_row(self.own)
        window, _paired = self.nitro()
        window._service.can_start = True
        window.setConnection("remote", TAIL)
        self.settle(window)
        self.assertIs(window._can_start, True)  # the claim is there
        self.assertIs(window.startAvailable, False)
        window.startRemaining(self.item_id)
        self.settle(window)
        self.still_waits()

    def test_neg_a_typed_yes_from_the_nitro_stays_chat(self):
        self.serve()
        self.write_row(self.own)
        self.press_start(self.own)
        window, _paired = self.nitro()
        self.type(window, "evet")
        self.settle(window)
        self.still_waits("ask")
        self.to_the_real_button(self.own, started=True)  # the question still waits for this PC's own answer

    def test_neg_an_older_service_without_the_field_shows_no_start(self):
        real = wire.encode_view

        def older(boot, version, seen, waits=True, sends=True, starts=True):
            return real(boot, version, seen, waits, sends, False)
        with mock.patch.object(wire, "encode_view", older):
            self.serve()
            self.write_row(self.own)
            self.assertIs(self.own._vm.can_start, False)
            self.assertIs(self.own.startAvailable, False)
            self.assertEqual(self.own._link, "ok")
        self.still_waits()


class RemoteListenerTests(WindowCase):
    """OWNWIN1FIX: the listener that service_host opens for net.remote_bind, while the loopback one runs beside it."""

    def config(self, port):
        self.port = port
        return service_config.ServiceConfig(port=port, remote_bind=tsh.REMOTE, **self.folders)

    def serve(self):
        super().serve(server_options={"auth_delay": 0, "socket_factory": TailnetTcp})
        self.assertTrue(tsh.until(lambda: self.host.status()["remote"] == "on"))
        server, self.sent = self.host._servers["remote"], []
        send = server._send
        server._send = lambda conn, status, body: self.sent.append(status) or send(conn, status, body)

    def remote(self, key, far=False):
        """far: a client of the remote listener, as on the other PC, but one that sends every command: the
        real client keeps a local-only one back, and then the server would not be asked."""
        if not far:
            return super().remote(key)
        service = net_client.RemoteService(tsh.REMOTE, self.port, key, opener=far_opener(to=FAR))
        service._origin = "local"
        self.addCleanup(service.close)
        return service

    def refused(self, command):
        """The own key at the remote listener: this one command is a 401 of that listener, read where it is sent.
        The 401 goes out before the body is read, so the close may cut the client off before it sees the answer."""
        before = self.sent.count(401)
        try:
            answer = self.remote(self.keep["key"], far=True).submit(command)
        except net_client.ServiceUnavailable:
            answer = port.Refusal("unpaired")
        self.assertEqual((answer, self.sent.count(401)), (port.Refusal("unpaired"), before + 1))

    def test_neg_the_own_key_gets_no_view_and_no_click_there(self):
        self.serve()
        self.to_the_real_button(self.own)
        go = {"name": "work_go", "job_id": self.run_id}
        nitro, paired = self.nitro()  # another PC's key is good there and gets what it got before
        self.need(nitro, lambda: self.shown(nitro, self.run_id), "the waiting row")
        self.assertIsNone(self.shown(nitro, self.run_id).get("go"))
        self.assertIs(nitro.startAvailable, False)
        self.assertEqual(self.remote(paired.key, far=True).submit(go), port.Refusal("local_only"))
        self.refused(go)
        looks = self.remote(self.keep["key"], far=True)
        seen = []
        self.assertTrue(tsh.until(lambda: seen.append(looks.view()) or seen[-1] == port.Refusal("unpaired")))
        self.assertEqual([got for got in seen if getattr(got, "jobs", None)], [])
        self.assertEqual((self.runs(), self.mark()), ([], None))
        self.own.goJob(self.run_id)  # the same key over loopback is still this PC's window
        self.need(self.own, self.runs, "the run")
        self.need(self.own, lambda: self.live(self.own, "running"), "the running row")
        self.assertEqual((len(self.runs()), self.mark()["run"]), (1, self.run_id))

    def test_neg_the_own_key_gives_no_typed_yes_there(self):
        self.serve()
        self.write_row(self.own)
        self.press_start(self.own)
        nitro, _paired = self.nitro()
        self.type(nitro, "evet")
        self.settle(nitro)
        self.assertEqual(self.stage, "ask")
        self.refused({"name": "send_text", "text": "evet"})
        self.settle(self.own)
        self.assertEqual((self.stage, self.runs(), self.mark()), ("ask", [], None))
        self.assertEqual(self.to_the_real_button(self.own, started=True), QUESTION)  # its yes over loopback counts

    def test_neg_both_listeners_get_the_own_key_at_once(self):
        self.serve()
        self.to_the_real_button(self.own)
        self.quiet()
        gate, got = threading.Barrier(2), {}
        go = {"name": "work_go", "job_id": self.run_id}
        clicks = {"near": self.own._service.submit, "far": self.refused}

        def click(name):
            gate.wait(10)
            got[name] = clicks[name](go)
        threads = [threading.Thread(target=click, args=(name,)) for name in clicks]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertIn("far", got)  # refused() came to its end: a 401
        self.assertNotIsInstance(got["near"], port.Refusal)
        self.assertTrue(tsh.until(self.runs))
        self.assertEqual((len(self.runs()), self.mark()["run"]), (1, self.run_id))
