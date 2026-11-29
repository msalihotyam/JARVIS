"""N6FUSE1: work fuse across works; only the operator closes it."""

import ast
import dataclasses
import json
import random
import unicodedata
import unittest
from pathlib import Path

from jarvis import work_fuse as wf
from jarvis.work_fuse import Refused, State
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "jarvis" / "work_fuse.py"
CLOSED = State(count=0, open=False, opened_at=None, reason="", last_reset=None)
# built with chr() so this source file stays ASCII (no trojan-source characters)
RLO, ZWSP, BOM, CGJ = chr(0x202E), chr(0x200B), chr(0xFEFF), chr(0x034F)


class Store:
    """In-memory store port; the mapping round-trips through JSON like a file would."""

    def __init__(self, text=None, load=None, save="ok", raises=()):
        self.text, self.load_answer, self.save_answer, self.raises = text, load, save, raises
        self.saved = []

    def load(self):
        if "load" in self.raises:
            raise OSError("load boom")
        if self.load_answer is not None:
            return self.load_answer
        return ("missing", None) if self.text is None else ("ok", json.loads(self.text))

    def save(self, mapping):
        self.saved.append(mapping)
        if "save" in self.raises:
            raise OSError("save boom")
        if self.save_answer == "ok":
            self.text = json.dumps(mapping, allow_nan=False)
        return self.save_answer


def stored(**over):
    base = {"v": 1, "count": 0, "open": False, "opened_at": None, "reason": "", "last_reset": None}
    base.update(over)
    return base


def unreadable(threshold=3):
    return State(count=threshold, open=True, opened_at=None, reason="unreadable", last_reset=None)


def opened(store, threshold=3):
    for i in range(threshold):
        wf.record(store, "fail", i, threshold)
    assert wf.read(store, threshold).open
    return store


class StorePortTests(unittest.TestCase):
    """Acceptance 1: the store is injected; load/save answers drive everything."""

    def test_missing_ok_failed_answers(self):
        self.assertEqual(wf.read(Store()), CLOSED)
        self.assertEqual(wf.read(Store(load=("ok", stored(count=2)))).count, 2)
        self.assertEqual(wf.read(Store(load=("failed", None))), unreadable())

    def test_save_answer_other_than_ok_is_failed(self):
        for answer in ("failed", "OK", None, True, 1, ("ok",)):
            with self.subTest(answer=answer):
                self.assertEqual(wf.record(Store(save=answer), "pass", 1).reason, "save_failed")


class StateFormTests(unittest.TestCase):
    """Acceptance 2: frozen State; stored form is exactly the six keys."""

    def test_state_is_frozen(self):
        with self.assertRaises(dataclasses.FrozenInstanceError):
            CLOSED.open = True
        with self.assertRaises(dataclasses.FrozenInstanceError):
            Refused("x").reason = "y"

    def test_stored_form(self):
        store = Store()
        wf.record(store, "fail", 7)
        self.assertEqual(store.saved[-1], stored(count=1))
        wf.record(store, "fail", 8)
        wf.record(store, "blocked", 9)
        self.assertEqual(store.saved[-1], stored(count=3, open=True, opened_at=9, reason="threshold"))
        wf.reset(store, "operator", "checked", 10)
        self.assertEqual(store.saved[-1], stored(last_reset={"by": "operator", "at": 10, "note": "checked"}))
        self.assertEqual(wf.read(store).last_reset, {"by": "operator", "at": 10, "note": "checked"})


class ReadTests(unittest.TestCase):
    """Acceptance 3: missing -> closed default; anything unreadable -> open."""

    def test_missing_default(self):
        self.assertEqual(wf.read(Store(), 5), CLOSED)

    def test_unreadable_cases(self):
        cases = [stored(extra=1), {"v": 1}, stored(count=True), stored(count=-1), stored(v=2),
                 stored(v=True), stored(count=1.0), stored(open="no"), stored(reason=None)]
        for data in cases:
            with self.subTest(data=data):
                self.assertEqual(wf.read(Store(load=("ok", data)), 4), unreadable(4))
        self.assertEqual(wf.read(Store(load=("failed", None)), 7), unreadable(7))

    def test_valid_round_trip(self):
        data = stored(count=4, open=True, opened_at=2.5, reason="threshold",
                      last_reset={"by": "operator", "at": 1, "note": "n"})
        self.assertEqual(wf.read(Store(json.dumps(data))),
                         State(count=4, open=True, opened_at=2.5, reason="threshold",
                               last_reset={"by": "operator", "at": 1, "note": "n"}))


class RecordTests(unittest.TestCase):
    """Acceptance 4: counting, opening at threshold, cap, save failure."""

    def test_closed_pass_zeroes_and_fail_counts(self):
        store = Store()
        self.assertEqual(wf.record(store, "fail", 1).count, 1)
        self.assertEqual(wf.record(store, "blocked", 2).count, 2)
        self.assertEqual(wf.record(store, "pass", 3), CLOSED)

    def test_opens_at_threshold(self):
        for i, threshold in enumerate((1, 2)):
            with self.subTest(threshold=threshold):
                store = Store()
                for n in range(threshold - 1):
                    self.assertFalse(wf.record(store, "fail", n, threshold).open)
                got = wf.record(store, "blocked", 50 + i, threshold)
                self.assertEqual(got, State(count=threshold, open=True, opened_at=50 + i,
                                            reason="threshold", last_reset=None))

    def test_open_pass_changes_nothing_and_fail_caps(self):
        store = opened(Store())
        before = wf.read(store)
        self.assertEqual(wf.record(store, "pass", 99), before)
        store = Store(json.dumps(stored(count=999, open=True, opened_at=1, reason="threshold")))
        self.assertEqual(wf.record(store, "fail", 2).count, 1000)
        self.assertEqual(wf.record(store, "blocked", 3).count, 1000)
        self.assertEqual(wf.read(store).opened_at, 1)
        store = Store(json.dumps(stored(count=5000, open=True, opened_at=1, reason="threshold")))
        self.assertEqual(wf.record(store, "fail", 4).count, 1000)

    def test_save_failed_returns_open(self):
        for raises, answer in (((), "failed"), (("save",), "ok")):
            with self.subTest(raises=raises):
                got = wf.record(Store(save=answer, raises=raises), "pass", 42)
                self.assertEqual(got, State(count=0, open=True, opened_at=42, reason="save_failed",
                                            last_reset=None))
        store = opened(Store())
        store.save_answer = "failed"
        got = wf.record(store, "fail", 77)
        self.assertEqual((got.open, got.reason, got.opened_at), (True, "save_failed", 2))


class AllowedTests(unittest.TestCase):
    """Acceptance 5: allowed only when read gives a closed state."""

    def test_allowed(self):
        self.assertTrue(wf.allowed(Store()))
        self.assertTrue(wf.allowed(Store(json.dumps(stored(count=2)))))
        self.assertFalse(wf.allowed(opened(Store())))
        self.assertFalse(wf.allowed(Store(load=("failed", None))))
        self.assertFalse(wf.allowed(Store(), threshold=0))


class ResetTests(unittest.TestCase):
    """Acceptance 6: operator only, cleaned 1..200 note, io failure is not a reset."""

    def test_reset_closes(self):
        store = opened(Store())
        got = wf.reset(store, "operator", "  looked \t at\nit  ", 5)
        self.assertEqual(got, State(count=0, open=False, opened_at=None, reason="",
                                    last_reset={"by": "operator", "at": 5, "note": "looked at it"}))
        self.assertTrue(wf.allowed(store))

    def test_actor_refused(self):
        class Sub(str):
            pass
        for actor in ("bot", "auto", "Operator", "", None, True, "operator ", "OPERATOR",
                      Sub("operator"), b"operator"):
            with self.subTest(actor=actor):
                store = opened(Store())
                self.assertEqual(wf.reset(store, actor, "note", 1), Refused("actor"))
                self.assertFalse(wf.allowed(store))

    def test_note_cleaning(self):
        got = wf.reset(Store(), "operator", "a" + RLO + "b" + ZWSP + "c" + BOM + "d\x07e" + CGJ + "f", 1)
        self.assertEqual(got.last_reset["note"], "abcdef")
        self.assertEqual(wf.reset(Store(), "operator", "x" * 200, 1).last_reset["note"], "x" * 200)
        for note in ("", "   ", ZWSP + RLO + BOM, "\x00\x07", "x" * 201, None, 1, b"x", ["x"]):
            with self.subTest(note=repr(note)[:40]):
                store = opened(Store())
                self.assertEqual(wf.reset(store, "operator", note, 1), Refused("note"))
                self.assertFalse(wf.allowed(store))

    def test_save_failed_is_not_a_reset(self):
        for raises, answer in (((), "failed"), (("save",), "ok"), ((), None)):
            with self.subTest(raises=raises, answer=answer):
                store = opened(Store())
                store.save_answer, store.raises = answer, raises
                self.assertEqual(wf.reset(store, "operator", "fix", 9), Refused("io"))
                self.assertFalse(wf.allowed(store))


class SequenceTests(unittest.TestCase):
    """Acceptance 7 + negative 1: nothing but an operator reset closes the fuse."""

    def test_sequence_table(self):
        store = Store()
        table = [("fail", False, 1), ("fail", False, 2), ("pass", False, 0),
                 ("fail", False, 1), ("fail", False, 2), ("fail", True, 3)]
        for now, (outcome, is_open, count) in enumerate(table):
            got = wf.record(store, outcome, now)
            self.assertEqual((got.open, got.count), (is_open, count), (now, outcome))
        self.assertEqual(wf.read(store).opened_at, 5)
        for now in range(10, 20):
            self.assertTrue(wf.record(store, "pass", now).open)
            self.assertFalse(wf.allowed(store))
        for actor in ("bot", "auto", "Operator", "", None, True):
            self.assertEqual(wf.reset(store, actor, "x", 30), Refused("actor"))
            self.assertFalse(wf.allowed(store))
        self.assertFalse(wf.reset(store, "operator", "ok", 31).open)
        self.assertTrue(wf.allowed(store))

    def test_no_expiry_by_time_or_threshold(self):
        store = opened(Store())
        for now in (10**9, 10**400, -0.0, 1e300):
            wf.record(store, "pass", now)
        for threshold in range(1, 11):
            self.assertFalse(wf.allowed(store, threshold))


class StoreFaultTests(unittest.TestCase):
    """Negative 2: unreadable never yields a closed state; nothing raises."""

    MALFORMED = (
        [], "text", stored(extra=1), {k: v for k, v in stored().items() if k != "reason"},
        stored(v=2), stored(v="1"), stored(count=True), stored(count=-1), stored(count="0"),
        stored(open=0), stored(opened_at="now"), stored(opened_at=float("nan")), stored(reason=1),
        stored(last_reset={"by": "bot", "at": 1, "note": "x"}), stored(last_reset={"by": "operator", "at": 1}),
        stored(last_reset={"by": "operator", "at": True, "note": "x"}), stored(last_reset="operator"),
    )

    def assert_held(self, store):
        self.assertTrue(wf.read(store).open)
        self.assertFalse(wf.allowed(store))
        for outcome in ("pass", "fail", "blocked", "pass"):
            self.assertTrue(wf.record(store, outcome, 1).open)
        self.assertFalse(wf.allowed(store))

    def test_load_faults(self):
        no_load = Store()
        no_load.load = None  # a store whose load is not callable
        stores = [Store(load=("failed", None)), Store(raises=("load",)), Store(text="{"), Store(load=("ok",)),
                  Store(load=["ok", stored()]), Store(load=("missing", {})), Store(load=("OK", stored())), no_load]
        each(self, stores, self.assert_held)
        for bad in (None, object(), 1):
            self.assertFalse(wf.allowed(bad))
            self.assertTrue(wf.record(bad, "pass", 1).open)

    def test_malformed_mappings(self):
        each(self, self.MALFORMED, lambda data: self.assert_held(Store(load=("ok", data))))

    def test_hostile_json(self):
        def check(text):
            try:
                data = json.loads(text)
            except Exception:  # noqa: BLE001 - unparsable text is handed over raw
                data = text
            self.assert_held(Store(load=("ok", data)))
        each(self, HOSTILE_JSON + (deep_json(),), check)

    def test_save_faults_at_record_and_reset(self):
        for raises, answer in (((), "failed"), (("save",), "ok")):
            store = Store(save=answer, raises=raises)
            self.assertTrue(wf.record(store, "pass", 1).open)
            store = opened(Store())
            store.save_answer, store.raises = answer, raises
            self.assertEqual(wf.reset(store, "operator", "x", 1), Refused("io"))
            self.assertFalse(wf.allowed(store))


class PropertyTests(unittest.TestCase):
    """Negative 3: random sequences without reset; once not allowed, never allowed again."""

    def test_once_open_stays_open(self):
        rng = random.Random(6061)  # fixed seed: deterministic
        for run in range(200):
            threshold = rng.randint(1, 10)
            store, was_open = Store(), False
            for step in range(rng.randint(1, 60)):
                store.save_answer = "ok" if rng.random() > 0.1 else "failed"
                outcome = rng.choice(("pass", "fail", "blocked", "pass", "bogus"))
                got = wf.record(store, outcome, rng.choice((step, step + 0.5, -step)), threshold)
                self.assertIsInstance(got, State if outcome != "bogus" else Refused)
                now_open = not wf.allowed(store, threshold)
                if was_open:
                    self.assertTrue(now_open, (run, step))
                was_open = was_open or now_open


class TypeMatrixTests(unittest.TestCase):
    """Negative 4: outcome, now, threshold and note types; nothing raises, nothing is saved."""

    def test_outcome(self):
        def check(value):
            store = Store()
            self.assertEqual(wf.record(store, value, 1), Refused("outcome"))
            self.assertEqual(store.saved, [])
        each(self, HOSTILE_TEXT + HOSTILE_NUMBERS + ("PASS", " pass", "fail\n", b"pass", ["pass"], 0), check)

    def test_now(self):
        valid = {repr(-0.0), repr(10**400)}

        def check(value):
            if repr(value) in valid:
                self.assertIsInstance(wf.record(Store(), "fail", value), State)
                self.assertIsInstance(wf.reset(Store(), "operator", "x", value), State)
                return
            store = Store()
            self.assertEqual(wf.record(store, "fail", value), Refused("now"))
            self.assertEqual(wf.reset(store, "operator", "x", value), Refused("now"))
            self.assertEqual(store.saved, [])
        each(self, HOSTILE_NUMBERS + (1j, [1], "now", b"1"), check)

    def test_threshold(self):
        def check(value):
            store = Store()
            self.assertEqual(wf.record(store, "fail", 1, value), Refused("threshold"))
            self.assertEqual(store.saved, [])
            self.assertFalse(wf.allowed(store, value))
            self.assertTrue(wf.read(store, value).open)
        each(self, HOSTILE_NUMBERS + (0, 11, -1, 3.0, "3", [3]), check)

    def test_note(self):
        self.assertEqual(wf.reset(Store(), "operator", "a" + chr(0x202A) + "b", 1).last_reset["note"], "ab")
        self.assertEqual(wf.reset(Store(), "operator", "a\r\nX-Injected: 1", 1).last_reset["note"],
                         "a X-Injected: 1")

        def check(value):
            got = wf.reset(Store(), "operator", value, 1)
            if got == Refused("note"):
                return
            note = got.last_reset["note"]
            self.assertTrue(1 <= len(note) <= 200)
            self.assertEqual(note, " ".join(note.split()))
            for ch in note:
                self.assertNotIn(unicodedata.category(ch), ("Cc", "Cf", "Cs"))
                self.assertNotIn(ord(ch), wf._IGNORABLE)
        each(self, HOSTILE_TEXT + HOSTILE_NUMBERS + ("\u2028x\u2029", "\x85", "x" * 201), check)


class StaticTests(unittest.TestCase):
    """Negative 5: only read's default and reset close; no clock, file, network or process use."""

    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))

    def test_imports(self):
        names = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        self.assertLessEqual(names, {"dataclasses", "math", "re", "unicodedata"})

    def test_no_file_network_or_eval(self):
        banned = {"open", "eval", "exec", "__import__", "compile", "getattr", "globals"}
        # Load context only: the State field "open: bool" is a Store target, not the builtin.
        used = {n.id for n in ast.walk(self.tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        self.assertEqual(used & banned, set())
        text = SOURCE.read_text(encoding="utf-8")
        for word in ("def heartbeat", "project_folders", "subprocess", "socket", "urllib", "pathlib",
                     "datetime", "import time", "environ", "jarvis.face"):
            self.assertNotIn(word, text)

    def test_only_read_and_reset_set_open_false(self):
        closers = set()
        for func in ast.walk(self.tree):
            if isinstance(func, ast.FunctionDef):
                for node in ast.walk(func):
                    if (isinstance(node, ast.keyword) and node.arg == "open"
                            and isinstance(node.value, ast.Constant) and node.value.value is False):
                        closers.add(func.name)
        self.assertEqual(closers, {"read", "reset"})
        # every other open= is a constant True or the decoded stored value; nothing computes "closed"
        keywords = [n for n in ast.walk(self.tree) if isinstance(n, ast.keyword) and n.arg == "open"]
        for node in keywords:
            ok = isinstance(node.value, ast.Constant) or (
                isinstance(node.value, ast.Name) and node.value.id == "is_open")
            self.assertTrue(ok, ast.dump(node))
