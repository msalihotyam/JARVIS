"""FACEDICTBIND1: the dictation glue between one flow and the window."""

import ast
import random
import unittest
from pathlib import Path

from jarvis.face import draft_insert
from jarvis.face.dict_bind import DictBind, Refused
from jarvis.face.talk_flow import TalkFlow
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each
from tests.test_face_talk_flow import FakeMic, FakeService, done, view

SOURCE = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "dict_bind.py"


class FakeFlow:
    """A small stand-in for the flow: random outcomes on tick, every call recorded."""

    def __init__(self, on_draft, rng=None):
        self.on_draft, self.rng = on_draft, rng or random.Random(0)
        self.state, self.message, self.has_audio = "idle", "", False
        self.calls, self.drafted, self.count = [], [], 0

    def toggle(self, source):
        self.calls.append(("toggle", source))
        if self.state == "idle" or (self.state == "failed" and not self.has_audio):
            self.state = "recording"
        elif self.state == "recording":
            self.state = "transcribing"

    def retry(self):
        self.calls.append(("retry",))
        if self.state == "failed" and self.has_audio:
            self.state = "uploading"

    def cancel(self):
        self.calls.append(("cancel",))
        self.state, self.message, self.has_audio = "idle", "", False

    def tick(self, got):
        self.calls.append(("tick", got))
        if self.state == "uploading":
            self.state = "transcribing"
        elif self.state == "transcribing":
            roll = self.rng.random()
            if roll < 0.6:
                word = "w%d" % self.count  # unique and alphanumeric: draft_insert adds only one join space
                self.count += 1
                self.drafted.append(word)
                self.state = "idle"
                self.on_draft(word, False)
            elif roll < 0.8:
                self.state, self.message, self.has_audio = "failed", "Dikte zaman aşımına uğradı", roll < 0.7

    def ring(self):
        self.calls.append(("ring",))
        return ("listening", (0.5,)) if self.state == "recording" else None


class Built:
    def __init__(self, factory_result=None):
        self.flow = None

        def factory(on_draft):
            if factory_result is not None:
                return factory_result(on_draft)
            self.flow = FakeFlow(on_draft)
            return self.flow
        self.bind = DictBind(factory)


class PassThroughTests(unittest.TestCase):
    # Acceptance 1, 3, 6
    def test_calls_reach_the_flow(self):
        b = Built()
        b.bind.toggle("button")
        b.bind.toggle("hotkey")
        b.bind.toggle("ring")
        b.bind.cancel()
        b.bind.retry()
        b.bind.tick("v")
        self.assertEqual(b.flow.calls, [("toggle", "button"), ("toggle", "hotkey"), ("toggle", "button"),
                                        ("cancel",), ("retry",), ("tick", "v")])

    def test_unknown_source_is_ignored_and_counted(self):
        b = Built()
        for source in ("mouse", "", None, 1, b"button", "Button"):
            b.bind.toggle(source)
        self.assertEqual(b.flow.calls, [])
        self.assertEqual(b.bind.ignored, 6)

    def test_ring_is_the_flows_unchanged(self):
        b = Built()
        self.assertIsNone(b.bind.ring())
        b.bind.toggle("button")
        self.assertEqual(b.bind.ring(), ("listening", (0.5,)))

    def test_available_needs_a_service_and_a_flow(self):
        b = Built()
        self.assertTrue(b.bind.available(True))
        for value in (False, None, 1, "yes"):
            self.assertFalse(b.bind.available(value))

    def test_real_flow_draft_lands_in_the_holder(self):
        service, mics = FakeService(), []

        def factory(on_draft):
            return TalkFlow(lambda: mics.append(FakeMic()) or mics[-1], service, lambda: 0.0, on_draft)
        bind = DictBind(factory)
        bind.toggle("ring")
        self.assertEqual(bind.composer_state(True), "listening")
        self.assertEqual(bind.ring(), ("listening", (0.25, 0.5)))
        bind.toggle("ring")
        self.assertEqual(bind.composer_state(True), "transcribing")
        bind.tick(view(done("%032x" % 1, "merhaba")))
        self.assertEqual(bind.take_draft(), "merhaba")
        self.assertIsNone(bind.take_draft())
        self.assertEqual(service.uploads[0][0], "audio")  # sent only by the flow, through the injected service


class ComposerTests(unittest.TestCase):
    # Acceptance 2
    def test_state_words(self):
        b = Built()
        for state, word in (("recording", "listening"), ("uploading", "transcribing"),
                            ("transcribing", "transcribing"), ("idle", None), ("failed", None), ("other", None)):
            b.flow.state = state
            self.assertEqual(b.bind.composer_state(True), word, state)
            self.assertEqual(b.bind.composer_state(False), word, state)


class DraftTests(unittest.TestCase):
    # Acceptance 4
    def test_take_once_then_empty(self):
        b = Built()
        b.flow.on_draft("  merhaba ", False)
        self.assertEqual(b.bind.take_draft(), "merhaba")
        self.assertIsNone(b.bind.take_draft())

    def test_second_draft_before_take_is_appended(self):
        b = Built()
        b.flow.on_draft("bir", False)
        b.flow.on_draft("iki", True)
        self.assertEqual(b.bind.take_draft(), draft_insert.append("bir", "iki").text)
        self.assertIsNone(b.bind.take_draft())

    def test_non_text_and_blank_drafts_hold_nothing(self):
        b = Built()
        for value in (None, 1, b"x", ["x"], "   "):
            b.flow.on_draft(value, False)
        self.assertIsNone(b.bind.take_draft())


class NoticeTests(unittest.TestCase):
    # Acceptance 5
    def test_failed_with_audio_offers_retry_and_cancel(self):
        b = Built()
        b.flow.state, b.flow.message, b.flow.has_audio = "failed", "Sırada bekleyen var", True
        got = b.bind.notice()
        self.assertEqual(got, {"id": "dict", "kind": "error", "strong": "", "text": "Sırada bekleyen var",
                               "mono": "", "tail": "", "actions": ["retry", "cancel"],
                               "actionLabel": "Tekrar dene", "actionId": "retry:dict"})
        self.assertTrue(b.bind.action("dict", "retry"))
        self.assertEqual(b.flow.calls[-1], ("retry",))

    def test_failed_without_audio_offers_cancel_only(self):
        b = Built()
        b.flow.state, b.flow.message, b.flow.has_audio = "failed", "Kayıt alınamadı", False
        got = b.bind.notice()
        self.assertEqual(got["actions"], ["cancel"])
        self.assertEqual((got["actionLabel"], got["actionId"]), ("Vazgeç", "cancel:dict"))
        self.assertFalse(b.bind.action("dict", "retry"))
        self.assertTrue(b.bind.action("dict", "cancel"))
        self.assertEqual(b.flow.calls, [("cancel",)])
        self.assertIsNone(b.bind.notice())

    def test_no_notice_unless_failed(self):
        b = Built()
        for state in ("idle", "recording", "uploading", "transcribing"):
            b.flow.state = state
            self.assertIsNone(b.bind.notice())
            self.assertFalse(b.bind.action("dict", "cancel"))  # a stale click never cancels a new recording
        self.assertEqual(b.flow.calls, [])

    # Negative 2
    def test_bad_action_values_return_false(self):
        b = Built()
        b.flow.state, b.flow.has_audio = "failed", True
        for notice_id, name in (("x", "retry"), ("retry:1", "retry"), ("dict", "send"), ("dict", ""),
                                (None, "retry"), ("dict", None), (1, 2), (b"dict", "retry"), ("dict", ["retry"])):
            self.assertFalse(b.bind.action(notice_id, name), (notice_id, name))
        self.assertEqual(b.flow.calls, [])


class PropertyTests(unittest.TestCase):
    # Negative 1
    def test_random_sequences_keep_every_word_once_in_order(self):
        for seed in range(40):
            rng = random.Random(seed)
            holder = {}

            def factory(on_draft):
                holder["flow"] = FakeFlow(on_draft, random.Random(seed + 1000))
                return holder["flow"]
            bind = DictBind(factory)
            flow, taken = holder["flow"], []
            for _ in range(300):
                op = rng.choice(("toggle", "cancel", "retry", "tick", "tick", "take", "action", "notice"))
                if op == "toggle":
                    bind.toggle(rng.choice(("button", "ring", "hotkey", "x")))
                elif op == "cancel":
                    bind.cancel()
                elif op == "retry":
                    bind.retry()
                elif op == "tick":
                    bind.tick(rng.choice((None, "v", 3)))
                elif op == "take":
                    got = bind.take_draft()
                    if got is not None:
                        taken.append(got)
                elif op == "action":
                    bind.action(rng.choice(("dict", "x")), rng.choice(("retry", "cancel", "send")))
                shown = bind.notice()
                self.assertEqual(shown is not None, flow.state == "failed", seed)
            last = bind.take_draft()
            if last is not None:
                taken.append(last)
            self.assertEqual(len(taken), len(set(taken)), seed)
            self.assertEqual(" ".join(taken), " ".join(flow.drafted), seed)


class RefusedFactoryTests(unittest.TestCase):
    # Negative 3
    def test_refusing_factories_make_every_call_a_no_op(self):
        def raises(on_draft):
            raise RuntimeError("no mic")
        for factory in (raises, lambda d: Refused("no_engine"), lambda d: None, None, "x"):
            with self.subTest(factory=repr(factory)):
                bind = DictBind(factory)
                self.assertFalse(bind.available(True))
                bind.toggle("button")
                bind.cancel()
                bind.retry()
                bind.tick(view())
                self.assertIsNone(bind.ring())
                self.assertIsNone(bind.notice())
                self.assertIsNone(bind.composer_state(True))
                self.assertIsNone(bind.take_draft())
                self.assertFalse(bind.action("dict", "cancel"))

    def test_refused_is_a_frozen_record(self):
        with self.assertRaises(Exception):
            Refused("x").reason = "y"

    def test_raising_flow_methods_do_not_escape(self):
        class Boom:
            def __getattr__(self, name):
                raise RuntimeError(name)
        bind = DictBind(lambda d: Boom())
        bind.toggle("button")
        bind.cancel()
        bind.retry()
        bind.tick(None)
        self.assertIsNone(bind.ring())
        self.assertIsNone(bind.notice())
        self.assertIsNone(bind.composer_state(True))
        self.assertFalse(bind.action("dict", "cancel"))


class HostileViewTests(unittest.TestCase):
    # Negative 4
    def test_hostile_views_on_fake_and_real_flow(self):
        values = HOSTILE_TEXT + HOSTILE_NUMBERS + HOSTILE_PATH_PARTS + HOSTILE_JSON
        fake = Built().bind
        clock = iter(range(10**6))
        real = DictBind(lambda d: TalkFlow(FakeMic, FakeService(), lambda: float(next(clock)), d))
        real.toggle("button")
        real.toggle("button")

        def check(value):
            fake.tick(value)
            real.tick(value)
            real.tick(view(value))
        each(self, values, check)


class StaticTests(unittest.TestCase):
    # Acceptance 7, negative 5
    def test_imports_and_calls_are_plain(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports |= {(a.name, a.name) for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imports |= {(node.module, a.name) for a in node.names}
        self.assertEqual(imports, {("dataclasses", "dataclass"), ("jarvis.face", "draft_insert")})
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse(names & {"open", "exec", "eval", "compile", "__import__", "print", "input"})
        self.assertFalse(attrs & {"write", "write_text", "write_bytes", "send", "sendall", "connect", "urlopen",
                                  "upload", "submit", "environ", "getenv", "system", "popen"})
        defs = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        self.assertNotIn("heartbeat", defs)
        self.assertNotIn("project_folders", SOURCE.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
