"""N5DORAGATE1: every brain ask passes the Dora screen before the runner; a hit never reaches it.

Unit rows drive a real BrainPort over a counting fake runner; the host rows (K69) drive the real
service_host (FACERACE1 harness: in-process serve, fake phone, TEMP root) with a real BrainPort whose
runner is a fake. The sample set is built at run time from the repo deny list (read only) plus the
secret shapes of tests.test_dora_screen, so no listed word is spelled in this file.
"""
from __future__ import annotations

import json
import threading
import unittest
from unittest import mock

from jarvis import brain_port, dora_screen
from jarvis.face import local_service
from tests import test_face_host_race as race
from tests.adversarial import each, narrow_stdout
from tests.test_dora_screen import GENERIC, GH, SK
from tests.test_face_local_service import until

LABELS = ("doubt:type", "doubt:list", "secret", "deny", "doubt:screen")
CLEAN = "selam"
ANSWER = "cevap tamam"
NOTE = local_service.DORA_NOTE


def samples():
    """The current Dora-shaped set: one sentence per deny word, plus the secret shapes."""
    return [f"soru {w} hakkinda" for w, _s, _e in dora_screen.load_deny()[2]] + [SK, GH, GENERIC]


class Runner:
    """Fake brain CLI: counts calls and records stdin; no process, no model."""

    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []

    def __call__(self, argv, stdin=None, timeout=None):
        with self.lock:
            self.calls.append(stdin)
        return 0, ANSWER.encode("utf-8"), None, False


def make(runner):
    return brain_port.BrainPort(runner, lambda *_a: ["fake-brain"], "tool", {}, lambda: 0.0, 30, 10**6)


class GateUnitTests(unittest.TestCase):
    def test_every_sample_is_refused_before_the_runner(self):
        def check(text):
            runner = Runner()
            port = make(runner)
            with narrow_stdout():
                got = port.ask(text, entry="in:pc:x")
            self.assertIs(type(got), brain_port.Failure)
            self.assertEqual(("dora", brain_port.FAILURES["dora"]), (got.code, got.text))
            self.assertEqual([], runner.calls)
            self.assertIn(port.dora_reason, LABELS)
            for shown in (repr(got), str(got), port.dora_reason, repr(port.counters())):
                self.assertNotIn(text, shown)
            self.assertEqual(1, port.counters().failures)
        each(self, samples(), check)

    def test_clean_text_reaches_the_runner_unchanged(self):
        runner = Runner()
        got = make(runner).ask(CLEAN)
        self.assertIs(type(got), brain_port.Reply)
        self.assertEqual(ANSWER, got.text)
        self.assertEqual([CLEAN.encode("utf-8")], runner.calls)

    def test_gate_off_is_the_pre_gate_path(self):
        text = samples()[0]
        for gate, calls, kind in ((True, [], brain_port.Failure), (False, [text.encode("utf-8")], brain_port.Reply)):
            with self.subTest(gate=gate), mock.patch.object(brain_port, "DORA_GATE", gate), \
                    mock.patch.object(dora_screen, "load_deny", wraps=dora_screen.load_deny) as load:
                runner = Runner()
                got = make(runner).ask(text)
                self.assertIs(type(got), kind)
                self.assertEqual(calls, runner.calls)
                self.assertEqual(1 if gate else 0, load.call_count)

    def test_deny_list_loads_once_per_port(self):
        texts = (CLEAN, samples()[0], CLEAN)  # samples() reads the list itself: before the count
        with mock.patch.object(dora_screen, "load_deny", wraps=dora_screen.load_deny) as load:
            port = make(Runner())
            got = [getattr(port.ask(t), "code", "reply") for t in texts]
        self.assertEqual(1, load.call_count)
        self.assertEqual(["reply", "dora", "reply"], got)

    def test_unreadable_list_refuses_every_ask(self):
        with mock.patch.object(dora_screen, "load_deny", side_effect=OSError("gone")) as load:
            runner = Runner()
            port = make(runner)
            got = [port.ask(t) for t in (CLEAN, CLEAN, "packet")]
        self.assertEqual(["dora"] * 3, [g.code for g in got])
        self.assertEqual(brain_port.DORA_UNAVAILABLE, port.dora_reason)
        self.assertEqual([], runner.calls)
        self.assertEqual(1, load.call_count)

    def test_screen_error_or_odd_answer_fails_closed(self):
        for name, effect in (("raises", {"side_effect": RuntimeError(CLEAN)}),
                             ("truthy", {"return_value": (1, "")}),
                             ("odd_label", {"return_value": (False, CLEAN)})):
            with self.subTest(name), mock.patch.object(dora_screen, "screen", **effect):
                runner = Runner()
                port = make(runner)
                got = port.ask(CLEAN)
                self.assertEqual("dora", got.code)
                self.assertEqual("doubt:screen", port.dora_reason)
                self.assertEqual([], runner.calls)

    def test_class_variants_follow_the_screen(self):
        deny = dora_screen.load_deny()
        word = deny[2][0][0]
        variants = [f"soru {word}", word.upper(), f"{word}lar", f"x-{word}-y", f"x_{word}_y",
                    f"{CLEAN}\n{word}", f"{CLEAN}\n[ek: {word}.png]"]
        for text in variants:
            with self.subTest(text=len(text)):
                runner = Runner()
                port = make(runner)
                ok = dora_screen.screen(text, deny)[0] is True
                self.assertEqual(ok, port.screen(text))
                self.assertEqual(ok, type(port.ask(text)) is brain_port.Reply)
                self.assertEqual(1 if ok else 0, len(runner.calls))
        self.assertFalse(make(Runner()).screen(variants[0]))

    def test_screen_is_true_only_for_clean_text(self):
        port = make(Runner())
        self.assertEqual([True, False, False, False, False],
                         [port.screen(t) for t in (CLEAN, samples()[0], b"selam", None, "\ud800")])
        with mock.patch.object(brain_port, "DORA_GATE", False):
            self.assertTrue(port.screen(samples()[0]))
        with mock.patch.object(dora_screen, "load_deny", side_effect=OSError("gone")):
            self.assertFalse(make(Runner()).screen(CLEAN))


class FaceMappingTests(unittest.TestCase):
    def test_dora_failure_ends_on_the_note_other_failures_still_fail(self):
        text = samples()[0]
        brain = local_service._PortBrain(make(Runner()))
        self.assertEqual(local_service.DORA_NOTE, brain.ask(text, entry="in:pc:x"))
        busy = local_service._PortBrain(NSPort(brain_port.Failure("busy", "b", brain_port.Counters(0, 0.0, 0, 0))))
        with self.assertRaises(local_service._BrainFailed) as caught:
            busy.ask(text)
        self.assertNotIn(text, repr(caught.exception) + str(caught.exception))

    def test_gated_input_renders_as_one_system_row(self):
        note = local_service.DORA_NOTE
        model = {"turns": [{"id": "a", "kind": "text", "text": note, "state": "reply", "reply": note},
                           {"id": "b", "kind": "text", "text": "q", "state": "reply", "reply": ANSWER},
                           {"id": "c", "kind": "text", "text": note, "state": "pending", "reply": None}]}
        rows = local_service._entries(model)
        self.assertEqual(["in:pc:a", "in:pc:b", "reply:b", "in:pc:c"], [r["id"] for r in rows])
        self.assertEqual(("system", note), (rows[0]["who"], rows[0]["text"]))
        self.assertEqual(("jarvis", False), (rows[2]["who"], rows[2]["failed"]))
        self.assertEqual(("system", note), (rows[3]["who"], rows[3]["text"]))

    def test_note_question_never_reaches_the_port_and_screen_fails_closed(self):
        text, note = samples()[0], local_service.DORA_NOTE
        runner = Runner()
        port = make(runner)
        for brain in (local_service._PortBrain(port), local_service._PortBrain(Wrapper(port))):
            with self.subTest(type(brain._port).__name__):
                self.assertEqual(note, brain.ask(note, entry="in:pc:x"))  # a gated turn's retry too
                # a retry of a raw pre-fix line: refused before the wrapper, so its job record never holds it
                self.assertEqual(note, brain.ask(text, entry="in:pc:y"))
                self.assertEqual([], getattr(brain._port, "seen", []))
                self.assertEqual((False, True), (brain.screen(text), brain.screen(CLEAN)))
                with mock.patch.object(dora_screen, "screen", side_effect=RuntimeError(CLEAN)):
                    self.assertFalse(make(Runner()).screen(CLEAN))
        self.assertEqual([], runner.calls)
        self.assertTrue(local_service._PortBrain(NSPort(None)).screen(text))  # a brain with no screen passes
        broken = local_service._PortBrain(port)
        with mock.patch.object(port, "screen", side_effect=RuntimeError(CLEAN)):
            self.assertFalse(broken.screen(CLEAN))

    def test_take_swaps_dora_text_for_the_note_and_keeps_the_id(self):
        text = samples()[0]
        items = [{"id": "1", "kind": "text", "text": text}, {"id": "2", "kind": "text", "text": CLEAN},
                 {"id": "3", "kind": "retry", "text": "1"}, {"id": "4", "kind": "text", "text": 7}]

        class Inbox:
            def take(self, _limit):
                return [dict(i) for i in items]

        for brain, want in ((local_service._PortBrain(make(Runner())), local_service.DORA_NOTE),
                            (NSPort(None), text)):
            service = type("S", (), {"_inbox": Inbox(), "_brain": brain, "_took": 0})()
            got = local_service._Taking(service).take(10)
            self.assertEqual([{**items[0], "text": want}] + items[1:], got)
            self.assertEqual(4, service._took)
        service = type("S", (), {"_inbox": Inbox(), "_took": 0,
                                 "_brain": type("B", (), {"screen": lambda _s, _t: 1 / 0})()})()
        self.assertEqual(local_service.DORA_NOTE, local_service._Taking(service).take(10)[1]["text"])  # fail closed


class Wrapper:
    """The job wrapper's shape: the BrainPort sits on ._port."""

    def __init__(self, port):
        self._port = port
        self.seen = []  # what a job record would hold

    def ask(self, text, entry=""):
        self.seen.append(text)
        return self._port.ask(text, entry=entry)


class NSPort:
    def __init__(self, got):
        self.got = got

    def ask(self, _text, entry=""):
        return self.got


class GateHostTests(unittest.TestCase):
    """K69: the real host, a real BrainPort, a fake runner; typed, phone and remote turns."""

    start = race.HostRaceTests.start
    local_send = race.HostRaceTests.local_send
    remote_send = race.HostRaceTests.remote_send

    def setUp(self):
        self.runner = Runner()
        # LEDGERBIRTH1: no ledger is born here, so a ledger file in these tests is still a turn that made it
        with (mock.patch.object(race, "CountingBrain", lambda: make(self.runner)),
              mock.patch.object(race.service_host.job_sources, "first_ledger", lambda _root: ("there", ()))):
            self.start()

    def rows(self):
        return self.host._log.read()

    def reply_to(self, text):
        rows = self.rows()
        keys = [r["key"][6:] for r in rows if r["key"].startswith("in:pc:") and r["text"] == text]
        return next((r for r in rows for k in keys if r["key"] == "reply:" + k), None)

    def gated(self):
        """Replies of the gated turns: their in line holds only the note (the refused text is gone)."""
        rows = self.rows()
        keys = [r["key"][6:] for r in rows if r["key"].startswith("in:pc:") and r["text"] == NOTE]
        return [r for r in rows for k in keys if r["key"] == "reply:" + k]

    def assert_refused(self, texts, count):
        """count gated turns ended on the note; no log row, file under the root or phone send holds a text."""
        self.assertTrue(until(lambda: len(self.gated()) >= count))
        self.assertEqual([("reply", NOTE)] * count, [(r["kind"], r["text"]) for r in self.gated()])
        files = [p for p in self.root.rglob("*") if p.is_file()]
        self.assertTrue(files)
        for text in texts:
            self.assertEqual([], [r["key"] for r in self.rows() if text in r["text"]])
            self.assertFalse([b for b in self.phone.sent if text in b])
            forms = {text.encode("utf-8"), json.dumps(text)[1:-1].encode("ascii"),
                     json.dumps(text, ensure_ascii=False)[1:-1].encode("utf-8")}
            for path in files:
                data = path.read_bytes()
                self.assertFalse([f for f in forms if f in data], path.name)

    def test_typed_turn_with_dora_text_never_reaches_the_runner(self):
        text = samples()[0]
        self.local_send(text)
        self.assert_refused([text], 1)
        self.assertEqual([], self.runner.calls)
        self.assertEqual([], race.forbidden(race._AUDIT["events"]))

    def test_phone_turn_gets_only_the_note(self):
        for n, text in enumerate((samples()[1], SK), 1):
            self.phone.push(text)
            self.assert_refused([text], n)
            self.assertTrue(until(lambda n=n: sum(NOTE in b for b in self.phone.sent) == n))
        self.assertEqual(2, len(self.phone.sent))  # the two notes and nothing else
        self.assertEqual([], self.runner.calls)
        self.assertEqual([], race.forbidden(race._AUDIT["events"]))

    def test_clean_question_with_a_matching_attachment_label_is_refused(self):
        text = f"{CLEAN}\n[ek: {dora_screen.load_deny()[2][0][0]}.png]"
        self.local_send(text)
        self.assert_refused([text], 1)
        self.assertEqual([], self.runner.calls)

    def test_clean_text_is_answered_as_before(self):
        self.local_send(CLEAN)
        self.assertTrue(until(lambda: self.reply_to(CLEAN) is not None))
        self.assertEqual(("reply", ANSWER), (self.reply_to(CLEAN)["kind"], self.reply_to(CLEAN)["text"]))
        self.assertEqual(1, len(self.runner.calls))
        self.assertIn(CLEAN.encode("utf-8"), self.runner.calls[0])

    def test_race_predator_nitro_phone_dora_never_reaches_runner(self):
        word = samples()[2]
        texts = {side: [f"{word} {side}x{n}" for n in range(5)] for side in race.SIDES}
        send = {"L": self.local_send, "R": self.remote_send, "T": self.phone.push}

        def side(name, n, gate):
            gate.wait(10)
            send[name](texts[name][n])

        for n in range(5):  # TURNLANE1RB2 (K93 depth 3): 3 sides at once; the next round once this one is gated
            gate = threading.Barrier(3)
            threads = [threading.Thread(target=side, args=(name, n, gate)) for name in race.SIDES]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            self.assertTrue(until(lambda n=n: len(self.gated()) >= 3 * (n + 1), rounds=6000), n)
        self.assert_refused(sum(texts.values(), []), 15)
        self.assertEqual([], self.runner.calls)
        for name in race.SIDES:  # then a clean round on every side is answered
            send[name](f"{CLEAN} {name}")
        for name in race.SIDES:
            self.assertTrue(until(lambda n=name: self.reply_to(f"{CLEAN} {n}") is not None))
            self.assertEqual(ANSWER, self.reply_to(f"{CLEAN} {name}")["text"])
        self.assertEqual(3, len(self.runner.calls))
        self.assertEqual([], race.forbidden(race._AUDIT["events"]))


if __name__ == "__main__":
    unittest.main()
