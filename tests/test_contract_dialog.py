"""AC7DIALOG1: the clarify dialog in a child process per turn (jarvis.contract_dialog), fake models only."""
import json
import os
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from jarvis import clarify, contract_dialog as cd, conversation, owned_process, start_dialog
from jarvis.memory import SQLiteMemoryStore
from jarvis.work_ledger import EventKind, RunState, advance_run
from tests.test_work_clarify_dialog import CONV, IDEA, REST, ROUND1, T0
from tests.test_work_plan import example

REPO = Path(__file__).resolve().parent.parent
BOOT = "0123456789abcdef"
CHILD = (f"import sys;sys.path.insert(0,{str(REPO)!r});"
         "from tests.test_contract_dialog import child_main;sys.exit(child_main(sys.argv[1:]))")
OWNED = owned_process.ownership_is_available()
PART1, REST_TEXT, CORRECTION, DIE = "tarif saklamak, ben, Windows", "geri kalanlar", "platform yanlış", "çök"
SAME_TURN = "Onay, özetten sonraki ayrı bir mesajla gelmeli; özeti okuyup \"evet\" yazın."
EXAMPLES = (clarify.AcceptanceExample("tarif ekle", "test_add", False),)
HASH = "a" * 64
WINDOWS_READBACK = """Anladığım kadarıyla:
- Amaç: tarif saklamak
- Kullanıcılar: ben
- Platform: Windows
- Hedef konum: {root}
- Bitti sayılması için: tarif eklenip aranabiliyor
  - Örnek: tarif ekle (test_add)
- Kısıtlar: yok
- Kapsam dışı: bulut
- Veri hassasiyeti: düşük
- Dışarıya gönderim veya para: Hayır
Doğruysa ayrı bir mesajla "evet" yazın; düzeltmek istediğiniz bir şey varsa onu yazın."""
OTHER_BRIEF = {  # no field reads as in the brief above
    "goal": "fatura takibi", "users": "muhasebe", "platform": "Linux", "target_location": "/srv/fatura",
    "definition_of_done": "fatura kesiliyor", "constraints": "çevrimdışı", "out_of_scope": "mobil",
    "data_sensitivity": "yüksek", "outgoing_or_money": True,
    "acceptance_examples": (clarify.AcceptanceExample("fatura kes", "test_invoice", False),)}


class Died(BaseException):
    """The child process is gone: nothing in main may catch it."""


def crash():
    raise Died


class Models:
    """Fake models that answer from the context alone, so a fresh child gives the same answers."""

    def __init__(self, root, die=crash):
        self.root, self.die, self.kinds = str(root), die, []

    def propose(self, kind, context):
        self.kinds.append(kind)
        if kind == "questions":
            return ROUND1 if context["round"] == 1 else [
                {"slot": slot, "text": f"{slot}?"} for slot in context["empty"]]
        if context["text"] == DIE:
            self.die()
        return {
            PART1: {"goal": "tarif saklamak", "users": "ben", "platform": "Windows",
                    "target_location": self.root},
            REST_TEXT: REST, CORRECTION: {"platform": "Linux"}, "Linux": {"platform": "Linux"},
        }.get(context["text"])

    def plan(self, context):
        self.kinds.append("plan")
        plan = example()
        # contract-1 is the one acceptance example of the brief: a plan without its check is refused
        plan["checks"].append({**plan["checks"][0], "check_id": "contract-1"})
        plan["slices"][0]["check_ids"].append("contract-1")
        return json.dumps({**plan, "project_root": self.root, "connector_classes": [],
                           "operation_classes": []})


def run_main(argv, **parts):
    """The entry as the child process calls it: with the opener of the real child."""
    return cd.main(argv, open_core=start_dialog.open_core, **parts)


def child_main(argv):
    """The real test child: main with the fake models; "çök" ends the process in the middle of a turn."""
    models = Models(argv[0], die=lambda: os._exit(9))
    return run_main(argv[1:], propose=models.propose, plan_model=models.plan, now=lambda: T0)


class Proc:
    def __init__(self, alive=False):
        self._alive, self.closed = alive, 0

    def alive(self):
        return self._alive

    def close(self):
        self.closed += 1


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db, self.work = self.dir / "x.db", self.dir / "work"
        self.work.mkdir()
        self.memory = SQLiteMemoryStore(self.db)
        self.models = Models(self.dir / "proj")
        self.number, self.argvs, self.proc, self.lose = 0, [], Proc(), False
        self.dialog = self.make()

    def make(self, **changes):
        kw = {"launch": self.launch, "sleep": lambda _s: None, **changes}
        args = [kw.pop(k, v) for k, v in (("db", self.db), ("work_dir", self.work), ("boot_id", BOOT),
                                         ("command", ["child"]))]
        return cd.ContractDialog(*args, **kw)

    def launch(self, argv):
        """The child in this process; with lose set it dies after the turn, before its report."""
        self.argvs.append(argv)
        try:
            run_main(argv[1:], propose=self.models.propose, plan_model=self.models.plan, now=lambda: T0)
        except Died:
            pass
        if self.lose:
            Path(argv[-1]).unlink()
        return self.proc

    def say(self, text, *, turn=None, show=True):
        """One turn. With show the window displays a read-back and says so; without it the display fails."""
        if turn is None:
            self.number += 1
            turn = self.number
        got = self.dialog.turn(CONV, text, turn)
        self.assertEqual(list(self.work.iterdir()), [], "the private folder of the turn stays behind")
        if show and type(got) is cd.Answer and got.brief_hash is not None:
            self.assertIs(self.dialog.shown(CONV, got.brief_hash), True)
        return got

    def lost(self, text):
        self.lose = True
        self.assertEqual(self.say(text).code, "child_failed")
        self.lose = False

    def states(self):
        return [run.state for run in self.memory.work_runs_open()]

    def to_readback(self):
        for text in (IDEA, "evet", PART1):
            got = self.say(text)
            self.assertEqual((got.examples, got.brief_hash), ((), None))
        return self.say(REST_TEXT)


class DialogTests(Case):
    def test_yes_in_the_same_turn_is_refused(self):
        shown = self.to_readback()
        got = self.say("evet", turn=self.number)
        self.assertEqual(got, cd.Answer(SAME_TURN, shown.examples, shown.brief_hash))
        self.assertEqual(self.states(), [RunState.CLARIFYING])
        self.assertNotIn("plan", self.models.kinds)

    def test_changed_brief_needs_a_new_yes(self):
        old = self.to_readback()
        asked = self.say(CORRECTION)
        self.assertEqual(asked, cd.Answer("Birkaç sorum daha var:\n1. platform?"))
        self.say("evet")  # answers nothing: the old read-back is gone
        self.assertEqual(self.states(), [RunState.CLARIFYING])
        new = self.say("Linux")
        self.assertIn("Linux", new.reply)
        self.assertNotEqual(new.brief_hash, old.brief_hash)
        self.assertEqual(self.say("evet", turn=self.number).reply, SAME_TURN)
        self.assertNotIn("plan", self.models.kinds)
        self.assertIn("inşa aşamasına geçti", self.say("evet").reply)
        self.assertEqual(self.states(), [RunState.BUILDING])

    def test_ordinary_chat_is_left_alone(self):
        for text in ("Bugün hava nasıl?", "evet", "iptal"):
            with self.subTest(text):
                self.assertEqual(self.say(text), cd.Answer(None))
        self.assertEqual((self.states(), self.models.kinds, self.dialog._kept), ([], [], {}))

    def test_confirmed_small_brief_reaches_building(self):
        shown = self.to_readback()
        self.assertTrue(shown.reply.startswith("Anladığım kadarıyla:"))
        self.assertEqual(shown.examples, EXAMPLES)
        self.assertRegex(shown.brief_hash, "^[0-9a-f]{64}$")
        self.assertEqual(self.say("evet"), cd.Answer(
            "Plan hazır (küçük); onaylanan özete bağlı olarak inşa aşamasına geçti."))
        self.assertEqual(self.states(), [RunState.BUILDING])
        self.assertEqual(self.dialog._kept, {})

    def test_an_unseen_readback_is_never_approved(self):
        for text in (IDEA, "evet", PART1):
            self.say(text)
        self.lost(REST_TEXT)  # the read-back is saved, but nobody saw it
        shown = self.say("evet")
        self.assertTrue(shown.reply.startswith("Anladığım kadarıyla:"))
        self.assertEqual(shown.examples, EXAMPLES)
        self.assertEqual(self.say("evet", turn=self.number).reply, SAME_TURN)
        self.assertEqual(self.states(), [RunState.CLARIFYING])
        self.say("evet")
        self.assertEqual(self.states(), [RunState.BUILDING])

    def test_a_changed_readback_lost_in_a_crash_is_shown_first(self):
        old = self.to_readback()
        self.say(CORRECTION)
        self.dialog._kept[CONV] = None, old.brief_hash  # the last one shown is the old brief
        self.lost("Linux")
        shown = self.say("evet")
        self.assertIn("Linux", shown.reply)
        self.assertEqual(self.states(), [RunState.CLARIFYING])

    def test_an_unseen_readback_can_be_cancelled(self):
        for text in (IDEA, "evet", PART1):
            self.say(text)
        self.lost(REST_TEXT)
        self.assertEqual(self.say("iptal"), cd.Answer("Peki, projeyi iptal ettim."))
        self.assertEqual(self.states(), [])

    def test_a_crash_keeps_the_idea_and_never_starts_two_runs(self):
        self.assertEqual(self.say(IDEA), cd.Answer(clarify.CONFIRM_PROMPT))
        self.lost("evet")  # the run is saved, its questions are lost
        self.assertEqual(self.dialog._kept, {CONV: (IDEA, None)})
        self.models.kinds.clear()
        self.assertTrue(self.say(PART1).reply.startswith("Birkaç sorum daha var:"))
        self.assertEqual(self.models.kinds, ["answers", "questions"])  # the kept idea is not told again as an answer
        self.assertEqual(self.states(), [RunState.CLARIFYING])
        self.assertEqual(self.dialog._kept, {})

    def test_an_idea_can_be_declined(self):
        self.say(IDEA)
        self.assertEqual(self.say("hayır"), cd.Answer("Peki, projeyi başlatmıyorum."))
        self.assertEqual(self.say("evet"), cd.Answer(None))
        self.assertEqual(self.states(), [])

    def test_a_failed_plan_is_no_readback(self):
        self.to_readback()
        with mock.patch.object(self.models, "plan", lambda _context: "{}"):
            got = self.say("evet")
        self.assertTrue(got.reply.startswith("Geçerli bir proje planı oluşturulamadı."))
        self.assertEqual((got.examples, got.brief_hash), ((), None))
        self.assertEqual(self.states(), [RunState.NEEDS_INPUT])
        self.assertEqual(self.say("evet"), cd.Answer(None))

    @unittest.skipUnless(OWNED, "needs an owned child process")
    def test_child_crash_keeps_the_brief(self):
        self.dialog = cd.ContractDialog(
            self.db, self.work, BOOT, [sys.executable, "-I", "-c", CHILD, self.models.root])
        shown = self.to_readback()
        self.assertEqual(shown.examples, EXAMPLES)
        self.assertEqual(self.say(DIE).code, "child_failed")  # a real process dies in the middle of a turn
        self.assertEqual(self.states(), [RunState.CLARIFYING])
        self.assertEqual(self.say("evet"), cd.Answer(
            "Plan hazır (küçük); onaylanan özete bağlı olarak inşa aşamasına geçti."))
        self.assertEqual(self.states(), [RunState.BUILDING])


class ShownTests(Case):
    """PK2DIALOG1: a "evet" counts only for the brief that was really shown."""

    def other_writer(self, platform="Linux", **fields):
        """A second process saves another read-back of the same run, in the same second."""
        run, = self.memory.work_runs_open()
        saved = [json.loads(e.payload_json) for e in self.memory.work_events(run.run_id)]
        state = clarify.state_from_dict([p for p in saved if "clarify" in p][-1]["clarify"])
        brief = replace(state.brief, platform=platform, **fields)
        hash_ = clarify.brief_hash(brief)
        state = replace(state, brief=brief, readback=clarify.ReadBack(hash_, state.readback.shown_turn))
        self.memory.append_work_run(run, event_kind=EventKind.RUN_STATE, event_payload={
            "conversation_id": CONV, "clarify": clarify.state_to_dict(state), "from": run.state.value,
            "to": run.state.value, "boot_id": BOOT}, prior=run)
        return hash_

    def clarify_turn(self, *, before=lambda: None, after=lambda: None):
        """The core's turn with another writer right before or right after it."""
        from jarvis.core import AgentCore
        real = AgentCore.clarify_turn

        def turn(core, *args, **kw):
            before()
            reply = real(core, *args, **kw)
            after()
            return reply

        return mock.patch.object(AgentCore, "clarify_turn", turn)

    def not_approved(self):
        self.assertEqual(self.states(), [RunState.CLARIFYING])
        self.assertNotIn("plan", self.models.kinds)

    def test_yes_refused_when_brief_changed_between(self):
        self.to_readback()
        with self.clarify_turn(before=self.other_writer):
            got = self.say("evet")
        self.assertIsInstance(got, cd.Refusal)
        self.assertEqual(got.code, "failed")
        self.not_approved()
        got = self.say("evet")  # the other brief was never shown: it is shown first
        self.assertIn("Linux", got.reply)
        self.not_approved()
        self.assertIn("inşa aşamasına geçti", self.say("evet").reply)

    def test_a_correction_is_refused_when_brief_changed_between(self):
        self.to_readback()
        with self.clarify_turn(before=self.other_writer):
            self.assertEqual(self.say(CORRECTION).code, "failed")
        self.assertIn("Linux", self.say("evet").reply)  # the other writer's brief is not overwritten
        self.not_approved()

    def between_reads(self, write, *, after=False):
        """Another writer right before (or right after) the turn's event read; the run is already read."""
        real, left = SQLiteMemoryStore.work_events, [write]

        def events(memory, run_id):
            if after:
                got = real(memory, run_id)
            if left:
                left.pop()()
            return got if after else real(memory, run_id)

        self.addCleanup(lambda: self.assertEqual(left, [], "the other writer never ran"))
        return mock.patch.object(SQLiteMemoryStore, "work_events", events)

    def mover(self, to):
        """The main window's process moves the run, as its cancel, pause or interrupt does."""
        run, = self.memory.work_runs_open()
        moved = advance_run(run, to, at=T0)
        kind = EventKind.INTERRUPTED if to is RunState.INTERRUPTED else EventKind.RUN_STATE
        return lambda: self.memory.append_work_run(moved, event_kind=kind, event_payload={
            "from": run.state.value, "to": to.value, "boot_id": BOOT}, prior=run)

    def moved_between(self, to, text, *, unseen=False, after=False):
        self.setUp()  # a ledger of its own
        self.to_readback()
        if unseen:
            self.dialog._kept.clear()
        run, = self.memory.work_runs_open()
        self.models.kinds.clear()
        with self.between_reads(self.mover(to), after=after):
            got = self.say(text)
        self.assertEqual(getattr(got, "code", got), "failed")
        self.assertIs(self.memory.latest_work_run(run.run_id).state, to)
        last = json.loads(self.memory.work_events(run.run_id)[-1].payload_json)
        self.assertEqual(last["to"], to.value)  # the other writer's event is the last one
        self.assertEqual(self.models.kinds, [])  # and no model was asked for a lost turn
        self.assertEqual(self.say(text), cd.Answer(None))  # the next message is ordinary chat
        self.assertIs(self.memory.latest_work_run(run.run_id).state, to)

    def test_a_move_between_the_two_reads_is_kept(self):
        for to in (RunState.CANCELLED, RunState.PAUSED, RunState.INTERRUPTED, RunState.FAILED):
            for text in ("evet", CORRECTION, "selam", "iptal"):
                with self.subTest(to=to.value, text=text):
                    self.moved_between(to, text)

    def test_a_move_between_the_two_reads_is_kept_for_an_unseen_readback(self):
        for to in (RunState.CANCELLED, RunState.PAUSED, RunState.INTERRUPTED):
            with self.subTest(to=to.value):
                self.moved_between(to, "evet", unseen=True)

    def test_a_move_right_after_the_event_read_is_kept(self):
        for to in (RunState.CANCELLED, RunState.PAUSED, RunState.INTERRUPTED):
            with self.subTest(to=to.value):
                self.moved_between(to, "evet", after=True)

    def test_a_brief_changed_between_the_two_reads_is_shown_first(self):
        self.to_readback()
        with self.between_reads(self.other_writer):  # the run itself did not move: the turn goes on
            got = self.say("evet")
        self.assertIn("Linux", got.reply)
        self.not_approved()

    def test_reply_and_hash_from_one_read(self):
        for text in (IDEA, "evet", PART1):
            self.say(text)
        others = []
        with self.clarify_turn(after=lambda: others.append(self.other_writer())):
            got = self.say(REST_TEXT)
        self.assertIn("Windows", got.reply)
        self.assertNotEqual([got.brief_hash], others)
        got = self.say("evet")
        self.assertEqual([got.brief_hash], others)
        self.assertIn("Linux", got.reply)
        self.not_approved()

    def test_brief_hash_equals_windows_hash(self):
        for text in (IDEA, "evet", PART1):
            self.say(text)
        hashes, briefs = [], []

        def after():
            run, = self.memory.work_runs_open()
            saved = [json.loads(e.payload_json) for e in self.memory.work_events(run.run_id)]
            brief = clarify.state_from_dict([p for p in saved if "clarify" in p][-1]["clarify"]).brief
            self.assertIn("Windows", brief.platform)
            briefs.append(brief)
            hashes.extend((clarify.brief_hash(brief), self.other_writer(**OTHER_BRIEF)))

        with self.clarify_turn(after=after):
            got = self.say(REST_TEXT)
        self.assertIn("Windows", got.reply)
        self.assertEqual(set(OTHER_BRIEF), {*clarify.SLOTS, "acceptance_examples"})
        for theirs in (*(v for v in OTHER_BRIEF.values() if isinstance(v, str)), "fatura kes", "test_invoice", "Evet"):
            self.assertNotIn(theirs, got.reply)
        self.assertEqual(got.reply, WINDOWS_READBACK.replace("{root}", str(self.models.root)))
        self.assertEqual(got.reply, clarify.render_readback(briefs[0]))  # the brief of the hash below
        self.assertEqual(got.examples, briefs[0].acceptance_examples)
        self.assertEqual(got.brief_hash, hashes[0])
        self.assertNotEqual(*hashes)

    def test_failed_display_is_not_shown(self):
        for text in (IDEA, "evet", PART1):
            self.say(text)
        first = self.say(REST_TEXT, show=False)
        for _ in range(2):  # however often it fails, a "evet" only brings the read-back again
            got = self.say("evet", show=False)
            self.assertEqual((got.reply, got.brief_hash), (first.reply, first.brief_hash))
            self.not_approved()
        self.assertIs(self.dialog.shown(CONV, got.brief_hash), True)
        self.say("evet")
        self.assertEqual(self.states(), [RunState.BUILDING])

    def test_a_readback_once_shown_stays_shown(self):
        shown = self.to_readback()
        self.assertEqual(self.say("evet", turn=self.number, show=False).brief_hash, shown.brief_hash)
        self.say("evet")
        self.assertEqual(self.states(), [RunState.BUILDING])

    def test_shown_takes_only_the_last_readback(self):
        old = self.to_readback()
        for conversation_id, hash_ in ((CONV, HASH), ("another", old.brief_hash)):
            self.assertEqual(self.dialog.shown(conversation_id, hash_).code, "not_offered")
        self.say(CORRECTION)  # the read-back is gone
        self.assertEqual(self.dialog.shown(CONV, old.brief_hash).code, "not_offered")
        self.assertEqual(self.dialog._kept, {})

    def test_shown_refuses_odd_input(self):
        hash_ = self.to_readback().brief_hash
        kept = dict(self.dialog._kept)
        deep = []
        for _ in range(3000):
            deep = [deep]
        for odd in (None, b"x", 7, True, [], {}, deep, "", " \n", "\ud800", "c" * (cd.ID_CAP + 1)):
            with self.subTest(type(odd).__name__):
                self.assertEqual(self.dialog.shown(odd, hash_).code, "bad_request")
        for odd in (None, b"x", 7, [], deep, "", hash_[1:], hash_ + "\n", hash_.upper(), "٠" * 64):
            with self.subTest(type(odd).__name__):
                self.assertEqual(self.dialog.shown(CONV, odd).code, "bad_request")
        self.assertEqual(self.dialog._kept, kept)

    def test_shown_during_a_turn_is_busy(self):
        hash_ = self.to_readback().brief_hash
        inner = []

        def launch(argv):
            inner.append(self.dialog.shown(CONV, hash_))
            return self.launch(argv)

        self.dialog._launch = launch
        self.say("selam", show=False)
        self.assertEqual(inner, [cd.Refusal("busy", "another turn is running")])
        self.assertIsInstance(self.dialog.shown("another", hash_), cd.Refusal)
        self.assertIsInstance(self.say("selam"), cd.Answer)  # shown gave its lock back

    def report(self, raw):
        dialog = self.make(launch=lambda argv: Path(argv[-1]).write_bytes(raw) and Proc())
        return dialog.turn(CONV, "evet", 1)

    def test_empty_reply_refused(self):
        body = {"end": "answered", "examples": [{"text": "t", "check": "c", "manual": False}], "brief_hash": HASH}
        for reply in ("", "  \n", "\u2003"):
            with self.subTest(repr(reply)):
                got = self.report(json.dumps({**body, "reply": reply}).encode())
                self.assertIsInstance(got, cd.Refusal)
                self.assertEqual(got.code, "bad_report")

    def test_duplicate_key_refused(self):
        report = (b'{"end": "answered", "reply": "r", "brief_hash": "' + HASH.encode()
                  + b'", "examples": [{"text": "t", "check": "c", "manual": false}]}')
        self.assertIsInstance(self.report(report), cd.Answer)
        for name, old, new in (("top", b'"reply": "r"', b'"reply": "x", "reply": "r"'),
                               ("same value", b'"reply": "r"', b'"reply": "r", "reply": "r"'),
                               ("escaped", b'"reply": "r"', b'"repl\\u0079": "x", "reply": "r"'),
                               ("nested", b'"text": "t"', b'"text": "x", "text": "t"')):
            with self.subTest(name):
                got = self.report(report.replace(old, new))
                self.assertIsInstance(got, cd.Refusal)
                self.assertEqual(got.code, "bad_report")
        ask, out = self.dir / "request.json", self.dir / "report.json"
        good = json.dumps({"conversation_id": CONV, "text": "selam", "turn": 1, "boot_id": BOOT,
                           "pending": None, "seen": None})
        for raw, end in ((good, "answered"), (good.replace('"turn": 1', '"turn": 2, "turn": 1'), "bad_request")):
            ask.write_text(raw, "ascii")
            run_main(["--db", str(self.db), "--request", str(ask), "--report", str(out)],
                    propose=self.models.propose, plan_model=self.models.plan, now=lambda: T0)
            self.assertEqual(json.loads(out.read_bytes())["end"], end)
            out.unlink()


class ParentTests(Case):
    def refused(self, code, dialog=None, *, conversation_id=CONV, text="evet", turn=1):
        got = (dialog or self.dialog).turn(conversation_id, text, turn)
        self.assertIsInstance(got, cd.Refusal)
        self.assertEqual(got.code, code)

    def test_bad_input_starts_nothing(self):
        deep = []
        for _ in range(3000):
            deep = [deep]
        odd = (None, b"x", 7, [], deep, "", "  \n", "\ud800")
        cases = [{"conversation_id": v} for v in (*odd, "c" * (cd.ID_CAP + 1))]
        cases += [{"text": v} for v in (*odd, "x" * (cd.TEXT_CAP + 1))]
        cases += [{"turn": v} for v in (None, "1", 1.0, True, 0, -1, cd.TURN_CAP + 1, 10**5000, float("nan"))]
        for case in cases:
            with self.subTest(repr(next(iter(case))), value=type(next(iter(case.values())))):
                self.refused("bad_request", **case)
        for boot in (None, 7, "", BOOT[1:], BOOT + "\n", BOOT.upper(), "٠" * 16):
            with self.subTest(boot=boot):
                self.refused("bad_request", self.make(boot_id=boot))
        for command in (None, "python", [], {"a"}):
            with self.subTest(command=command):
                self.refused("bad_command", self.make(command=command))
        for timeout in (None, "5", True, 0, -1, float("nan"), float("inf"), cd.MAX_TIMEOUT_S + 1, 10**400):
            with self.subTest(timeout=str(timeout)[:9]):
                self.refused("bad_timeout", self.make(timeout_s=timeout))
        for folder in (None, 7, "a\x00b", self.dir / "missing"):
            with self.subTest(folder=folder):
                self.refused("no_work_dir", self.make(work_dir=folder))
        self.assertEqual(self.argvs, [])

    def test_the_bounds_themselves_are_allowed(self):
        self.assertEqual(cd.TEXT_CAP, conversation.TURN_MAX_CHARS)
        dialog = self.make(timeout_s=cd.MAX_TIMEOUT_S)
        for text in ("ş" * cd.TEXT_CAP, "\U0001f600" * cd.TEXT_CAP, "a\x00b"):
            self.assertEqual(dialog.turn("c" * cd.ID_CAP, text, cd.TURN_CAP), cd.Answer(None))

    def test_an_odd_db_value_is_refused(self):
        for db, code in ((None, "spawn_failed"), (7, "spawn_failed"), ("a\x00b", "child_failed"),
                         (self.dir / "missing.db", "no_db")):
            with self.subTest(db=db):
                self.refused(code, self.make(db=db))
                self.assertEqual(list(self.work.iterdir()), [])

    def test_the_text_never_reaches_the_command_line(self):
        self.say(IDEA)
        self.assertEqual((len(self.argvs), len(self.argvs[0])), (1, 7))
        self.assertEqual(self.argvs[0][1::2], ["--db", "--request", "--report"])
        self.assertNotIn(IDEA, " ".join(self.argvs[0]))
        self.assertNotIn(CONV, " ".join(self.argvs[0]))

    def test_a_second_turn_at_the_same_time_is_busy(self):
        inner = []

        def launch(argv):
            if threading.current_thread() is threading.main_thread():
                thread = threading.Thread(target=lambda: inner.append(dialog.turn(CONV, "evet", 2)))
                thread.start()
                thread.join()
            return self.launch(argv)

        dialog = self.make(launch=launch)
        self.assertEqual(dialog.turn(CONV, IDEA, 1), cd.Answer(clarify.CONFIRM_PROMPT))
        self.assertEqual(inner, [cd.Refusal("busy", "another turn is running")])
        self.assertEqual(len(self.argvs), 1)
        self.assertEqual(dialog.turn(CONV, "hayır", 3), cd.Answer("Peki, projeyi başlatmıyorum."))

    def test_a_failed_start_is_refused_without_its_text(self):
        def launch(_argv):
            raise owned_process.ProcessOwnershipError("C:/secret")

        got = self.make(launch=launch).turn(CONV, "evet", 1)
        self.assertEqual(got, cd.Refusal("spawn_failed", "ProcessOwnershipError"))
        self.assertEqual(list(self.work.iterdir()), [])

    def test_a_late_child_is_stopped(self):
        ticks = iter((0.0, 1.0, 5.0))
        proc, slept = Proc(alive=True), []
        dialog = self.make(launch=lambda _argv: proc, timeout_s=5, clock=lambda: next(ticks), sleep=slept.append)
        self.refused("timeout", dialog)
        self.assertEqual((proc.closed, len(slept)), (1, 1))
        self.assertEqual(list(self.work.iterdir()), [])

    def test_a_late_child_that_reported_still_counts(self):
        ticks = iter((0.0, 5.0))
        self.proc = Proc(alive=True)
        dialog = self.make(timeout_s=5, clock=lambda: next(ticks))
        self.assertEqual(dialog.turn(CONV, IDEA, 1), cd.Answer(clarify.CONFIRM_PROMPT))
        self.assertEqual(self.proc.closed, 1)

    def test_a_late_child_keeps_the_end_it_reported(self):
        for end in ("failed", "no_model", "no_db", "bad_request", "bad_report"):
            def launch(argv, end=end):
                Path(argv[-1]).write_text(json.dumps(
                    {"end": end, "reply": None, "examples": [], "brief_hash": None}), "ascii")
                return Proc(alive=True)

            ticks = iter((0.0, 5.0))
            with self.subTest(end):  # "bad_report" is no end a child may write, so it is malformed
                self.refused(end, self.make(launch=launch, timeout_s=5, clock=lambda t=ticks: next(t)))

    def test_the_child_is_closed_and_the_folder_removed_on_any_error(self):
        for error in (OSError("C:/secret"), KeyboardInterrupt()):
            proc = Proc()
            proc.alive = mock.Mock(side_effect=error)
            dialog = self.make(launch=lambda _argv, proc=proc: proc)
            with self.subTest(type(error).__name__):
                if isinstance(error, Exception):
                    self.assertEqual(dialog.turn(CONV, "evet", 1), cd.Refusal("failed", "OSError"))
                else:
                    self.assertRaises(KeyboardInterrupt, dialog.turn, CONV, "evet", 1)
                self.assertEqual((proc.closed, list(self.work.iterdir())), (1, []))
                self.refused("child_failed", self.make(launch=lambda _argv: Proc()))

    def test_a_held_folder_is_tried_again_but_not_for_ever(self):
        real, slept = cd.shutil.rmtree, []
        dialog = self.make(sleep=slept.append)
        with mock.patch.object(cd.shutil, "rmtree") as rmtree:
            rmtree.side_effect = lambda *a, **k: real(*a, **k) if len(slept) == 2 else None
            self.assertEqual(dialog.turn(CONV, "selam", 1), cd.Answer(None))
            self.assertEqual((len(slept), list(self.work.iterdir())), (2, []))
            rmtree.side_effect = None
            self.assertEqual(dialog.turn(CONV, "selam", 2), cd.Answer(None))
            self.assertEqual(len(slept), 42)
            self.assertEqual(len(list(self.work.iterdir())), 1)
            dialog.turn(CONV, "selam", 3)  # still held: the older one costs one try, not forty
            self.assertEqual((len(slept), len(list(self.work.iterdir()))), (83, 2))
        self.assertEqual(dialog.turn(CONV, "selam", 4), cd.Answer(None))
        self.assertEqual((len(slept), list(self.work.iterdir()), dialog._left), (83, [], []))

    def test_a_malformed_report_is_refused(self):
        shown = [{"text": "t", "check": "c", "manual": False}]
        good = {"end": "answered", "reply": "r", "examples": shown, "brief_hash": HASH}
        body = []
        dialog = self.make(launch=lambda argv: Path(argv[-1]).write_bytes(body[0]) and Proc())
        body.append(json.dumps(good).encode())
        self.assertEqual(dialog.turn(CONV, "evet", 1),
                         cd.Answer("r", (clarify.AcceptanceExample("t", "c", False),), HASH))
        for name, raw in {
            "not json": b"{", "not utf-8": b"\xff", "deep": b"[" * 100_000, "list": b"[]",
            "too long": json.dumps(good).encode() + b" " * cd.REPORT_CAP,
            **{f"{i}": json.dumps({**good, **change}).encode() for i, change in enumerate((
                {"more": 1}, {"end": "done"}, {"end": []}, {"reply": 7}, {"reply": None}, {"brief_hash": 7},
                {"brief_hash": "A" * 64}, {"brief_hash": HASH + "\n"}, {"brief_hash": None}, {"examples": []},
                {"examples": None}, {"examples": [{"text": 7}]}, {"examples": shown * 21}))},
        }.items():
            body[0] = raw
            with self.subTest(name):
                self.refused("bad_report", dialog)


class ChildTests(Case):
    def setUp(self):
        super().setUp()
        self.ask, self.out = self.dir / "request.json", self.dir / "report.json"
        self.good = {"conversation_id": CONV, "text": "selam", "turn": 1, "boot_id": BOOT,
                     "pending": None, "seen": None}

    def argv(self, **changes):
        paths = {"--db": self.db, "--request": self.ask, "--report": self.out, **changes}
        return [str(part) for pair in paths.items() for part in pair]

    def end(self, request=None, *, argv=None, propose=lambda *_: None, plan_model=lambda _c: None):
        raw = request if type(request) is bytes else json.dumps(request or self.good).encode()
        self.ask.write_bytes(raw)
        code = run_main(argv or self.argv(), propose=propose, plan_model=plan_model, now=lambda: T0)
        end = json.loads(self.out.read_bytes())["end"]
        self.assertEqual(code, 0 if end == "answered" else 1)
        self.out.unlink()
        return end

    def test_neg_the_report_of_success_is_written_after_keep(self):
        self.ask.write_bytes(json.dumps(self.good).encode())
        calls = []

        def keep(request, at):
            calls.append((request, at, self.out.exists()))
        def full(request, at):
            raise OSError("disk full")
        for step, code, end in ((keep, 0, "answered"), (full, 1, "failed")):
            with self.subTest(end=end):
                self.assertEqual(run_main(self.argv(), propose=lambda *_: None, plan_model=lambda _c: None,
                                          now=lambda: T0, keep=step), code)
                self.assertEqual(json.loads(self.out.read_bytes())["end"], end)
                self.out.unlink()
        self.assertEqual(calls, [(self.good, T0, False)])

    def test_odd_argv_writes_nothing(self):
        self.ask.write_bytes(json.dumps(self.good).encode())
        good, link = self.argv(), str(self.dir / "." / "sub" / ".." / "x.db")
        before = sorted(p.name for p in self.dir.iterdir()), self.db.read_bytes()
        for argv in (None, "x", tuple(good), [], good[:4], good + ["--more", "1"], good + ["1"],
                     good + good[:2], [*good[:5], 7],
                     ["--dbs", *good[1:]], [*good[:4], "--db", good[5]],
                     self.argv(**{"--db": ""}), self.argv(**{"--db": "a\x00b"}),
                     self.argv(**{"--report": self.dir / "report.txt"}),
                     self.argv(**{"--request": self.out}), self.argv(**{"--db": self.out}),
                     self.argv(**{"--request": link}),
                     *(self.argv(**{"--report": v}) for v in (
                         r"\\localhost\share.json", "//localhost/share.json",
                         r"\\?\UNC\localhost\share.json"))):
            with self.subTest(argv=argv):
                self.assertEqual(run_main(argv, propose=lambda *_: None, plan_model=lambda _c: None), 2)
        self.assertEqual((sorted(p.name for p in self.dir.iterdir()), self.db.read_bytes()), before)

    def test_a_bad_request_is_refused(self):
        self.assertEqual(self.end(), "answered")
        self.assertEqual(self.end({**self.good, "pending": IDEA, "seen": HASH}), "answered")
        bad = [{"more": 1}, {"text": ""}, {"turn": True}, {"boot_id": "x"}, {"conversation_id": None}]
        bad += [{"pending": v} for v in ("", 7, "x" * (cd.TEXT_CAP + 1))]
        bad += [{"seen": v} for v in ("", 7, HASH[1:], HASH + "\n")]
        for request in (b"[]", b"{", b"\xff", json.dumps(self.good).encode() + b" " * cd.REQUEST_CAP,
                        *({**self.good, **change} for change in bad)):
            with self.subTest(str(request)[:80]):
                self.assertEqual(self.end(request), "bad_request")
        self.ask.unlink()
        self.assertEqual(run_main(self.argv(), propose=print, plan_model=print), 1)
        self.assertEqual(json.loads(self.out.read_bytes())["end"], "bad_request")

    def test_a_missing_model_ends_before_the_ledger_opens(self):
        with mock.patch("jarvis.memory.SQLiteMemoryStore", side_effect=AssertionError):
            self.assertEqual(self.end(propose=None), "no_model")
            self.assertEqual(self.end(plan_model=None), "no_model")

    def test_no_ledger_is_ever_created(self):
        empty = self.dir / "empty.db"
        empty.touch()
        for db in (self.dir / "missing.db", empty, self.dir):
            with self.subTest(db.name):
                self.assertEqual(self.end(argv=self.argv(**{"--db": db})), "no_db")
        self.assertFalse((self.dir / "missing.db").exists())
        self.assertEqual(empty.stat().st_size, 0)

    def test_the_report_never_replaces_the_ledger(self):
        (self.dir / "sub").mkdir()
        for name in ("report.json.tmp", "REPORT.JSON.TMP", "./report.json.tmp", "sub/../report.json.tmp",
                     "report.tmp"):
            for asked in (True, False):
                with self.subTest(name, asked=asked):
                    db = self.dir / Path(name).name
                    SQLiteMemoryStore(db)
                    before = db.read_bytes()
                    self.ask.unlink(missing_ok=True)
                    if asked:
                        self.ask.write_bytes(json.dumps(self.good).encode())
                    argv = self.argv(**{"--db": f"{self.dir}/{name}"})
                    self.assertEqual(run_main(argv, propose=print, plan_model=print), 0 if asked else 1)
                    self.assertEqual(json.loads(self.out.read_bytes())["end"], "answered" if asked else "bad_request")
                    self.assertEqual(db.read_bytes(), before)
                    self.assertEqual(list(self.dir.glob("report-*")), [])
                    self.out.unlink()
                    db.unlink()

    def aliases(self, path):
        """Other names of one file, which the comparison of the paths may take for a second file."""
        hard = self.dir / "hard.json"
        if path.exists():
            os.link(path, hard)
        names = {"hard link": str(hard)}
        if os.name == "nt":
            plain = str(path.resolve())
            names |= {"prefix": "\\\\?\\" + plain, "device": "\\\\.\\" + plain,
                      "slashes": "//?/" + plain.replace("\\", "/"), "prefix, case": "\\\\?\\" + plain.upper()[:-4] + "json",
                      "share": "\\\\localhost\\" + plain.replace(":", "$", 1),
                      "long share": "\\\\?\\UNC\\localhost\\" + plain.replace(":", "$", 1)}
        return names

    def files(self):
        return {p.name: p.read_bytes() for p in self.dir.iterdir() if p.is_file()}

    def test_no_alias_of_an_input_is_replaced(self):
        good = json.dumps(self.good).encode()
        ledger = self.dir / "ledger.json"
        SQLiteMemoryStore(ledger)
        for flag, victim, requests in (("--db", ledger, (good, None)), ("--request", self.ask, (good, b"{"))):
            for request in requests:
                self.ask.unlink(missing_ok=True)
                if request is not None:
                    self.ask.write_bytes(request)
                names = self.aliases(victim)
                before = self.files()
                for name, alias in names.items():
                    for paths in ({flag: alias, "--report": victim}, {flag: victim, "--report": alias}):
                        for refuses in {cd._RENAME_REFUSES, False}:  # False: the way of the other systems
                            with (self.subTest(flag, name=name, request=request, on=paths["--report"] == alias,
                                               refuses=refuses),
                                  mock.patch.object(cd, "_RENAME_REFUSES", refuses)):
                                code = run_main(self.argv(**paths), propose=print, plan_model=print)
                                self.assertIn(code, (1, 2))
                                self.assertTrue(self.files() == before, "a file was changed, added or removed")
                (self.dir / "hard.json").unlink()

    def test_a_prefixed_input_path_still_works(self):
        for refuses in {cd._RENAME_REFUSES, False}:
            for flag, path in (("--db", self.db), ("--request", self.ask), ("--report", self.out)):
                changes = {flag: "\\\\?\\" + str(path.resolve())} if os.name == "nt" else {}
                with (self.subTest(flag, refuses=refuses), mock.patch.object(cd, "_RENAME_REFUSES", refuses)):
                    self.assertEqual(self.end(argv=self.argv(**changes)), "answered")
                    self.ask.unlink()
                    self.assertEqual(run_main(self.argv(**changes), propose=print, plan_model=print), 1)
                    self.assertEqual(json.loads(self.out.read_bytes())["end"], "bad_request")
                    self.out.unlink()
                    self.assertEqual(list(self.dir.glob("report-*")), [])

    def test_a_file_that_appears_before_the_report_is_kept(self):
        self.ask.write_bytes(json.dumps(self.good).encode())
        real = cd._publish

        def late(tmp, path):
            self.out.write_bytes(b"theirs")
            real(tmp, path)

        for refuses in {cd._RENAME_REFUSES, False}:
            with (self.subTest(refuses=refuses), mock.patch.object(cd, "_RENAME_REFUSES", refuses),
                  mock.patch.object(cd, "_publish", late)):
                self.assertEqual(run_main(self.argv(), propose=print, plan_model=print), 1)
                self.assertEqual((self.out.read_bytes(), list(self.dir.glob("report-*"))), (b"theirs", []))
            self.out.unlink()

    def test_a_failed_report_leaves_no_temp_file(self):
        self.ask.write_bytes(json.dumps(self.good).encode())
        self.out.mkdir()  # cannot be replaced by a file
        self.assertEqual(run_main(self.argv(), propose=print, plan_model=print), 1)
        self.assertEqual(list(self.dir.glob("report-*")), [])

    @unittest.skipUnless(os.name == "nt", "an open file blocks its removal on Windows only")
    def test_the_ledger_cannot_vanish_while_it_is_opened(self):
        def opened(db):
            self.assertRaises(PermissionError, os.unlink, db)
            self.assertRaises(PermissionError, os.rename, db, self.dir / "moved.db")
            return SQLiteMemoryStore(db)

        with mock.patch("jarvis.memory.SQLiteMemoryStore", side_effect=opened) as store:
            self.assertEqual(self.end(), "answered")
        store.assert_called_once()

    def test_a_broken_ledger_ends_failed(self):
        with mock.patch("jarvis.memory.SQLiteMemoryStore", side_effect=RuntimeError("C:/secret")):
            self.assertEqual(self.end(), "failed")

    def test_neg_without_an_opener_the_turn_ends_failed(self):
        self.ask.write_bytes(json.dumps(self.good).encode())
        self.assertEqual(cd.main(self.argv(), propose=print, plan_model=print), 1)
        self.assertEqual(json.loads(self.out.read_bytes())["end"], "failed")

    def test_an_unwritable_report_is_no_success(self):
        self.ask.write_bytes(json.dumps(self.good).encode())
        argv = self.argv(**{"--report": self.dir / "missing" / "report.json"})
        self.assertEqual(run_main(argv, propose=print, plan_model=print), 1)


if __name__ == "__main__":
    unittest.main()
