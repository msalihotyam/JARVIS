"""FACECOMP1: composer state machine (click-toggle talk, nothing sent without Send)."""

import ast
import dataclasses
import random
import unittest
from pathlib import Path

from jarvis.face import composer as cm
from jarvis.face.composer import Composer, Refusal, event
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

SOURCE = Path(cm.__file__)


def run(c, *events):
    """Apply events in order; return final composer and every effect name, failing on a Refusal."""
    names = []
    for ev in events:
        c, out = cm.step(c, ev)
        assert not isinstance(out, Refusal), (ev, out)
        names += [e.name for e in out]
    return c, names


def toggle(source="button"):
    return event("talk_toggle", source)


def heard(text, corrections=()):
    return event("transcript", text, corrections)


class AcceptanceTest(unittest.TestCase):
    def test_a1_records_are_frozen_and_unknown_event_is_refused(self):
        c = Composer()
        for record in (c, event("send"), cm.Effect("send_text"), Refusal("x"), cm.view(c)):
            with self.assertRaises(dataclasses.FrozenInstanceError):
                record.name = "x"
        self.assertEqual(cm.STATES, ("empty", "typing", "listening", "transcribing", "understood"))
        same, out = cm.step(c, event("explode"))
        self.assertIs(same, c)
        self.assertEqual(out, Refusal("unknown_event"))
        self.assertIsInstance(c.attachments, frozenset)

    def test_a2_every_named_event_is_handled(self):
        self.assertEqual(set(cm._HANDLERS), {
            "text_edited", "talk_toggle", "talk_cancel", "transcript", "transcript_failed", "undo_corrections",
            "attach_added", "attach_removed", "send", "mode_set", "link_changed"})

    def test_a3_toggle_starts_from_empty_typing_understood_and_stops_from_listening(self):
        typing, _ = run(Composer(), event("text_edited", "hi"))
        understood, _ = run(typing, toggle(), toggle(), heard("there"))
        self.assertEqual(understood.state, "understood")
        for start in (Composer(), typing, understood):
            for source in cm.SOURCES:
                with self.subTest(state=start.state, source=source):
                    listening, names = run(start, toggle(source))
                    self.assertEqual((listening.state, names), ("listening", ["talk_start"]))
                    stopped, names = run(listening, toggle(source))
                    self.assertEqual((stopped.state, names), ("transcribing", ["talk_stop"]))

    def test_a3_nothing_but_toggle_or_cancel_ends_listening(self):
        listening, _ = run(Composer(), toggle("hotkey"))
        for ev in (event("link_changed", "unreachable"), event("mode_set", "sesli"), event("timeout"),
                   event("silence"), event("level", 0), event("send"), heard("x"), event("transcript_failed", "x")):
            listening, _ = cm.step(listening, ev)
            self.assertEqual(listening.state, "listening", ev)
        self.assertFalse({"timeout", "silence", "level", "tick"} & set(cm._HANDLERS))

    def test_a4_transcript_appends_with_one_separator_and_stays_editable(self):
        for before, expected in (("", "merhaba"), ("selam", "selam merhaba"), ("selam ", "selam merhaba"),
                                 ("selam\n", "selam\nmerhaba")):
            with self.subTest(before=before):
                c, _ = run(Composer(), event("text_edited", before), toggle(), toggle(), heard("  merhaba "))
                self.assertEqual((c.state, c.text), ("understood", expected))
        c, _ = run(Composer(), toggle(), toggle(), heard("Jarvis aç", [("jarvıs", "Jarvis")]))
        self.assertEqual(c.corrections, (("jarvıs", "Jarvis"),))
        c, _ = run(c, event("text_edited", "Jarvis kapat"))
        self.assertEqual((c.state, c.text), ("typing", "Jarvis kapat"))

    def test_a5_send_is_the_only_emitter_and_clears(self):
        c, _ = run(Composer(), event("text_edited", "hi"), event("attach_added", "a.png"), event("mode_set", "sesli"))
        c, out = cm.step(c, event("send"))
        self.assertEqual(out, (cm.Effect("send_text", ("hi", ("a.png",))),))
        self.assertEqual(c, Composer(mode="sesli"))
        only_attachment, _ = run(Composer(), event("attach_added", "a.png"))
        self.assertEqual([e.name for e in cm.step(only_attachment, event("send"))[1]], ["send_text"])
        for blank in ("", "   ", chr(0x200B), "\n\t"):
            c, _ = run(Composer(), event("text_edited", blank))
            self.assertEqual(cm.step(c, event("send"))[1], Refusal("nothing_to_send"), repr(blank))
        for busy in (run(Composer(), event("text_edited", "x"), toggle())[0],
                     run(Composer(), event("text_edited", "x"), toggle(), toggle())[0]):
            self.assertEqual(cm.step(busy, event("send")), (busy, Refusal(busy.state)))

    def test_a6_cancel_restores_text_and_attachments(self):
        start, _ = run(Composer(), event("text_edited", "keep"), event("attach_added", "f.txt"))
        for events in ((toggle(),), (toggle(), toggle())):
            busy, _ = run(start, *events)
            self.assertEqual(cm.step(busy, event("text_edited", "lost"))[1], Refusal(busy.state))
            self.assertEqual(cm.step(busy, event("attach_added", "g"))[1], Refusal(busy.state))
            back, names = run(busy, event("talk_cancel"))
            self.assertEqual(names, ["talk_cancel"])
            self.assertEqual((back.state, back.text, back.attachments), ("typing", "keep", frozenset({"f.txt"})))
        self.assertEqual(cm.step(start, event("talk_cancel"))[1], Refusal("not_listening"))

    def test_a7_undo_puts_raw_back_only_for_an_unedited_last_segment(self):
        c, _ = run(Composer(), event("text_edited", "not:"), toggle(), toggle(),
                   heard("Jarvis bunu Jarvis'e ilet", [("jarvıs", "Jarvis"), ("Carvis", "Jarvis")]))
        undone, _ = run(c, event("undo_corrections"))
        self.assertEqual(undone.text, "not: jarvıs bunu Carvis'e ilet")
        self.assertEqual(cm.step(undone, event("undo_corrections"))[1], Refusal("nothing_to_undo"))
        edited, _ = run(c, event("text_edited", c.text + "!"))
        self.assertEqual(cm.step(edited, event("undo_corrections"))[1], Refusal("nothing_to_undo"))
        plain, _ = run(Composer(), toggle(), toggle(), heard("tamam"))
        self.assertEqual(cm.step(plain, event("undo_corrections"))[1], Refusal("nothing_to_undo"))
        self.assertEqual(cm.step(c, heard("x", [("a", "zzz")]))[1], Refusal("not_transcribing"))
        bad, _ = run(Composer(), toggle(), toggle())
        self.assertEqual(cm.step(bad, heard("abc", [("a", "zzz")]))[1], Refusal("bad_corrections"))

    def test_a7_undo_refuses_when_a_fixed_form_occurs_more_often_than_listed(self):
        # CDX-FACECOMP1R2 F1: Glossary.correct("Jarvis met Carvis") -> "Jarvis met Jarvis", [("Carvis", "Jarvis")]
        cases = (("Jarvis met Jarvis", [("Carvis", "Jarvis")]),            # canonical span before the fixed one
                 ("Jarvis Jarvis Jarvis", [("a", "Jarvis"), ("b", "Jarvis")]),  # one extra of two
                 ("JarvisJarvis", [("Carvis", "Jarvis")]),                 # adjacent, no separator
                 ("Jarvis'e Jarvis", [("Carvis", "Jarvis")]),              # Turkish suffix on the canonical one
                 ("aaa", [("b", "aa")]),                                   # overlapping occurrences
                 ("ab abc", [("x", "ab"), ("y", "abc")]))                # fixed form nested in another
        for text, pairs in cases:
            with self.subTest(text=text):
                c, _ = run(Composer(), event("text_edited", "not:"), toggle(), toggle(), heard(text, pairs))
                self.assertEqual((c.state, c.text), ("understood", "not: " + text))
                self.assertEqual(cm.step(c, event("undo_corrections")), (c, Refusal("ambiguous_corrections")))
        exact, _ = run(Composer(), toggle(), toggle(), heard("jarvis met Jarvis", [("Carvis", "Jarvis")]))
        self.assertEqual(run(exact, event("undo_corrections"))[0].text, "jarvis met Carvis")  # case differs: not ambiguous

    def test_a8_view_model(self):
        v = cm.view(Composer())
        self.assertEqual((v.can_send, v.send_reason, v.talk_label, v.elapsed_seconds),
                         (False, "nothing_to_send", "Konuş", None))
        listening, _ = run(Composer(), event("text_edited", "x"), toggle())
        v = cm.view(listening, 12.7)
        self.assertEqual((v.can_send, v.send_reason, v.talk_label, v.elapsed_seconds), (False, "listening", "Bitir", 12))
        self.assertEqual(cm.view(run(listening, toggle())[0], 3).talk_label, "Konuş")
        self.assertIsNone(cm.view(Composer(), 5).elapsed_seconds)
        def hostile_elapsed(n):
            seconds = cm.view(listening, n).elapsed_seconds
            self.assertTrue(seconds is None or (type(seconds) is int and seconds >= 0), repr(seconds))
        each(self, tuple(HOSTILE_NUMBERS) + (-1, -0.5, float("nan"), "3", None, True), hostile_elapsed)
        for bad in (-1, -0.5, float("nan"), float("inf"), "3", None, True):
            self.assertIsNone(cm.view(listening, bad).elapsed_seconds, repr(bad))
        typed, _ = run(Composer(), event("text_edited", "x"))
        self.assertEqual(cm.view(typed), cm.View(True, "", "Konuş", None))

    def test_a9_mini_is_the_same_machine_without_attachments(self):
        mini = Composer(variant="mini")
        for ev in (event("attach_added", "a"), event("attach_removed", "a")):
            self.assertEqual(cm.step(mini, ev), (mini, Refusal("mini_has_no_attachments")))
        c, names = run(mini, event("text_edited", "a"), toggle("hotkey"), toggle("hotkey"), heard("b"), event("send"))
        self.assertEqual(names, ["talk_start", "talk_stop", "send_text"])
        self.assertEqual(c, Composer(variant="mini"))


def random_event(rng, texts):
    pick = rng.choice
    return pick([
        lambda: event("text_edited", pick(texts)),
        lambda: toggle(pick(cm.SOURCES + ("mouse", None))),
        lambda: event("talk_cancel"),
        lambda: heard(pick(texts), pick([(), [("a", "b")], None, [("x",)]])),
        lambda: event("transcript_failed", pick(["mic", None])),
        lambda: event("undo_corrections"),
        lambda: event("attach_added", pick(["a.png", "b.txt", "", None])),
        lambda: event("attach_removed", pick(["a.png", "zz", None])),
        lambda: event("mode_set", pick(cm.MODES + ("loud",))),
        lambda: event("link_changed", pick(cm.LINKS + ("maybe",))),
        lambda: event(pick(["tick", "timeout", "silence", "Send", "send_text", None, 7])),
        lambda: event("text_edited", pick(texts), "extra"),
    ])()


class NegativeTest(unittest.TestCase):
    def test_n1_random_sequences_without_send_never_emit_send_text(self):
        texts = ["", " ", "merhaba", "Jarvis aç", "b"] + list(HOSTILE_TEXT)[:12]
        for seed in range(200):
            rng = random.Random(seed)
            c = Composer(variant=rng.choice(cm.VARIANTS))
            for _ in range(60):
                ev = random_event(rng, texts)
                self.assertNotEqual(ev.name, "send")
                c, out = cm.step(c, ev)
                self.assertIsInstance(c, Composer)
                self.assertIn(c.state, cm.STATES)
                if not isinstance(out, Refusal):
                    self.assertIsInstance(out, tuple)
                    self.assertNotIn("send_text", [e.name for e in out], (seed, ev))

    def test_n2_toggle_three_times_is_start_stop_start_and_second_transcript_appends(self):
        c, names = run(Composer(), toggle(), toggle(), heard("bir"), toggle("hotkey"))
        self.assertEqual(names, ["talk_start", "talk_stop", "talk_start"])
        c, _ = run(c, toggle("hotkey"), heard("iki"))
        self.assertEqual((c.state, c.text), ("understood", "bir iki"))

    def test_n3_late_or_duplicate_transcript_is_refused_and_text_unchanged(self):
        understood, _ = run(Composer(), toggle(), toggle(), heard("bir"))
        listening, _ = run(Composer(), event("text_edited", "x"), toggle())
        typing, _ = run(Composer(), event("text_edited", "x"))
        for c in (Composer(), typing, listening, understood):
            for ev in (heard("geç"), event("transcript_failed", "late")):
                with self.subTest(state=c.state, ev=ev.name):
                    self.assertEqual(cm.step(c, ev), (c, Refusal("not_transcribing")))
        failed, _ = run(Composer(), event("text_edited", "x"), toggle(), toggle(), event("transcript_failed", "mic"))
        self.assertEqual((failed.state, failed.text), ("typing", "x"))

    def test_n4_send_while_unreachable_is_refused_and_text_kept(self):
        c, _ = run(Composer(), event("text_edited", "hi"), event("link_changed", "unreachable"))
        self.assertEqual(cm.step(c, event("send")), (c, Refusal("link_unreachable")))
        self.assertEqual((c.text, cm.view(c).can_send, cm.view(c).send_reason), ("hi", False, "link_unreachable"))
        back, out = cm.step(run(c, event("link_changed", "ok"))[0], event("send"))
        self.assertEqual(out[0].value, ("hi", ()))

    def test_n5_over_max_is_not_sendable_and_never_truncated(self):
        at_max, _ = run(Composer(), event("text_edited", "x" * cm.MAX_SEND_CHARS))
        self.assertTrue(cm.view(at_max).can_send)
        self.assertEqual(cm.MAX_SEND_CHARS, 4000)
        for size in (cm.MAX_SEND_CHARS + 1, 1_000_000):
            c, _ = run(Composer(), event("text_edited", "x" * size))
            self.assertEqual((cm.view(c).can_send, cm.view(c).send_reason), (False, "too_long"))
            self.assertEqual(cm.step(c, event("send")), (c, Refusal("too_long")))
            self.assertEqual(len(c.text), size)
        long_heard, _ = run(Composer(), toggle(), toggle(), heard("y" * (cm.MAX_SEND_CHARS + 5)))
        self.assertEqual(len(long_heard.text), cm.MAX_SEND_CHARS + 5)
        self.assertEqual(cm.view(long_heard).send_reason, "too_long")

    def test_n6_hostile_text_is_kept_as_data_or_refused_and_nothing_raises(self):
        def check(value):
            c, out = cm.step(Composer(), event("text_edited", value))
            if isinstance(out, Refusal):
                self.assertEqual(c, Composer())
                return
            self.assertEqual(c.text, value)
            cm.view(c)
            after, out = cm.step(c, event("send"))
            if not isinstance(out, Refusal):
                self.assertEqual(out[0].value[0], value)
        each(self, tuple(HOSTILE_TEXT) + (chr(0x202E) + "evil", chr(0x200B) + chr(0x200D), "a\x00b", "\ud800", "x" * 1_000_000), check)

        class Sly(str):
            def strip(self):
                raise RuntimeError("no")
        not_text = (Sly("hi"), None, 1, 1.5, b"hi", ["hi"], {"t": 1}, object()) + tuple(v for v in HOSTILE_NUMBERS if type(v) is not str)
        each(self, not_text, lambda v: self.assertEqual(
            cm.step(Composer(), event("text_edited", v)), (Composer(), Refusal("text_not_str"))))
        transcribing, _ = run(Composer(), event("text_edited", "keep"), toggle(), toggle())
        for name in cm._HANDLERS:
            for value in not_text + tuple(HOSTILE_TEXT):
                for args in ((), (value,), (value, value), (value, value, value)):
                    for start in (Composer(), transcribing, Composer(variant="mini")):
                        c, out = cm.step(start, cm.Event(name, args))
                        self.assertIsInstance(c, Composer)
                        if isinstance(out, Refusal):
                            self.assertIs(c, start)

    def test_n6_malformed_inputs_are_refusals(self):
        c = Composer()
        self.assertEqual(cm.step(None, event("send")), (None, Refusal("bad_input")))
        self.assertEqual(cm.step(c, "send"), (c, Refusal("bad_input")))
        self.assertEqual(cm.step(c, cm.Event("send", ["x"])), (c, Refusal("unknown_event")))
        self.assertEqual(cm.step(c, cm.Event(["send"])), (c, Refusal("unknown_event")))
        self.assertEqual(cm.step(c, event("send", "extra")), (c, Refusal("bad_arguments")))
        self.assertEqual(cm.step(c, event("text_edited")), (c, Refusal("bad_arguments")))
        self.assertEqual(cm.step(c, event("talk_toggle", "mouse")), (c, Refusal("bad_source")))
        broken = Composer(text=None, state="typing")
        self.assertIsInstance(cm.step(broken, event("send"))[1], Refusal)

    def test_n6_field_less_or_hostile_records_never_raise(self):
        c = Composer()
        bare = object.__new__(cm.Event)  # no name, no args
        self.assertEqual(cm.step(c, bare), (c, Refusal("internal")))
        unnamed = object.__new__(cm.Event)
        object.__setattr__(unnamed, "args", ())  # args but no name (args alone falls back to the class default ())
        self.assertEqual(cm.step(c, unnamed), (c, Refusal("internal")))

        class Raising(cm.Event):
            @property
            def name(self):
                raise RuntimeError("name")
        self.assertEqual(cm.step(c, object.__new__(Raising)), (c, Refusal("internal")))

        class BadClass:
            @property
            def __class__(self):
                raise RuntimeError("class")  # isinstance() propagates this
        bad = BadClass()
        self.assertEqual(cm.step(bad, event("send")), (bad, Refusal("internal")))
        self.assertEqual(cm.step(c, bad), (c, Refusal("internal")))
        empty = object.__new__(Composer)  # no fields at all
        out = cm.step(empty, event("send"))
        self.assertIs(out[0], empty)
        self.assertIsInstance(out[1], Refusal)
        self.assertFalse(hasattr(cm.view(c), "toggle_label"))


class StaticTest(unittest.TestCase):
    def test_n7_no_clock_thread_qt_or_io(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        allowed = {"__future__", "dataclasses", "math", "unicodedata"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertTrue({a.name.split(".")[0] for a in node.names} <= allowed, ast.unparse(node))
            elif isinstance(node, ast.ImportFrom):
                self.assertIn((node.module or "").split(".")[0], allowed, ast.unparse(node))
                self.assertEqual(node.level, 0)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, {"open", "exec", "eval", "compile", "__import__", "input", "print"})
        self.assertNotRegex(SOURCE.read_text(encoding="utf-8"), r"PySide6|QTimer|threading|import time")


if __name__ == "__main__":
    unittest.main()
