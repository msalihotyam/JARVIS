"""AC7WIRE1: "Başlat" on a Kalanlar row without a brief, from the click to the plan card, on the service that
service_host.build builds. The children run their real code in this process, only the model's answers are given;
no test of it writes a brief file.
AC7ACCEPT2: from a run that waits for his word on its result to the delivered row."""
import json
import os
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from jarvis import accept_card, accept_store, card_flow, clarify, contract_dialog, job_sources, start_dialog, work_contract
from jarvis import work_brief_store, work_deliver, work_intake
from jarvis.core import AgentCore
from jarvis.face import net_server, port, wire
from jarvis.job_registry import FileStopMarkStore
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from tests import test_live_chain as chain  # the module, never its test class by name
from tests import test_live_mark as live  # the same rule
from tests import test_face_service_host as host  # not the name of its test class: the loader would run it here
from tests.test_face_net_server import TAIL
from tests.test_face_service_host import START_NOW, FakeConn, OwnedChild, WorkLaunch, known_usage, req
from tests.test_work_clarify_dialog import REST, ROUND1
from tests.test_work_plan import example
from tests.test_work_planner import FakePlanner, covering
from tests.test_work_proc import write_usage

NOW = datetime.fromtimestamp(START_NOW, timezone.utc)
PART1, PART2, CHANGE = "tarif saklamak, ben, Windows", "geri kalanlar", "platform yanlış"
OTHER = "bugün hava nasıl"
POLLS = 12_000  # of 10 ms: at least two minutes, spent only by a wait that fails


def until(check):
    """True as soon as check() holds. FLAKE1: the 5 s of host.until were too short for a turn on a slow CI runner."""
    for _ in range(POLLS):
        if check():
            return True
        threading.Event().wait(0.01)
    return False


class GatedChild(OwnedChild):
    """Started at once like a real child, alive until the gate opens; then it does its turn and is over."""

    def __init__(self, gate, turn):
        super().__init__(live=True)
        self.gate, self.turn = gate, turn

    def alive(self):
        if super().alive() and self.gate.is_set():
            self.turn()
            self.close()
        return super().alive()


class Children:
    """Runs the code of each child in this process. gate: when set, a dialog turn waits for it."""

    def __init__(self):
        self.root, self.turns, self.texts, self.intakes, self.gate = None, [], [], [], None
        self.model, self.rest, self.text_gone, self.target = True, REST, False, None

    def propose(self, kind, context):
        if kind == "questions":
            return ROUND1 if context["round"] == 1 else [{"slot": s, "text": f"{s}?"} for s in context["empty"]]
        return {PART1: {"goal": "tarif saklamak", "users": "ben", "platform": "Windows", "target_location": self.target or str(self.root)},
                PART2: self.rest, CHANGE: {"platform": "?"}, "Linux": {"platform": "Linux"}}.get(context["text"])

    def turn(self, rest):
        if self.model:
            start_dialog.main(rest, propose=self.propose, now=lambda: NOW)

    def __call__(self, argv):
        code, rest = argv[3], argv[4:]
        if code == job_sources.DIALOG_CODE and rest[0] == "--text-of":
            self.texts.append(rest)
            if not self.text_gone:
                start_dialog.main(rest, now=lambda: NOW)
        elif code == job_sources.DIALOG_CODE:
            self.turns.append(json.loads(Path(rest[7]).read_text(encoding="utf-8"))["text"])
            if self.gate is not None:
                return GatedChild(self.gate, lambda: self.turn(rest))
            self.turn(rest)
        else:
            assert code == job_sources.INTAKE_CODE
            self.intakes.append(rest)
            plan = json.dumps({**example(), **covering("unit", "contract-1"), "project_root": str(self.root),
                               "connector_classes": [], "operation_classes": [], "expires_at": START_NOW + 7 * 86_400})
            work_intake.main(rest, plan_model=FakePlanner(plan), clock=lambda: NOW)
        return OwnedChild()


class ChainCase(unittest.TestCase):
    boot, view, press, item, ask = (getattr(host.StartHostTest, name) for name in ("boot", "view", "press", "item", "ask"))

    def setUp(self):
        known_usage(self)
        patch = mock.patch.object(host, "until", until)  # item() waits with the name of its own module
        patch.start()
        self.addCleanup(patch.stop)
        self.kids = Children()
        self.service = self.boot(intake=self.kids, work=WorkLaunch(), own={})
        self.kids.root = self.root
        SQLiteMemoryStore(self.root / "data" / "jarvis.db")  # the app's own database, made before any start
        self.row = self.item()

    def texts(self):
        return [row.text for row in self.view().rows]

    def shown(self, part, count=1):
        self.assertTrue(until(lambda: sum(part in t for t in self.texts()) >= count), (part, self.texts(), self.kids.turns))

    def say(self, text):
        return self.press("send_text", text=text)

    def start(self):
        self.assertNotIsInstance(self.press("remaining_start", item_id=self.row), port.Refusal)
        self.shown(clarify.CONFIRM_PROMPT)
        self.stage("ask")

    def stage(self, name):
        self.assertTrue(until(lambda: getattr(self.host._starts._talk, "stage", "") == name), (name, self.texts()))

    def to_readback(self):
        self.start()
        self.say("evet")
        self.shown("Hangi platformda çalışacak?")
        self.stage("questions")
        self.say(PART1)
        self.shown("definition_of_done?")
        self.stage("questions")
        self.say(PART2)
        self.shown("tarif eklenip aranabiliyor")
        self.stage("readback")

    def ended(self):
        self.assertTrue(until(lambda: self.host._starts._talk is None and not self.host._starts._busy), self.texts())

    def briefs(self):
        folder = self.root / "talk" / "state" / "work_briefs"
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []

    def nothing_started(self):
        self.ended()
        self.assertEqual((self.briefs(), self.kids.intakes, self.work.calls, self.view().open_cards), ([], [], [], frozenset()))


class StartChainTest(ChainCase):
    def test_window_yes_starts_the_project(self):
        self.to_readback()
        self.assertEqual((self.briefs(), self.kids.intakes), ([], []))  # nothing before the yes
        self.say("evet")
        self.assertTrue(until(lambda: self.view().open_cards), self.texts())
        self.assertEqual(self.briefs(), [f"{self.row}.json"])
        kept = json.loads((self.root / "talk" / "state" / "work_briefs" / f"{self.row}.json").read_text(encoding="utf-8"))
        self.assertEqual(len(REST["acceptance_examples"]), 1)
        self.assertIn("tarif ekle", repr(kept))  # at least one acceptance example
        self.assertEqual(self.work.calls, [])
        card = next(iter(self.view().open_cards))
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.assertTrue(until(lambda: self.work.calls), self.texts())
        self.assertIn(f"item-{self.row}", self.work.calls[0])

    def test_plan_card_shows_the_contract(self):
        self.to_readback()
        self.say("evet")
        self.assertTrue(until(lambda: self.view().open_cards), self.texts())
        text = next(t for t in self.texts() if "İş boyu:" in t)
        core = AgentCore(ToolRegistry(), SQLiteMemoryStore(self.root / "data" / "jarvis.db"))
        plan = start_dialog.Plan.from_dict(work_intake._planning(core, f"item-{self.row}").get("plan"))
        brief = work_intake._read_brief(self.root / "talk" / "state" / "work_briefs" / f"{self.row}.json")
        contract = start_dialog.work_contract.contract_text(brief, plan)
        self.assertGreater(len(contract), 40)
        self.assertIn(contract, text)
        self.assertIn("Tarif defteri", text)

    def test_plan_card_without_contract_text_is_not_shown(self):
        self.kids.text_gone = True
        self.to_readback()
        self.say("evet")
        self.shown("plan metni okunamadı")
        self.assertEqual((len(self.kids.texts), self.view().open_cards, self.work.calls), (1, frozenset(), []))

    def test_neg_a_contract_too_long_for_the_card_is_said_and_not_shown(self):
        examples = [{**REST["acceptance_examples"][0], "text": "t" * card_flow.MAX_SHOWN}]  # allowed (clarify.MAX_TEXT)
        self.kids.rest = {**REST, "acceptance_examples": examples}
        self.to_readback()
        self.say("evet")
        self.assertTrue(until(lambda: self.view().open_cards or any("sığmıyor" in t for t in self.texts())), self.texts())
        self.assertEqual((self.view().open_cards, self.work.calls), (frozenset(), []))

    def test_missing_model_leaves_chat_working(self):
        self.kids.model = False
        self.press("remaining_start", item_id=self.row)
        self.shown("başlatılamadı: sorunun sonucu okunamadı")
        self.nothing_started()
        self.say("hi")
        self.shown("pong")

    def test_neg_cancel_starts_nothing(self):
        for n, stop in enumerate(("iptal", "hayır"), 1):
            with self.subTest(stop):
                self.press("remaining_start", item_id=self.row)
                self.shown(clarify.CONFIRM_PROMPT, n)
                self.stage("ask")
                self.say(stop)
                self.nothing_started()
        self.to_readback_again()
        self.say("iptal")
        self.nothing_started()
        self.say("evet")  # a yes after the end is an ordinary message
        self.shown("pong")
        self.nothing_started()

    def to_readback_again(self):
        self.press("remaining_start", item_id=self.row)
        self.stage("ask")
        for text, then in (("evet", "questions"), (PART1, "questions"), (PART2, "readback")):
            self.say(text)
            self.stage(then)

    def test_neg_an_unrelated_message_is_no_answer(self):
        self.start()
        self.say(OTHER)
        self.shown("pong")  # it went to the chat
        self.shown("soru yanıtlanmadı")
        self.nothing_started()
        self.assertEqual(len(self.kids.turns), 1)  # and never to the dialog

    def test_neg_a_remote_start_stays_refused(self):
        registry = self.host._registry
        phone = registry.pair(registry.issue_code(START_NOW), "phone", START_NOW)
        refused = (200, port.Refusal("local_only"))
        for peer in (TAIL, net_server.LOOPBACK):
            self.assertEqual(self.ask(phone.key, peer, "remaining_start", item_id=self.row), refused)
        self.assertEqual((self.kids.turns, self.view().open_cards), ([], frozenset()))
        self.start()
        command = wire.encode_command(port.Command("send_text", text="evet"))
        conn = FakeConn(req("POST", "/command", command, phone.key))
        self.own["server"].handle_connection(conn, TAIL)
        self.assertEqual(conn.sent.split(b" ")[1], b"200")
        self.shown("pong")  # an ordinary message: a yes from another device answers nothing
        self.assertEqual((len(self.kids.turns), self.host._starts._talk.stage), (1, "ask"))
        self.assertEqual((self.briefs(), self.kids.intakes), ([], []))

    def test_neg_a_changed_row_text_needs_a_new_yes(self):
        self.to_readback()
        path = self.root / "talk" / "state" / "remaining.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["rows"][0]["work"] = "Tarif defteri ve takvim"
        path.write_text(json.dumps(doc), encoding="utf-8")
        inner = self.host._service._inner
        inner._remaining_redraw(inner._feed)  # the pane rereads its file by a clock of its own
        self.assertTrue(until(lambda: self.view().remaining_ids and self.view().remaining_ids[0] != self.row))
        old, new = self.row, self.view().remaining_ids[0]
        self.assertIsInstance(self.press("remaining_start", item_id=old), port.Refusal)
        got = self.press("remaining_start", item_id=new)  # the yes that is open belongs to the old text
        self.assertEqual((type(got), got.reason), (port.Refusal, "dialog"))
        self.say("iptal")
        self.nothing_started()
        self.press("remaining_start", item_id=new)
        self.shown(f"“Tarif defteri ve takvim”\n{clarify.CONFIRM_PROMPT}")
        self.assertIn("Tarif defteri ve takvim", self.kids.turns[-1])
        self.assertEqual((self.briefs(), self.kids.intakes), ([], []))

    def test_neg_a_yes_while_the_readback_is_made_approves_nothing(self):
        self.start()
        for text, then in (("evet", "questions"), (PART1, "questions")):
            self.say(text)
            self.stage(then)
        self.kids.gate = threading.Event()
        self.addCleanup(self.kids.gate.set)
        self.say(PART2)
        self.assertTrue(until(lambda: self.kids.turns[-1] == PART2))
        self.say("evet")
        self.shown("mesajın alınmadı")
        self.kids.gate.set()
        self.stage("readback")
        self.assertEqual((self.briefs(), self.kids.intakes), ([], []))

    def test_neg_a_readback_that_was_not_shown_is_never_approved(self):
        self.start()
        for text, then in (("evet", "questions"), (PART1, "questions")):
            self.say(text)
            self.stage(then)
        ui = self.host._starts._ui
        self.host._starts._ui = (lambda text: False if "aranabiliyor" in text else ui[0](text), *ui[1:])
        self.say(PART2)
        self.shown("soru gösterilemedi")
        self.say("evet")
        self.shown("pong")
        self.nothing_started()

    def test_neg_a_correction_needs_a_new_yes(self):
        self.to_readback()
        self.say(CHANGE)  # empties that answer: it is asked again
        self.stage("questions")
        self.say("Linux")
        self.shown("Platform: Linux")
        self.stage("readback")
        self.assertEqual((self.briefs(), self.kids.intakes), ([], []))
        self.say("evet")
        self.assertTrue(until(lambda: self.view().open_cards), self.texts())
        self.assertIn("Linux", (self.root / "talk" / "state" / "work_briefs" / f"{self.row}.json").read_text(encoding="utf-8"))

    def test_neg_a_target_that_is_no_full_path_is_not_kept(self):
        self.kids.target = "Masaüstü"
        self.to_readback()
        self.say("evet")
        self.shown("onaylanan özet kaydedilemedi")
        self.nothing_started()

    def test_neg_the_card_text_child_reports_only_the_plan_it_was_asked_for(self):
        self.to_readback()
        self.say("evet")
        self.assertTrue(until(lambda: self.view().open_cards), self.texts())
        run, plan_hash, db, brief = self.kids.texts[0][1:8:2]
        report = self.root / "text-report.json"

        def end(*parts):
            report.unlink(missing_ok=True)  # each call is judged by its own report
            code = start_dialog.main([x for pair in zip(start_dialog._TEXT, (*parts, str(report))) for x in pair])
            return code, json.loads(report.read_text(encoding="utf-8"))["end"]

        gone = self.root / "gone.db"
        self.assertEqual(end(run, plan_hash, db, brief), (0, "text"))
        self.assertEqual(end(run, "0" * 64, db, brief), (1, "no_text"))
        self.assertEqual(end(run, plan_hash, db, str(self.root / "no-brief.json")), (1, "no_text"))
        self.assertEqual(end("item-unknown", plan_hash, db, brief), (1, "failed"))
        self.assertEqual(end(run, plan_hash, str(gone), brief), (1, "no_db"))
        self.assertFalse(gone.exists())  # no ledger was made

    def test_neg_the_card_text_child_never_makes_an_empty_ledger(self):
        self.to_readback()
        self.say("evet")
        self.assertTrue(until(lambda: self.view().open_cards), self.texts())
        run, plan_hash, db, brief = self.kids.texts[0][1:8:2]
        report, ledger = self.root / "text-report.json", self.root / "other.db"

        def end(db):
            report.unlink(missing_ok=True)
            parts = (run, plan_hash, str(db), brief, str(report))
            code = start_dialog.main([x for pair in zip(start_dialog._TEXT, parts) for x in pair])
            return code, json.loads(report.read_text(encoding="utf-8"))["end"]

        ledger.write_bytes(b"x")
        real, removed = Path.is_file, []

        def is_file(path, *args, **kw):
            there = real(path, *args, **kw)
            if path == ledger and there:
                ledger.unlink()  # someone removes it between the look and the open
                removed.append(path)
            return there
        with mock.patch.object(Path, "is_file", is_file):
            self.assertEqual(end(ledger), (1, "failed"))
        self.assertEqual((removed, ledger.exists()), ([ledger], False))

        ledger.write_bytes(b"")
        self.assertEqual(end(ledger), (1, "no_db"))
        self.assertEqual(ledger.stat().st_size, 0)  # no tables were written into it

        opened, real_open = [], start_dialog.open_core

        def open_core(path):
            with self.assertRaises(PermissionError):
                os.unlink(path)  # held: nobody can remove it before it is open
            opened.append(path)
            return real_open(path)
        with mock.patch.object(start_dialog, "open_core", open_core):
            self.assertEqual(end(db), (0, "text"))
        self.assertEqual(opened, [db])

    def test_neg_the_real_child_process_reports_a_missing_ledger(self):
        report, gone = self.root / "text-report.json", self.root / "gone.db"
        values = ("item-" + self.row, "0" * 64, str(gone), str(self.root / "no-brief.json"), str(report))
        argv = [x for pair in zip(start_dialog._TEXT, values) for x in pair]
        done = subprocess.run([sys.executable, "-I", "-c", job_sources.DIALOG_CODE, *argv], cwd=self.root,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        self.assertEqual(done.returncode, 1, done.stderr[-500:])
        self.assertEqual(json.loads(report.read_text(encoding="utf-8")), {"end": "no_db"})
        self.assertFalse(gone.exists())

    def child(self):
        """(exit code, report, how often the request file was read) of one real dialog turn."""
        ask, report = self.root / "ask.json", self.root / "turn-report.json"
        report.unlink(missing_ok=True)  # a turn never writes over a report
        ask.write_text(json.dumps({"conversation_id": "start-x", "text": "Bunu proje olarak başlat: Tarif defteri", "turn": 1,
                                   "boot_id": "0123456789abcdef", "pending": None, "seen": None}), encoding="utf-8")
        turn = ["--item", self.row, "--folder", str(self.root), "--db", str(self.root / "data" / "jarvis.db"),
                "--request", str(ask), "--report", str(report)]
        with mock.patch.object(contract_dialog, "_read_json", wraps=contract_dialog._read_json) as read:
            code = start_dialog.main(turn, propose=self.kids.propose, now=lambda: NOW)
        reads = sum(str(call.args[0]) == str(ask) for call in read.call_args_list)
        return code, json.loads(report.read_text(encoding="utf-8")), reads

    def test_neg_a_brief_that_cannot_be_kept_fails_the_turn(self):
        code, report, _reads = self.child()
        self.assertEqual((code, report["end"]), (0, "answered"))
        with mock.patch.object(start_dialog, "_keep", side_effect=OSError("disk full")):
            code, report, _reads = self.child()
        self.assertEqual((code, report["end"]), (1, "failed"))  # no report of success before the brief is kept

    def test_one_parsed_request_goes_through_the_turn(self):
        with mock.patch.object(start_dialog, "_keep") as keep:
            self.assertEqual(self.child()[::2], (0, 1))
        self.assertEqual(keep.call_args.args[3]["conversation_id"], "start-x")

    # -- AC7WIRE1FIX: an "evet" belongs to one read-back that was shown whole ------------------------------------

    def to_last_question(self):
        self.start()
        for text in ("evet", PART1):
            self.say(text)
            self.stage("questions")

    def yes_goes_to_the_chat(self):
        self.say("evet")
        self.shown("pong")
        self.nothing_started()

    def test_neg_a_readback_over_the_row_limit_is_refused_before_it_is_asked(self):
        long = "uzun metin " * 136
        self.kids.rest = {**REST, "definition_of_done": long, "constraints": long, "out_of_scope": long,
                          "acceptance_examples": [{"text": long, "check": "test_add"}], "outgoing_or_money": True}
        self.to_last_question()
        self.say(PART2)
        self.shown("metin tek satıra sığmıyor; amacı, sınırları ya da teslimi kısaltıp yeniden başlat")
        self.assertFalse([t for t in self.texts() if "uzun metin" in t])  # no part of it was ever on screen
        self.yes_goes_to_the_chat()

    def test_neg_a_readback_the_window_shows_changed_takes_no_yes(self):
        self.kids.rest = {**REST, "constraints": "bulut\u202eyok"}  # the window drops this sign without a word
        self.to_last_question()
        self.say(PART2)
        self.shown("başlatılamadı: ")
        self.yes_goes_to_the_chat()

    def test_neg_a_manual_example_shows_its_check_text_before_the_yes(self):
        self.kids.rest = {**REST, "acceptance_examples": [{"text": "liste açılır", "check": "gizli not", "manual": True}]}
        self.to_last_question()
        self.say(PART2)
        self.stage("readback")
        self.assertTrue([t for t in self.texts() if "Anladığım kadarıyla" in t and "- Elle kontrol notu: gizli not" in t], self.texts())

    def test_neg_a_folder_name_the_window_shows_changed_takes_no_yes(self):
        for sign in ("\u200d", "\ufe0f", "\u00a0"):  # a joiner, a variation sign, a no-break space
            with self.subTest(sign=ascii(sign)):
                self.kids.target = str(self.root / f"not{sign}lar")
                self.to_last_question()
                self.say(PART2)
                self.shown("görünmeyen ya da özel bir karakter")
                self.yes_goes_to_the_chat()

    def test_neg_a_readback_in_a_window_without_rows_takes_no_yes(self):
        self.to_last_question()
        self.press("resize", size="ring")
        self.say(PART2)
        self.ended()
        self.assertEqual(self.texts(), [])
        self.press("resize", size="small")
        self.shown("soru gösterilemedi")
        self.yes_goes_to_the_chat()

    def test_neg_a_readback_that_is_not_drawn_takes_no_yes(self):
        self.to_last_question()
        inner = self.host._service._inner
        with mock.patch.object(inner, "view", return_value=port.Refusal("bad_device")):
            self.say(PART2)
            self.assertTrue(until(lambda: self.host._starts._talk is None and not self.host._starts._busy))
        self.shown("soru gösterilemedi")
        self.yes_goes_to_the_chat()

    def test_neg_a_yes_after_the_row_text_changed_saves_no_brief(self):
        self.to_readback()
        path, turns = self.root / "talk" / "state" / "remaining.json", len(self.kids.turns)
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["rows"][0]["work"] = "Tarif defteri ve takvim"
        path.write_text(json.dumps(doc), encoding="utf-8")
        self.say("evet")  # the pane has not reread the file yet
        self.shown("satırın metni bu arada değişti")
        self.nothing_started()
        self.assertEqual(len(self.kids.turns), turns)

    def test_neg_a_brief_file_of_another_origin_is_not_the_approved_one(self):
        self.to_readback()
        folder = self.root / "talk" / "state" / "work_briefs"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{self.row}.json").write_text(json.dumps({"goal": "başka iş"}), encoding="utf-8")
        self.say("evet")
        self.shown("onaylanan özet kaydedilemedi")
        self.ended()
        self.assertEqual((self.kids.intakes, self.view().open_cards), ([], frozenset()))

    def test_neg_a_screened_correction_ends_the_shown_readback(self):
        self.to_readback()
        inner, turns = self.host._service._inner, len(self.kids.turns)
        with mock.patch.object(inner, "_screened", return_value=False):
            self.say("platform başka")
        self.shown("soru yanıtlanmadı")
        self.yes_goes_to_the_chat()
        self.assertEqual(len(self.kids.turns), turns)

    def test_neg_unrelated_chat_in_an_open_dialog_approves_nothing(self):
        self.to_last_question()
        turns, doubt = len(self.kids.turns), host.service_host.DOUBT_ASK
        self.say(OTHER)  # V2DIALOGTEXT1 F4: it may be another subject, so he is asked and it is not taken yet
        self.shown(doubt)
        self.assertEqual((len(self.kids.turns), self.host._starts._talk.stage), (turns, "questions"))
        self.say("evet")  # his answer after all: taken as an answer to the question, never as a yes
        self.assertTrue(until(lambda: self.kids.turns[-1] == OTHER))
        self.stage("questions")
        self.assertEqual((self.briefs(), self.kids.intakes), ([], []))
        self.say(PART2)
        self.stage("readback")
        turns = len(self.kids.turns)
        self.say(OTHER)
        self.shown(doubt, 2)
        self.assertEqual((len(self.kids.turns), self.host._starts._talk.stage), (turns, "readback"))
        self.say("evet")  # the yes says "that was my answer": it approves no read-back
        self.assertTrue(until(lambda: self.kids.turns.count(OTHER) == 2), self.texts())
        self.stage("readback")  # a new read-back of the same words: it needs its own yes
        self.assertEqual((self.briefs(), self.kids.intakes, self.view().open_cards), ([], [], frozenset()))

    def test_neg_a_child_call_of_another_form_does_nothing(self):
        turn = ["--item", self.row, "--folder", str(self.root), "--a", "x", "--b", "x", "--c", "x"]
        for argv in ([], turn[:8], [*turn, "x"], ["--row", *turn[1:]], ["--text-of", "x"]):
            with self.subTest(argv=argv):
                self.assertEqual(start_dialog.main(argv, propose=self.kids.propose, now=lambda: NOW), 2)


class ResultIntake(live.LiveIntake):
    """AC7ACCEPT2: the children of the start chain, and the one that lists the waiting runs from the ledger."""

    def __init__(self):
        super().__init__()
        self.waits, self.reads, self.torn = {}, 0, False

    def __call__(self, argv, *a, **k):
        if argv[3] != job_sources.WORK_CODE:
            return super().__call__(argv, *a, **k)
        self.reads += 1
        Path(argv[argv.index("--report") + 1]).write_text(
            "{" if self.torn else json.dumps({"end": "done", "runs": list(self.waits.values())}), encoding="utf-8")
        return OwnedChild()


class ResultLaunch(WorkLaunch):
    """The run's child: it asks until the store holds an answer for every number, and delivers once it does."""

    def __init__(self, test):
        super().__init__()
        self.test, self.unsettled, self.page = test, 0, True

    def __call__(self, argv, *a, **k):
        if "run" not in argv:
            return super().__call__(argv, *a, **k)
        self.calls.append(argv)
        got = self.turn(argv)
        Path(argv[argv.index("--report") + 1]).write_text(json.dumps(got), encoding="utf-8")
        return OwnedChild()

    def turn(self, argv):
        test, answer = self.test, None
        facts = test.facts
        if "--answers" in argv:
            path = Path(argv[argv.index("--answers") + 1])
            answer = accept_store.collected(path.parent, facts["run"], facts["plan_hash"], facts["brief_hash"], facts["commit"])
        if answer is not None and answer.rejected:
            test.kids.waits.clear()
            return {"end": "failed", "runs": [], "reason": f"live: needs_input: rejected: example {answer.rejected[0]} 'x'"}
        if facts["state"] == "accepting" and (answer is None or set(answer.accepted) != set(facts["numbers"])):
            test.kids.waits[facts["run"]] = facts
            return {"end": "failed", "runs": [], "reason": "live: needs_input", "waiting": facts["numbers"]}
        if self.unsettled:
            self.unsettled -= 1
            facts["state"], facts["numbers"] = "integrating", []
            test.kids.waits[facts["run"]] = facts
            return {"end": "failed", "runs": [], "reason": "live: not_delivered"}
        test.kids.waits.clear()
        if not self.page:
            return {"end": "done", "runs": []}
        name = f"tarif-teslim-{facts['run']}"
        folder = Path(test.folders["live_delivery_root"]) / name
        folder.mkdir()
        (folder / "OZET.txt").write_text("Teslim özeti: her şey yerinde.", encoding="utf-8")
        return {"end": "done", "runs": [], "delivery": name}


class ResultTest(live.LiveCase):
    """AC7ACCEPT2: a run that waits for his word on its result, on the service that service_host.build builds."""

    LONG = 1200  # characters of one example: two of them do not fit one card

    def setUp(self):
        super().setUp()
        self.kids, self.work, self.facts = ResultIntake(), ResultLaunch(self), None
        self.own, self.out = {}, self.temp / "outputs"
        self.out.mkdir()

    def up(self, **more):
        self.boot(**{"intake": self.kids, "work": self.work, "own": self.own, "output_folder": self.out, **more})

    def brief(self, manual):
        auto = {"text": "tarif ekle", "check": "test_add"}
        return {"goal": "tarif saklamak", "users": "ben", "platform": "Windows", **REST,
                "target_location": str(self.temp / "tarif"),
                "acceptance_examples": [auto, *({"text": text, "check": "aç ve bak", "manual": True} for text in manual)]}

    def begun(self, *manual, **more):
        """Approved, "Gerçekten çalıştır" pressed: the child works and ends."""
        self.up(**more)
        self.assertTrue(until(lambda: self.view().remaining_ids))
        item = self.view().remaining_ids[0]
        brief = self.brief(manual)
        host.put_brief(self.root, item, json.dumps(brief))
        run = self.offered()
        digest = work_contract.contract(clarify.fill_brief(clarify.ProjectBrief(), brief)).digest
        self.facts = {"run": run, "state": "accepting", "plan_hash": live.HASH, "brief_hash": digest, "commit": "a" * 40,
                      "plan_size": "small", "numbers": list(range(2, 2 + len(manual)))}
        self.assertNotIsInstance(self.press("work_go", job_id=run), port.Refusal)
        return run

    def card(self, not_this=None):
        """The open result card."""
        def found():
            return [c for c in self.view().open_cards if c != not_this and c in self.starts._answers]  # not the start card
        self.assertTrue(until(found), self.texts())
        return found()[0]

    def texts(self):
        return [r.text[:80] for r in self.view().rows]

    def said_row(self, part):
        self.assertTrue(until(lambda: any(part in r.text for r in self.view().rows)), (part, self.texts()))
        return next(r for r in self.view().rows if part in r.text)

    def tap(self, card, choice="approve"):
        self.assertNotIsInstance(self.press("card_tap", card_id=card, choice=choice), port.Refusal)

    def store(self, run):
        return job_sources.answers_path(self.state, run)

    def answered(self):
        return ["--answers" in call for call in self.runs()]

    def ended_as(self):
        return "\n".join(r["title"] for r in self.view().jobs.get("done", ()))

    def quiet(self):
        for _ in range(3):
            self.starts._pump()

    def test_phone_cannot_accept_a_result(self):
        run = self.begun("ekran okunaklı")
        card = self.card()
        registry = self.host._registry
        other = registry.pair(registry.issue_code(START_NOW), "phone", START_NOW)
        rows = self.host._starts._ui[1].__self__._cards  # what the phone's side reads: the card has no title there
        row = next(r for r in rows if r["card_id"] == card)
        got = host.phone_card_source.card_for_reply([row], row.get("reply_to"), host.talk_redact.redact)
        self.assertEqual((row["secret"], got), (True, None))  # the phone is given no card at all
        plan = {**row, "text": row["text"].replace(accept_card.KIND, "plan", 1)}  # control: only the class word keeps it back
        self.assertIsNotNone(host.phone_card_source.card_for_reply([plan], row.get("reply_to"), host.talk_redact.redact))
        for peer in (net_server.LOOPBACK, TAIL):
            self.assertEqual(self.ask(other.key, peer, "card_tap", card_id=card, choice="approve"),
                             (200, port.Refusal("local_only")))
        with mock.patch.object(net_server, "REMOTE_COMMANDS", net_server.REMOTE_COMMANDS | net_server._OWN_COMMANDS):
            for peer in (net_server.LOOPBACK, TAIL):  # the service itself refuses it too
                self.assertIsInstance(self.ask(other.key, peer, "card_tap", card_id=card, choice="approve")[1], port.Refusal)
        self.quiet()
        self.assertEqual((self.store(run).exists(), self.answered(), self.view().open_cards), (False, [False], frozenset({card})))
        self.assertEqual(self.ask(self.own["key"], net_server.LOOPBACK, "card_tap", card_id=card, choice="approve"), (200, None))
        self.said_row("teslim edildi")  # his own window: the same card accepts

    def test_neg_a_rejection_never_delivers(self):
        self.begun("ekran okunaklı")
        self.tap(self.card(), "reject")
        said = self.said_row("teslim edilmeyecek").text
        self.assertIn("Sonucu kabul etmedin: 2. örnek", said)
        self.assertIn("ekran okunaklı", said)
        self.assertTrue(until(lambda: self.answered() == [False, True]), self.answered())
        self.assertTrue(until(lambda: "kabul etmedin: 2. örnek" in self.ended_as()), self.ended_as())
        self.quiet()
        self.assertEqual((self.view().open_cards, list(Path(self.folders["live_delivery_root"]).iterdir()), list(self.out.iterdir())),
                         (frozenset(), [], []))
        self.assertFalse([t for t in self.texts() if "teslim edildi" in t])
        self.assertEqual(len(self.runs()), 2)

    def test_done_row_without_delivery_has_no_open_action(self):
        self.work.page = False
        self.begun("ekran okunaklı")
        self.tap(self.card())
        row = self.said_row("gösterilecek bir teslim özeti yok")
        self.assertEqual((row.chips, list(self.out.iterdir())), ((), []))
        self.assertIsInstance(self.press("view_open", entry_id=row.entry_id, index=0), port.Refusal)

    def test_done_row_opens_the_summary(self):
        run = self.begun("ekran okunaklı")
        self.tap(self.card())
        row = self.said_row("teslim edildi")
        self.assertEqual([(c.kind, c.name) for c in row.chips], [("file", f"teslim-{run}.md")])
        got = self.press("output_get", entry_id=row.entry_id, index=0, job=host.OUTPUT_JOB)
        self.assertNotIsInstance(got, port.Refusal)  # the way a paired window's "Aç" takes it
        self.assertEqual((self.out / f"teslim-{run}.md").read_text(encoding="utf-8"), "Teslim özeti: her şey yerinde.")

    def test_a_result_with_two_cards_ends_done_after_both(self):
        run = self.begun("a" * self.LONG, "b" * self.LONG)
        first = self.card()
        self.tap(first)
        second = self.card(not_this=first)
        self.quiet()
        self.assertEqual(self.answered(), [False])  # one answer is missing: no child yet
        self.tap(second)
        self.said_row("teslim edildi")
        self.assertEqual(self.answered(), [False, True])
        kept = accept_store.collected(self.store(run).parent, run, *(self.facts[k] for k in ("plan_hash", "brief_hash", "commit")))
        self.assertEqual((kept.accepted, kept.rejected), ((2, 3), ()))

    def test_an_open_card_is_shown_again_after_a_restart(self):
        run = self.begun("a" * self.LONG, "b" * self.LONG)
        first = self.card()
        self.tap(first)
        second = self.card(not_this=first)
        self.host.stop(5.0)
        self.up(root=self.root)
        again = self.card()
        row = next(r for r in self.view().rows if r.card_id == again)
        self.assertIn("b" * 100, row.text)
        self.assertNotIn("a" * 100, row.text)  # the first card's word was kept
        self.assertNotEqual(again, second)
        self.assertEqual(len(self.runs()), 1)
        self.tap(again)
        self.said_row("teslim edildi")
        self.assertIn(run, self.runs()[-1])

    def test_an_unsettled_delivery_is_finished_again_without_an_answer(self):
        self.work.unsettled = 1
        self.begun("ekran okunaklı")
        self.tap(self.card())
        self.said_row("teslim edildi")
        self.assertEqual(self.answered(), [False, True, False])

    def test_neg_a_delivery_that_never_settles_is_tried_three_times(self):
        self.work.unsettled = 99
        self.begun("ekran okunaklı")
        self.tap(self.card())
        self.said_row("bitirilemedi")
        self.quiet()
        self.assertEqual(len(self.runs()), 1 + host.service_host.RESULT_TRIES)

    def test_an_unknown_delivery_is_shown_as_such(self):
        with mock.patch.object(self.work, "turn", lambda argv: {
                "end": "failed", "runs": [], "reason": f"live: delivery_unknown: tarif-teslim-{self.facts['run']}"}):
            run = self.begun("ekran okunaklı")
            want = f"Teslim belirsiz: tarif-teslim-{run}"
            self.assertTrue(until(lambda: want in self.ended_as()), self.ended_as())
            self.quiet()
        self.assertEqual((len(self.runs()), self.view().open_cards), (1, frozenset()))  # never tried again by itself
        self.assertFalse([t for t in self.texts() if "teslim edildi" in t])

    def test_neg_a_changed_brief_shows_no_card(self):
        real = ResultLaunch.turn

        def changed(argv):
            item = self.facts["run"][5:21]
            host.put_brief(self.root, item, json.dumps({**self.brief(["ekran okunaklı"]), "goal": "başka"}))
            return real(self.work, argv)
        with mock.patch.object(self.work, "turn", changed):
            self.begun("ekran okunaklı")
            self.said_row("onayladığın özet değil")
        self.assertEqual((self.view().open_cards, len(self.runs())), (frozenset(), 1))

    def test_neg_an_answer_that_is_not_kept_starts_nothing(self):
        run = self.begun("ekran okunaklı")
        card = self.card()
        self.store(run).parent.mkdir(exist_ok=True)
        self.store(run).mkdir()  # no file can be written in its place
        self.tap(card)
        self.said_row("yanıtın kaydedilemedi")
        self.quiet()
        self.assertEqual(self.answered(), [False])

    def test_two_windows_tap_one_card_at_the_same_time_and_one_child_starts(self):
        """CK10: his window here and his other window over loopback."""
        self.begun("ekran okunaklı")
        card, gate, got = self.card(), threading.Barrier(2), []

        def here():
            gate.wait(5)
            got.append(self.press("card_tap", card_id=card, choice="approve"))

        def there():
            gate.wait(5)
            got.append(self.ask(self.own["key"], net_server.LOOPBACK, "card_tap", card_id=card, choice="approve"))
        both = [threading.Thread(target=f) for f in (here, there)]
        for t in both:
            t.start()
        for t in both:
            t.join(10)
        self.said_row("teslim edildi")
        self.quiet()
        self.assertEqual((len(got), self.answered()), (2, [False, True]))

    def test_neg_only_resume_uses_the_finish_door(self):
        self.work.unsettled = 1
        self.begun("ekran okunaklı")  # his click
        self.tap(self.card())
        self.said_row("teslim edildi")
        self.assertEqual(at_the_door(self.runs()), [False, True, True])
        self.assertFalse(any(at_the_door(call for call in self.work.calls if "run" not in call)))

    def test_neg_a_scan_that_failed_leaves_the_deferred_runs(self):
        self.begun("ekran okunaklı")
        self.card()
        gone_on = []
        self.patch(self.starts, "_next", gone_on.append)
        ended = {"end": "failed", "runs": [], "reason": "live: needs_input", "waiting": [2]}
        self.starts._later.add("deferred")
        self.kids.torn = True
        self.starts._after_run("another", ended)
        self.assertEqual((self.starts._later, gone_on), ({"deferred"}, []))
        self.kids.torn = False
        self.starts._after_run("another", ended)
        self.assertEqual((self.starts._later, gone_on), (set(), ["deferred"]))

    def test_a_child_that_ends_while_the_door_is_busy_is_not_missed(self):
        self.begun("ekran okunaklı")
        card, finish, asked = self.card(), self.starts._runs.finish, []

        def busy_once(run, *a, **k):
            asked.append(run)
            if len(asked) > 1:
                return finish(run, *a, **k)
            self.starts._after_run("another", None)  # the child it has to wait for ends just here
            return job_sources.Refused("busy")
        self.patch(self.starts._runs, "finish", busy_once)
        self.tap(card)
        self.said_row("teslim edildi")
        self.assertEqual((len(asked), self.answered()), (2, [False, True]))

    def test_neg_a_start_tap_while_his_no_is_saved_asks_for_no_second_card(self):
        run = self.begun("ekran okunaklı")
        card, save, seen = self.card(), self.starts._result_refused, []

        def saving(*a):
            self.starts._result_again(next(iter(self.view().remaining_ids)), run)
            self.quiet()
            seen.extend(c for c in self.starts._answers if c != card)
            return save(*a)
        self.patch(self.starts, "_result_refused", saving)
        self.tap(card, "reject")
        self.assertTrue(until(lambda: self.answered() == [False, True]))
        self.assertEqual((seen, [c for c in self.starts._answers if c != card]), ([], []))

    def test_neg_a_stop_child_leaves_no_waiting_run_behind(self):
        """CDX F15, the whole path: the child that stops another run holds the one place, his yes comes meanwhile, and
        the run goes on by itself when that child has ended."""
        run = self.begun("ekran okunaklı")
        card, runs = self.card(), self.starts._runs
        other, hold, at_work, got = "item-" + "f" * 16, threading.Event(), threading.Event(), []
        self.addCleanup(hold.set)
        real = runs._ask

        def ask(mode, *a, **k):
            if mode != "stop":
                return real(mode, *a, **k)
            at_work.set()
            hold.wait(30)
            return {"end": "done", "runs": [other]}
        self.patch(runs, "_ask", ask)
        stop = threading.Thread(target=lambda: got.append(runs.stop_paused(other)))
        stop.start()
        self.assertTrue(at_work.wait(30))
        self.tap(card)
        self.said_row("başka bir işin bitmesini bekliyor")
        self.assertEqual((self.answered(), self.starts._later), ([False], {run}))
        self.quiet()
        self.assertEqual(self.answered(), [False])  # nothing starts beside the other child
        hold.set()
        stop.join(30)
        self.said_row("teslim edildi")
        self.assertEqual((got, self.answered(), self.starts._later), ([other], [False, True], set()))

    def test_neg_a_failed_scan_is_remembered(self):
        """CDX F16: after a scan that failed no later end drains the runs that were put off from the old facts."""
        run = self.begun("ekran okunaklı")
        self.card()
        gone_on, old = [], dict(self.starts._results)
        self.patch(self.starts, "_next", lambda one: gone_on.append((one, self.starts._results.get(one))))
        ended = {"end": "failed", "runs": [], "reason": "live: needs_input", "waiting": [2]}
        with self.starts._lock:
            self.starts._later |= {run, "gone"}
            self.starts._results["gone"] = old[run]
        self.kids.torn = True
        self.starts._after_run("another", ended)
        for end in (None, ended):  # the next end asks again, also one without a report
            self.starts._after_run("another", end)
            self.assertEqual((self.starts._later, gone_on), ({run, "gone"}, []))
        self.kids.torn, reads = False, self.kids.reads
        new = {**self.kids.waits[run], "state": "integrating"}
        self.kids.waits[run] = new
        self.starts._after_run("another", None)
        self.assertEqual((self.kids.reads - reads, self.starts._later), (1, set()))
        self.assertEqual(gone_on, [("gone", None), (run, self.starts._results[run])])  # the new facts, and none
        self.assertEqual(self.starts._results[run]["state"], "integrating")
        self.starts._after_run("another", None)
        self.assertEqual(self.kids.reads - reads, 1)  # it is asked once more, not for ever

    def test_neg_a_scan_that_fails_meanwhile_keeps_the_runs(self):
        run = self.begun("ekran okunaklı")
        self.card()
        gone_on, real = [], self.starts._report
        self.patch(self.starts, "_next", gone_on.append)
        self.starts._later.add(run)
        self.starts._unread = object()

        def newer(*a):  # while this good answer is on its way, a later scan fails
            got = real(*a)
            self.starts._unread = object()
            return got
        self.patch(self.starts, "_report", newer)
        self.starts._after_run("another", None)
        self.assertEqual((self.starts._later, gone_on), ({run}, []))

    def test_neg_a_scan_goes_on_with_no_run_that_works_already(self):
        run = self.begun("ekran okunaklı")
        self.card()
        gone_on = []
        self.patch(self.starts, "_next", gone_on.append)
        self.patch(self.starts._runs, "lives", lambda _run: True)
        self.starts._later.add(run)
        self.starts._unread = object()
        self.starts._after_run("another", None)
        self.assertEqual((self.starts._later, gone_on), (set(), []))

    def test_neg_a_good_report_without_a_run_is_no_failed_scan(self):
        run = self.begun("ekran okunaklı")
        self.card()
        self.kids.waits.clear()
        self.starts._later.add(run)
        self.starts._unread = object()
        self.starts._after_run("another", None)
        self.assertEqual((self.starts._unread, self.starts._later, run in self.starts._results), (None, set(), False))

    def test_neg_an_answer_older_than_the_last_child_starts_no_second_one(self):
        """Two scans cross: the run of the first answer was delivered before the second answer was there."""
        run = self.begun("ekran okunaklı")
        self.card()
        gone_on, real, began = [], self.starts._report, [1]
        self.patch(self.starts, "_next", gone_on.append)

        def crossed(*a):
            got = real(*a)
            self.starts._resumed[run] = began[0]
            return got
        self.patch(self.starts, "_report", crossed)
        ended = {"end": "failed", "runs": [], "reason": "live: needs_input", "waiting": [2]}
        self.starts._after_run(run, ended)
        self.assertEqual(gone_on, [])
        self.starts._after_run(run, ended)  # no child began since this question
        self.assertEqual(gone_on, [run])

    def test_neg_a_full_report_drops_no_run_it_does_not_name(self):
        run = self.begun("ekran okunaklı")
        self.card()
        gone_on, old = [], self.starts._results[run]
        self.patch(self.starts, "_next", lambda one: gone_on.append((one, self.starts._results.get(one))))
        for count, facts in ((job_sources.WAITING_CAP, old), (job_sources.WAITING_CAP - 1, None)):
            with self.subTest(count):
                names = ["item-" + f"{n:016x}" for n in range(count)]
                self.kids.waits = {name: {**old, "run": name} for name in names}
                gone_on.clear()
                self.starts._results = {run: old, **self.kids.waits}
                self.starts._later = {run}
                self.starts._unread = object()
                self.starts._after_run("another", None)
                self.assertEqual((gone_on, self.starts._later), ([(run, facts)], set()))


def at_the_door(calls):
    return ["--finish-only" in call for call in calls]


class RealRun:
    """The runner's and the start chain's launch for the work module: its real code in a real process. Given are only
    the two programs (tests.test_live_chain has them), their folder of settings and the time."""

    AHEAD = """import sys, tempfile, time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
root, now = Path(sys.argv.pop(1)), float(sys.argv.pop(1))
sys.path.insert(0, sys.argv.pop(1))
tempfile.tempdir = str(root / "scratch")
from jarvis import work_proc
from tests import test_live_chain as chain
if __name__ == "__main__":
    work_proc._live_world = lambda: {
        "writer_runner": chain.Programs(root / "fakes" / "claude.py"), "writer_environ": {"PATH": ""},
        "writer_command": str(root / "claude-not-run.exe"),
        "reviewer_runner": chain.Programs(root / "fakes" / "codex.py"), "reviewer_environ": {"PATH": ""},
        "reviewer_exe": str(root / "codex-not-run.exe"), "home": root / "home", "jarvis_repo": root / "jarvis",
        "clock": time.monotonic, "sleep": time.sleep}
    work_proc.datetime = mock.Mock(wraps=datetime, **{"now.return_value": datetime.fromtimestamp(now, timezone.utc)})
    work_proc.time = mock.Mock(wraps=time, **{"time.return_value": now})
    sys.exit(work_proc.main(sys.argv[1:], **work_proc._production(sys.argv[1:])))
"""

    def __init__(self, temp):
        self.temp, self.calls, self.reports, self.procs = temp, [], [], []

    def __call__(self, argv, *_a, **_k):
        assert argv[:4] == [sys.executable, "-I", "-c", job_sources.WORK_CODE], argv[:4]
        proc = subprocess.Popen([*argv[:3], self.AHEAD, str(self.temp), str(START_NOW), job_sources._TRUSTED_ROOT, *argv[4:]],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.calls.append(argv)
        self.procs.append(proc)
        return RealChild(proc)


class RealChild:
    def __init__(self, proc):
        self.proc = proc

    def alive(self):
        return self.proc.poll() is None

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(20)
        return True


class RealIntake(live.LiveIntake):
    """The plan children answer as ever, but with the hash of a real plan, whose approved run is in the real ledger;
    the child that lists the waiting runs is the real one."""

    def __init__(self, test):
        super().__init__(test.planned)
        self.test, self.lie = test, None  # lie: a waiting report that is not what the ledger says

    def __call__(self, argv, *a, **k):
        if argv[3] == job_sources.WORK_CODE:
            if self.lie is not None:
                Path(argv[argv.index("--report") + 1]).write_text(json.dumps(self.lie), encoding="utf-8")
                return OwnedChild()
            return self.test.real(argv)
        return super().__call__(argv, *a, **k)


class RealChildTest(live.LiveCase):
    """AC7ACCEPT4, the two halves together: the service of service_host.build and the real child of jarvis.work_proc."""

    card, texts, said_row, tap, store, answered, ended_as = (getattr(ResultTest, name) for name in (
        "card", "texts", "said_row", "tap", "store", "answered", "ended_as"))
    TURNS = 20  # of until()'s five seconds, for real processes on a busy machine; used up only when a test fails

    def setUp(self):
        super().setUp()
        self.folders["trial_passed"] = True  # VYSIZE1: only then a plan that is not small may run
        self.own, self.out = {}, self.temp / "outputs"
        for name in ("outputs", "projects", "jarvis", "scratch", "fakes"):
            (self.temp / name).mkdir()
        fakes = self.temp / "fakes"
        (fakes / "claude.py").write_text(chain.FAKE_CLAUDE, encoding="utf-8")
        (fakes / "codex.py").write_text(chain.FAKE_CODEX, encoding="utf-8")
        (fakes / "scenario.json").write_text(json.dumps({
            "files": {"adder.py": chain.GOOD, "tests/test_adder.py": chain.TEST}, "review": chain.PASS, "hang": False}), encoding="utf-8")
        self.usage = write_usage(self.temp, START_NOW)
        status = json.loads(self.usage[0].read_text(encoding="utf-8"))  # the quota week began on Thursday 22:00, 13 hours ago
        status["pace"]["window_start"] = "2027-01-14T19:00:00+00:00"
        self.usage[0].write_text(json.dumps(status), encoding="utf-8")
        self.real = self.work = RealRun(self.temp)
        self.addCleanup(self.end_children)
        self.patch(sys.modules[__name__], "until", lambda check: any(host.until(check) for _ in range(self.TURNS)))
        folder = self.temp / "projects" / "adder"
        self.brief = clarify.ProjectBrief(
            goal="add two numbers", users="me", platform="Windows", target_location=str(folder), definition_of_done="the sum is right",
            acceptance_examples=(clarify.AcceptanceExample("2 and 3 give 5", check="unit test"),
                                 clarify.AcceptanceExample("ekran okunaklı", check="aç ve bak", manual=True)),
            constraints="none", out_of_scope="a window", data_sensitivity="private", outgoing_or_money=False)
        self.plan = chain.Plan(
            goal=self.brief.goal, project_root=str(folder), slices=(chain.PlanSlice("S1", "the sum", chain.TARGETS, ("contract-1",)),),
            targets=chain.TARGETS, connector_classes=(), operation_classes=(),
            checks=(chain.PlanCheck("contract-1", ("python", "-m", "unittest", "tests.test_adder"), 60, 4096, ()),),
            budgets=chain.PlanBudget(worker_sessions=4, revisions_per_slice=2, failed_slices=1, wall_clock_seconds=7200, model_calls=9),
            child_count=1, expires_at=4102444800, new_dependencies=())

    def end_children(self):
        for proc in self.real.procs:
            RealChild(proc).close()

    def parts(self, intake, work):
        """LiveCase's, and the usage files as service_host's own runner is given them."""
        got = live.LiveCase.parts(intake, work)
        made = got["work"]
        return {**got, "work": lambda *a, **kw: made(*a, **{**kw, "usage": self.usage})}

    def planned(self, mode, facts):
        facts = {**facts, "plan_hash": self.plan.plan_hash}
        if mode in ("intake", "show"):
            facts["plan_size"] = "large"  # as the real intake says of every brief with an example he checks by hand
        if mode == "approve":
            self.approved(facts["run"])
        return facts

    def approved(self, run):
        """What the plan child leaves in the ledger once he has said yes to the plan."""
        db = Path(self.work.calls[0][self.work.calls[0].index("--db") + 1])
        db.parent.mkdir(parents=True, exist_ok=True)
        memory = SQLiteMemoryStore(db)
        core, plan, boot = AgentCore(ToolRegistry(), memory), self.plan, "boot-plan"
        core.create_project_run(run, plan, project_root=plan.project_root, jarvis_repo=False, size=chain.RunSize.LARGE,
                                boot_id=boot, at=NOW, brief_hash=clarify.brief_hash(self.brief))
        core.advance_project_run(run, chain.RunState.AWAITING_APPROVAL, boot_id=boot, at=NOW)
        core.approve_project_plan(run, plan.plan_hash, approver="operator", boot_id=boot, at=NOW, expires_at=NOW + timedelta(days=1))
        core.create_project_slice_tasks(core.start_session(plan.goal).id, run, at=NOW)

    def begun(self, go=True):
        self.kids = RealIntake(self)
        self.boot(intake=self.kids, work=self.work, own=self.own, output_folder=self.out)
        self.assertTrue(until(lambda: self.view().remaining_ids))
        item = self.view().remaining_ids[0]
        work_brief_store.write_brief(self.state, item, self.brief, clarify.brief_hash(self.brief))
        run = self.offered()
        if go:
            self.assertNotIsInstance(self.press("work_go", job_id=run), port.Refusal)
        return run

    def flag(self, name):
        return Path(self.work.calls[0][self.work.calls[0].index(name) + 1])

    def runs(self):
        return [call for call in self.work.calls if "run" in call]

    def ledger(self, run):
        memory = SQLiteMemoryStore(self.flag("--db"))
        return memory.latest_work_run(run), memory.work_events(run)

    def test_neg_the_finish_door_takes_no_slice_of_a_building_run(self):
        run = self.begun(go=False)
        before = self.ledger(run)
        self.assertEqual(before[0].state, chain.RunState.BUILDING)  # approved, and he has not pressed "Gerçekten çalıştır"
        self.kids.lie = {"end": "done", "runs": [{
            "run": run, "state": "integrating", "plan_hash": self.plan.plan_hash, "brief_hash": clarify.brief_hash(self.brief),
            "commit": "a" * 40, "plan_size": "large", "numbers": []}]}
        self.starts._results_read()
        self.assertTrue(until(lambda: job_sources.LIVE_WHY["not_waiting"] in self.ended_as()), self.texts())
        self.assertEqual((at_the_door(self.runs()), self.ledger(run)), ([True], before))
        self.assertFalse((self.temp / "projects" / "adder").exists())
        self.assertEqual(list(Path(self.folders["live_delivery_root"]).iterdir()), [])

    def test_neg_a_stop_of_an_earlier_job_holds_at_the_finish_door(self):
        run = self.begun()
        card, before = self.card(), self.ledger(run)
        FileStopMarkStore(self.flag("--state")).append(job_sources.run_job_prefix(run) + "0" * 16)
        self.tap(card)
        self.assertTrue(until(lambda: job_sources.LIVE_WHY["stopped"] in self.ended_as()), self.texts())
        self.assertEqual((at_the_door(self.runs()), self.ledger(run)), ([False, True], before))
        self.assertEqual(list(Path(self.folders["live_delivery_root"]).iterdir()), [])

    def test_an_accepted_run_is_delivered_once_through_the_door_after_a_restart(self):
        run = self.begun()
        self.card()
        self.host.stop(5.0)
        self.boot(intake=self.kids, work=self.work, own=self.own, output_folder=self.out, root=self.root)
        self.tap(self.card())
        self.said_row("teslim edildi")
        self.assertEqual((at_the_door(self.runs()), self.answered()), ([False, True], [False, True]))
        self.assertEqual(self.ledger(run)[0].state, chain.RunState.DONE)
        self.assertEqual(len(list(Path(self.folders["live_delivery_root"]).iterdir())), 1)

    def test_the_real_child_waits_takes_the_answers_and_delivers(self):
        run = self.begun()
        card, delivered = self.card(), Path(self.folders["live_delivery_root"])
        row = next(r for r in self.view().rows if r.card_id == card)
        self.assertIn("ekran okunaklı", row.text)
        self.assertNotIn("2 and 3 give 5", row.text)  # the tests answered that one
        self.assertEqual((list(delivered.iterdir()), list(self.out.iterdir()), self.answered()), ([], [], [False]))
        self.tap(card)
        done = self.said_row("teslim edildi")
        self.assertEqual(self.answered(), [False, True])
        folder, = delivered.iterdir()
        self.assertEqual((folder / work_deliver.RESULT / "adder.py").read_text(encoding="utf-8"), chain.GOOD)
        self.assertEqual([(c.kind, c.name) for c in done.chips], [("file", f"teslim-{run}.md")])
        self.assertEqual((self.out / f"teslim-{run}.md").read_bytes(), (folder / work_deliver.PAGE).read_bytes())
        self.assertNotIsInstance(self.press("output_get", entry_id=done.entry_id, index=0, job=host.OUTPUT_JOB), port.Refusal)


class KeptYesTests(live.LiveCase):
    """HOSTPACK3, CDX-V2RESTARTKEEP3 F5 and F6: the record of an approved run that did not start yet."""

    def waiting(self):
        self.boot()
        run = self.offered()
        self.file = self.state / "start_waits" / run[5:21]
        self.assertTrue(self.file.is_file())
        return run

    def lines(self, words):
        return [row.text for row in self.view().rows if words in row.text]

    def again(self):
        self.host.stop(5.0)
        self.boot(root=self.root, intake=live.LiveIntake(
            lambda mode, facts: {"end": "already_taken"} if mode in ("intake", "show") else facts))

    def test_neg_a_start_without_the_real_folders_keeps_the_yes(self):
        run = self.waiting()
        was, folders = self.file.read_bytes(), dict(self.folders)
        self.folders.update(dict.fromkeys(live.ROOTS, ""))
        self.again()
        self.assertIsNone(self.starts._live)
        self.press("remaining_start", item_id=run[5:21])
        self.nothing_runs()
        self.assertEqual(was, self.file.read_bytes())
        self.assertEqual([], self.lines("listeden düştü") + self.lines("onayının süresi doldu"))
        self.folders.update(folders)
        self.again()
        self.assertTrue(until(lambda: self.lines("listeden düştü")), [row.text for row in self.view().rows])
        self.assertTrue(until(lambda: run[5:] in (self.view().remaining_ids or ())))
        self.press("remaining_start", item_id=run[5:21])
        self.assertTrue(until(lambda: self.row(run) is not None and "go" in str(self.row(run))), self.row(run))
        self.click(run)
        self.assertTrue(until(self.runs))

    def test_neg_no_yes_is_on_the_disk_when_the_run_starts(self):
        seen, real = [], job_sources.WorkRuns.start

        def start(runs, run_id, *args, **more):
            seen.append((self.file.exists(), run_id[5:21] in self.starts._yes))
            return real(runs, run_id, *args, **more)
        with mock.patch.object(job_sources.WorkRuns, "start", start):  # the host takes the runner's start when it is built
            self.click(self.waiting())
            self.assertTrue(until(self.runs))
        self.assertEqual([(False, False)], seen)
        self.assertFalse(self.file.exists())

    def test_neg_a_yes_that_cannot_be_removed_starts_nothing(self):
        run = self.waiting()
        real = Path.unlink

        def unlink(path, *args, **more):
            if path == self.file:
                raise PermissionError("held")
            return real(path, *args, **more)
        with mock.patch.object(Path, "unlink", unlink):
            self.click(run)
            self.assertTrue(until(lambda: self.lines("başlatılamadı")), self.row(run))
        self.nothing_runs()
        self.assertTrue(self.file.is_file())

    def test_neg_a_yes_that_ran_out_right_before_the_start_is_refused(self):
        run = self.waiting()
        with mock.patch.dict(self.starts._facts[run], until=0):  # the queue's own look was a moment earlier
            self.assertEqual(job_sources.Refused("expired"), self.starts._may(run))
        self.assertTrue(self.file.is_file())
        self.assertIn(run[5:21], self.starts._yes)
        self.nothing_runs()

    def test_neg_a_start_that_raised_keeps_its_yes_used(self):
        for name, start, left in (("it may have begun", mock.Mock(side_effect=OSError("after the spawn")), False),
                                  ("it did not begin", lambda *_args: job_sources.Refused("spawn_failed"), True)):
            with self.subTest(name):
                with mock.patch.object(job_sources.WorkRuns, "start", start):
                    run = self.waiting()
                    self.click(run)
                    self.assertTrue(until(lambda: self.lines("başlatılamadı")), self.row(run))
                self.assertEqual(left, self.file.is_file())
                self.assertEqual(left, run[5:21] in self.starts._yes)
                self.host.stop(5.0)


if __name__ == "__main__":
    unittest.main()
