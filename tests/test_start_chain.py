"""AC7WIRE1: "Başlat" on a Kalanlar row without a brief, from the click to the plan card, on the service that
service_host.build builds. The children run their real code in this process, only the model's answers are given;
no test here writes a brief file."""
import json
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from jarvis import card_flow, clarify, contract_dialog, job_sources, start_dialog, work_intake
from jarvis.core import AgentCore
from jarvis.face import net_server, port, wire
from jarvis.memory import SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from tests import test_face_service_host as host  # not the name of its test class: the loader would run it here
from tests.test_face_net_server import TAIL
from tests.test_face_service_host import START_NOW, FakeConn, OwnedChild, WorkLaunch, known_usage, req, until
from tests.test_work_clarify_dialog import REST, ROUND1
from tests.test_work_plan import example
from tests.test_work_planner import FakePlanner, covering

NOW = datetime.fromtimestamp(START_NOW, timezone.utc)
PART1, PART2, CHANGE = "tarif saklamak, ben, Windows", "geri kalanlar", "platform yanlış"
OTHER = "bugün hava nasıl"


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

    def __call__(self, argv):
        code, rest = argv[3], argv[4:]
        if code == job_sources.DIALOG_CODE and rest[0] == "--text-of":
            self.texts.append(rest)
            if not self.text_gone:
                start_dialog.main(rest, now=lambda: NOW)
        elif code == job_sources.DIALOG_CODE:
            self.turns.append(json.loads(Path(rest[7]).read_text(encoding="utf-8"))["text"])
            if self.gate is not None:
                self.gate.wait(20)
            if self.model:
                start_dialog.main(rest, propose=self.propose, now=lambda: NOW)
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


if __name__ == "__main__":
    unittest.main()
