"""INPUT1: paced click / type / key behind an injected sender (fakes only, no real input)."""

import ast
import threading
import unittest
from pathlib import Path

from jarvis import ui_input
from jarvis.ui_input import KEYBOARD, KEYS, MAX_ACTIONS, MOUSE, Input, Refused
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]


class IntLike(int):
    pass


class FloatLike(float):
    pass


# every HOSTILE_NUMBERS value plus the 2**53 edges, subclasses and a bool; -0.0 is a usable time
HOSTILE_CLOCK = HOSTILE_NUMBERS + (2**53, -2**53, 2**53 + 1, -2**53 - 1, 1e300, -10**400, IntLike(5),
                                   FloatLike(5.0), b"1")


def usable_time(value):
    return type(value) in (int, float) and abs(value) <= 2**53  # NaN fails the compare


class Rig:
    """Fake clock (integer ms), sleep, sender, idle reader and screen; the real ctypes functions are never used."""

    def __init__(self, screen=(0, 0, 1920, 1080)):
        self.now_ms = 1_000_000
        self.last_input_ms = 0  # moment of the last input, user or ours
        self.user_at = []  # future user input moments, applied as the fake clock passes them
        self.sleeps = []
        self.sent = []
        self.sent_at = []
        self.screen = screen
        self.reply = None  # None: the sender reports every event inserted

    def clock(self):
        return self.now_ms / 1000

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now_ms += max(1, round(seconds * 1000))  # a float-residue sleep still moves time, so no endless loop
        for moment in [m for m in self.user_at if m <= self.now_ms]:
            self.user_at.remove(moment)
            self.last_input_ms = max(self.last_input_ms, moment)

    def idle(self):
        return self.now_ms - self.last_input_ms

    def sender(self, events):
        self.sent.append(events)
        self.sent_at.append(self.now_ms)
        self.last_input_ms = self.now_ms  # SendInput resets the idle tick like a user would
        return len(events) if self.reply is None else self.reply

    def metrics(self):
        return self.screen

    def make(self, **override):
        parts = dict(sender=self.sender, last_input_ms=self.idle, clock=self.clock, sleep=self.sleep,
                     metrics=self.metrics)
        parts.update(override)
        return Input(**parts)


class TestPacing(unittest.TestCase):
    def test_idle_user_first_action_goes_at_once(self):
        rig = Rig()
        self.assertIsNone(rig.make().key("enter"))
        self.assertEqual(rig.sleeps, [])
        self.assertEqual(len(rig.sent), 1)

    def test_back_to_back_actions_are_300_ms_apart(self):
        rig = Rig()
        actor = rig.make()
        for _ in range(5):
            self.assertIsNone(actor.key("tab"))
        gaps = [b - a for a, b in zip(rig.sent_at, rig.sent_at[1:])]
        self.assertEqual(gaps, [300] * 4)
        self.assertEqual(len(rig.sleeps), 4)
        for slept in rig.sleeps:
            self.assertAlmostEqual(slept, 0.3)

    def test_gap_already_partly_spent_sleeps_only_the_rest(self):
        rig = Rig()
        actor = rig.make()
        actor.click(10, 10)
        rig.now_ms += 200
        self.assertIsNone(actor.type_text("x"))
        self.assertEqual(len(rig.sleeps), 1)
        self.assertAlmostEqual(rig.sleeps[0], 0.1)
        self.assertEqual(rig.sent_at[1] - rig.sent_at[0], 300)

    def test_gap_long_past_needs_no_sleep(self):
        rig = Rig()
        actor = rig.make()
        actor.key("up")
        rig.now_ms += 1000
        actor.key("down")
        self.assertEqual(rig.sleeps, [])

    def test_recent_user_input_waits_until_5_s_quiet(self):
        rig = Rig()
        user = rig.last_input_ms = rig.now_ms - 1000
        self.assertIsNone(rig.make().click(5, 5))
        self.assertEqual(len(rig.sleeps), 1)
        self.assertAlmostEqual(rig.sleeps[0], 4.0)
        self.assertEqual(rig.sent_at, [user + 5000])

    def test_user_input_during_the_wait_is_re_read_and_waited_out(self):
        rig = Rig()
        start = rig.now_ms
        rig.last_input_ms = start - 1000
        rig.user_at = [start + 2000, start + 6500]
        self.assertIsNone(rig.make().key("escape"))
        self.assertEqual(rig.sent_at, [start + 6500 + 5000])
        self.assertGreater(len(rig.sleeps), 1)

    def test_user_input_inside_the_gap_sleep_starts_a_full_yield(self):
        rig = Rig()
        actor = rig.make()
        actor.key("left")
        rig.user_at = [rig.now_ms + 100]
        self.assertIsNone(actor.key("right"))
        self.assertEqual(rig.sent_at[1], rig.sent_at[0] + 100 + 5000)

    def test_our_own_input_is_not_mistaken_for_the_user(self):
        rig = Rig()
        actor = rig.make()
        actor.key("home")
        actor.key("end")
        self.assertEqual(rig.sent_at[1] - rig.sent_at[0], 300)

    def test_user_input_just_after_our_send_still_yields(self):
        rig = Rig()
        actor = rig.make()
        actor.key("home")
        rig.now_ms += 200
        rig.last_input_ms = rig.now_ms  # the user, 200 ms after our send
        actor.key("end")
        self.assertEqual(rig.sent_at[1] - (rig.sent_at[0] + 200), 5000)


class TestCap(unittest.TestCase):
    def test_sixty_actions_then_cap(self):
        rig = Rig()
        actor = rig.make()
        for i in range(MAX_ACTIONS):
            self.assertIsNone([actor.key, lambda _: actor.click(1, 1), actor.type_text][i % 3]("enter"), i)
        self.assertEqual(len(rig.sent), MAX_ACTIONS)
        for call in (lambda: actor.key("enter"), lambda: actor.click(1, 1), lambda: actor.type_text("a")):
            self.assertEqual(call(), Refused("cap"))
        self.assertEqual(len(rig.sent), MAX_ACTIONS)

    def test_failed_sends_count_toward_the_cap(self):
        rig = Rig()
        rig.reply = 0
        actor = rig.make()
        for _ in range(MAX_ACTIONS):
            self.assertEqual(actor.key("space"), Refused("sender"))
        rig.reply = None
        self.assertEqual(actor.key("space"), Refused("cap"))
        self.assertEqual(len(rig.sent), MAX_ACTIONS)

    def test_refused_arguments_do_not_count(self):
        rig = Rig()
        actor = rig.make()
        for _ in range(MAX_ACTIONS + 5):
            actor.key("nope")
        self.assertIsNone(actor.key("enter"))


class TestRefusals(unittest.TestCase):
    def assert_refused(self, rig, result, reason):
        self.assertEqual(result, Refused(reason))
        self.assertEqual(rig.sent, [])

    def test_coordinates_must_be_ints_on_the_virtual_screen(self):
        def check(value):
            for args in ((value, 1), (1, value)):
                rig = Rig()
                self.assert_refused(rig, rig.make().click(*args), "coordinates")
        each(self, HOSTILE_NUMBERS + (1.0, 2**64, -1, 1920, "", [1]), check)

    def test_edges_of_a_multi_monitor_screen(self):
        rig = Rig(screen=(-1920, -200, 3840, 1280))
        actor = rig.make()
        for x, y in ((-1920, -200), (1919, 1079)):
            self.assertIsNone(actor.click(x, y))
        for x, y in ((-1921, 0), (1920, 0), (0, -201), (0, 1080)):
            self.assertEqual(actor.click(x, y), Refused("coordinates"))
        self.assertEqual(len(rig.sent), 2)

    def test_bad_screen_metrics(self):
        def boom():
            raise OSError("no screen")

        def check(metrics):
            rig = Rig()
            self.assert_refused(rig, rig.make(metrics=metrics).click(1, 1), "metrics")
        each(self, (boom, lambda: None, lambda: (0, 0, 0, 1080), lambda: (0, 0, 1920, -1),
                    lambda: (0, 0, 1920), lambda: (0, 0, True, 1080), lambda: (0.0, 0, 1920, 1080),
                    lambda: (0, 0, 65537, 1080), lambda: (0, 0, 1920, 65537), lambda: (0, 0, 131072, 1080)), check)

    def test_unknown_key_names(self):
        def check(name):
            rig = Rig()
            self.assert_refused(rig, rig.make().key(name), "key")
        each(self, ("ENTER", "Enter", " enter", "f13", "win", "ctrl+alt+delete", "", "\x00") + HOSTILE_NUMBERS
             + HOSTILE_TEXT[:5], check)

    def test_every_table_key_is_accepted(self):
        rig = Rig()
        actor = rig.make()
        for name, vk in KEYS.items():
            self.assertIsNone(actor.key(name))
            self.assertEqual(rig.sent[-1], ((KEYBOARD, vk, 0, 0), (KEYBOARD, vk, 0, 2)))

    def test_text_type_size_and_control_characters(self):
        cases = {
            "text": (None, 1, b"abc", "", "a\ud800b", "a\udfffb", ["a"]),
            "text_size": ("a" * 4097, "ğ" * 2049, "A" * 100_000),
            "control": ("a\x07b", "\x1b[31m", "a\x7fb", "a\x85b", "a\x00b", "a\r\nb", "a\rb", "\x0b", "\x0c"),
        }
        for reason, values in cases.items():
            def check(value, reason=reason):
                rig = Rig()
                self.assert_refused(rig, rig.make().type_text(value), reason)
            each(self, values, check)

    def test_text_limits_that_pass(self):
        rig = Rig()
        actor = rig.make()
        for text in ("a" * 4096, "ğ" * 2048, "line\nnext\tcell", "İı çş"):
            self.assertIsNone(actor.type_text(text))
        self.assertEqual(len(rig.sent), 4)

    def test_hostile_text_never_raises(self):
        def check(text):
            rig = Rig()
            result = rig.make().type_text(text)
            self.assertTrue(result is None or isinstance(result, Refused))
            self.assertEqual(len(rig.sent), 1 if result is None else 0)
        each(self, HOSTILE_TEXT, check)

    def test_sender_failures(self):
        def boom(events):
            raise OSError("access denied")

        def check(sender):
            rig = Rig()
            self.assertEqual(rig.make(sender=sender).key("enter"), Refused("sender"))
        each(self, (boom, lambda e: 0, lambda e: 1, lambda e: 3, lambda e: None, lambda e: "2", lambda e: 2.0), check)

    def test_unreadable_idle_reader_refuses_without_sending(self):
        def boom():
            raise OSError("no session")

        def check(reader):
            rig = Rig()
            self.assert_refused(rig, rig.make(last_input_ms=reader).key("enter"), "idle")
        values = list(HOSTILE_NUMBERS) + [-1, 1.5, 2**32 + 1, -10**400, IntLike(5)]
        each(self, [boom] + [lambda v=v: v for v in values], check)

    def test_idle_reader_bound_passes_at_2_32(self):
        rig = Rig()
        self.assertIsNone(rig.make(last_input_ms=lambda: 2**32).key("enter"))
        self.assertEqual(len(rig.sent), 1)

    def test_hostile_clock_reads_refuse_without_sending(self):
        def check(value):
            rig = Rig()
            result = rig.make(clock=lambda: value).key("enter")
            if usable_time(value):
                self.assertIsNone(result)
            else:
                self.assert_refused(rig, result, "idle")
        each(self, HOSTILE_CLOCK, check)

    def test_hostile_clock_after_the_send_keeps_the_gap(self):
        def check(value):
            rig = Rig()
            calls = []

            def clock():  # read 1 is the wait, read 2 the post-send one; later reads are the rig's own
                calls.append(1)
                return value if len(calls) == 2 else rig.clock()
            actor = rig.make(clock=clock)
            first = actor.key("enter")
            if usable_time(value):
                self.assertIsNone(first)
                return
            self.assertEqual(first, Refused("idle"))
            self.assertEqual(len(rig.sent), 1)  # it did go out and counts
            self.assertIsNone(actor.key("enter"))
            gap = rig.sent_at[1] - rig.sent_at[0]
            self.assertGreaterEqual(gap, 300)  # gap kept from the pre-send read
            self.assertLess(gap, 1000)  # and our own send is still known as ours, not a 5 s user yield
        each(self, HOSTILE_CLOCK, check)

    def test_broken_clock_and_sleep(self):
        def boom(*_):
            raise RuntimeError("broken")

        rig = Rig()
        self.assert_refused(rig, rig.make(clock=boom).key("enter"), "idle")
        rig = Rig()
        self.assert_refused(rig, rig.make(clock=lambda: None).key("enter"), "idle")
        rig = Rig()
        rig.last_input_ms = rig.now_ms
        self.assert_refused(rig, rig.make(sleep=boom).key("enter"), "sleep")

    def test_clock_breaking_after_the_send_is_refused(self):
        rig = Rig()
        reads = iter([rig.clock()])
        actor = rig.make(clock=lambda: next(reads))  # one read for the wait, then StopIteration
        self.assertEqual(actor.key("enter"), Refused("idle"))
        self.assertEqual(len(rig.sent), 1)


class TestEvents(unittest.TestCase):
    def test_click_is_absolute_move_down_up_on_the_virtual_desk(self):
        rig = Rig(screen=(-100, 0, 201, 101))
        actor = rig.make()
        actor.click(-100, 0)
        actor.click(100, 100)
        flags = 0x0001 | 0x8000 | 0x4000
        self.assertEqual(rig.sent[0], ((MOUSE, 0, 0, flags), (MOUSE, 0, 0, flags | 2), (MOUSE, 0, 0, flags | 4)))
        self.assertEqual(rig.sent[1][0], (MOUSE, 65535, 65535, flags))

    def test_text_is_unicode_units_with_tab_and_newline_as_keys(self):
        rig = Rig()
        rig.make().type_text("ğ\t\n\U0001f600")
        self.assertEqual(rig.sent[0], (
            (KEYBOARD, 0, 0x011F, 4), (KEYBOARD, 0, 0x011F, 6),
            (KEYBOARD, 0x09, 0, 0), (KEYBOARD, 0x09, 0, 2),
            (KEYBOARD, 0x0D, 0, 0), (KEYBOARD, 0x0D, 0, 2),
            (KEYBOARD, 0, 0xD83D, 4), (KEYBOARD, 0, 0xD83D, 6),
            (KEYBOARD, 0, 0xDE00, 4), (KEYBOARD, 0, 0xDE00, 6),
        ))


    def test_pixel_round_trip_is_exact(self):
        """Every pixel: the sent coordinate maps back to it, both over size - 1 and over size / 65536."""
        for screen in ((0, 0, 1920, 1080), (-1366, -37, 1366, 768), (5, 7, 3840, 2160), (0, 0, 1, 1),
                       (0, 0, 65536, 1)):
            left, top, width, height = screen
            for axis, origin, size in ((0, left, width), (1, top, height)):
                wrong = []
                for i in range(size):
                    rig = Rig(screen=screen)
                    point = [left, top]
                    point[axis] = origin + i
                    rig.make().click(*point)
                    sent = rig.sent[0][0][1 + axis]
                    if sent * max(size - 1, 1) // 65535 != i or sent * size // 65536 != i:
                        wrong.append(i)
                with self.subTest(screen=screen, axis=axis):
                    self.assertEqual(wrong[:5], [])

    ACTIONS = {"click": lambda a: a.click(1, 1), "type_text": lambda a: a.type_text("a"),
               "key": lambda a: a.key("enter")}

    def test_two_threads_do_not_interleave_input(self):
        """The first action is held inside the sender by a barrier; a second one is refused at once, not queued."""
        for first in self.ACTIONS:
            for second in self.ACTIONS:
                with self.subTest(first=first, second=second):
                    rig, calls, results = Rig(), [], []
                    gate = threading.Barrier(2, timeout=30)  # the timeout only ends a broken run

                    def sender(events):
                        calls.append(events)
                        if len(calls) == 1:
                            gate.wait()  # the first action is inside
                            gate.wait()  # the second caller has its answer
                        return rig.sender(events)

                    actor = rig.make(sender=sender)
                    thread = threading.Thread(target=lambda: results.append(self.ACTIONS[first](actor)), daemon=True)
                    thread.start()
                    gate.wait()
                    refused = self.ACTIONS[second](actor)
                    gate.wait()
                    thread.join(30)
                    self.assertEqual(refused, Refused("busy"))
                    self.assertEqual(results, [None])
                    self.assertEqual(len(calls), 1)
                    self.assertIsNone(self.ACTIONS[second](actor))  # free again
                    self.assertEqual(len(calls), 2)

    def test_token_is_back_after_a_sender_that_raises(self):
        for name, action in self.ACTIONS.items():
            for error, kept in ((OSError("denied"), True), (KeyboardInterrupt(), False)):
                with self.subTest(action=name, error=type(error).__name__):
                    rig, errors = Rig(), [error]

                    def sender(events):
                        if errors:
                            raise errors.pop()
                        return rig.sender(events)

                    actor = rig.make(sender=sender)
                    if kept:
                        self.assertEqual(action(actor), Refused("sender"))
                    else:  # not an Exception, so it passes through the action
                        with self.assertRaises(KeyboardInterrupt):
                            action(actor)
                    self.assertIsNone(action(actor))
                    self.assertEqual(len(rig.sent), 1)

    def test_callback_that_calls_its_own_input_is_refused(self):
        rig, inner = Rig(), []

        def metrics():
            inner.append(actor.key("enter"))
            return rig.screen

        actor = rig.make(metrics=metrics)
        self.assertIsNone(actor.click(1, 1))
        self.assertEqual(inner, [Refused("busy")])
        self.assertEqual(len(rig.sent), 1)


class TestStatic(unittest.TestCase):
    NAMES = {"SendInput", "GetLastInputInfo"}

    def test_only_the_two_real_functions_use_the_input_calls(self):
        """SPECGUARD: every SendInput / GetLastInputInfo use in jarvis/ (attribute, name or exact string)."""
        found = set()
        for path in sorted((ROOT / "jarvis").rglob("*.py")):
            tree = ast.parse(path.read_bytes())
            for func in [None] + [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
                body = tree if func is None else func
                for node in ast.walk(body):
                    name = (node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name)
                            else node.value if isinstance(node, ast.Constant) else None)
                    if name in self.NAMES:
                        found.add((path.relative_to(ROOT).as_posix(), func and func.name, name))
        uses = {(p, f, n) for p, f, n in found if f is not None}
        self.assertEqual(uses, {("jarvis/ui_input.py", "send_input", "SendInput"),
                                ("jarvis/ui_input.py", "last_input_ms", "GetLastInputInfo")})
        self.assertEqual({(p, n) for p, f, n in found}, {(p, n) for p, f, n in uses})

    def test_imports_are_stdlib_only(self):
        tree = ast.parse(Path(ui_input.__file__).read_text(encoding="utf-8"))
        names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertLessEqual(names, {"__future__", "ctypes", "dataclasses", "typing", "unicodedata"})

    def test_nothing_real_is_wired_by_default(self):
        tree = ast.parse(Path(ui_input.__file__).read_text(encoding="utf-8"))
        init = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "__init__")
        self.assertEqual(init.args.defaults, [])
        self.assertEqual(sorted(a.arg for a in init.args.args),
                         ["clock", "last_input_ms", "metrics", "self", "sender", "sleep"])


if __name__ == "__main__":
    unittest.main()
