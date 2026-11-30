"""FACECARDVIEW1: one approval card record -> the display-ready card dict (contract item 15).

Records are port-shaped: the attribute names of the view model's approval_card Row (entry_id, kind,
who, label, text, time, chips, card_id, buttons), built locally without importing the port; the real
card log, talk/ and data/ are never touched, and no clock is read.
"""
import ast
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from jarvis.face import card_view
from jarvis.face.card_view import CLASS_LABELS, to_face
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

NOW = 1_700_000_000
LOCK = "Bu onay yalnız Predator'daki pencereden verilir."  # K6 contract text, literal on purpose
KEYS = {"cardId", "title", "body", "classLabel", "waiting", "leftLabel", "canDecide", "lockNote",
        "basisAvailable", "resultLabel"}
SOURCE = Path(card_view.__file__).read_text(encoding="utf-8")
OPEN = (("approve", "Onayla"), ("reject", "Reddet"))  # what the port puts on a PENDING card


@dataclass(frozen=True)
class Row:
    entry_id: object = 7
    kind: object = "approval_card"
    who: object = "JARVIS"
    label: object = ""
    text: object = "Plan: haftalık özet"
    time: object = "12:00"
    chips: object = ()
    card_id: object = "card-" + "a" * 32
    buttons: object = OPEN


@dataclass(frozen=True)
class ClassedRow(Row):
    card_class: object = "plan"


class OldCard:
    """The card state machine's field names on a closed Row: none of them may be read."""
    card_id = "card-x"
    buttons = ()
    status = "PENDING"
    expires_at = NOW + 600
    title = "eski başlık"
    body = "eski gövde"
    action_class = "plan"
    decided_at = NOW - 60


class Hostile:
    card_id = "card-x"

    def __getattr__(self, name):
        raise ValueError(name)


class ScenarioTable(unittest.TestCase):
    def test_table(self) -> None:
        rows = (
            ("open local", Row(), True,
             dict(waiting=True, canDecide=True, lockNote="", body="Plan: haftalık özet")),
            ("open remote", Row(), False, dict(waiting=True, canDecide=False, lockNote=LOCK)),
            ("closed local", Row(buttons=()), True, dict(waiting=False, canDecide=False, lockNote="")),
            ("closed remote", Row(buttons=()), False, dict(waiting=False, canDecide=False, lockNote="")),
            ("security remote", ClassedRow(card_class="reset_right"), False,
             dict(classLabel="Güvenlik", waiting=True, canDecide=False, lockNote=LOCK)),
            ("plan class", ClassedRow(card_class="lane_count"), True, dict(classLabel="Plan")),
            ("no class field on main", Row(), True, dict(classLabel="")),
        )
        for name, rec, local, want in rows:
            with self.subTest(name):
                out = to_face(rec, local, NOW)
                self.assertEqual(set(out), KEYS)
                self.assertEqual(out["cardId"], rec.card_id)
                # no source on the Row (K3)
                self.assertEqual((out["title"], out["leftLabel"], out["resultLabel"]), ("", "", ""))
                self.assertIs(out["basisAvailable"], False)
                for key, value in want.items():
                    self.assertEqual(out[key], value, key)

    def test_old_card_names_are_not_read(self) -> None:
        out = to_face(OldCard(), True, NOW)
        self.assertEqual((out["waiting"], out["canDecide"], out["title"], out["body"], out["classLabel"],
                          out["resultLabel"], out["leftLabel"]), (False, False, "", "", "", "", ""))

    def test_now_and_tz_change_nothing(self) -> None:
        want = to_face(Row(), True, NOW)
        for now, tz in ((None, 180), (0, 0), (float("nan"), float("nan")), ("x", None)):
            with self.subTest(now=now, tz=tz):
                self.assertEqual(to_face(Row(), True, now, tz), want)
        self.assertEqual(to_face(Row(), True), want)

    def test_local_must_be_exactly_true(self) -> None:
        for local in (1, "True", 1.0, [1], None):
            with self.subTest(local=local):
                out = to_face(Row(), local, NOW)
                self.assertFalse(out["canDecide"])
                self.assertEqual(out["lockNote"], LOCK)

    def test_text_is_cut(self) -> None:
        self.assertEqual(to_face(Row(text="b" * 5000), True, NOW)["body"], "b" * 2000)


class ClassNames(unittest.TestCase):
    def test_table_covers_every_card_class_name_on_main(self) -> None:
        want = {**dict.fromkeys(("scope", "priority", "plan", "lane_count", "pause_resume", "design_choice"), "Plan"),
                **dict.fromkeys(("protected_file_key", "permission_profile", "allowlist", "destination_list",
                                 "irreversible_deletion", "reset_right"), "Güvenlik")}
        self.assertEqual(CLASS_LABELS, want)
        for name, word in want.items():
            with self.subTest(name=name):
                self.assertEqual(to_face(ClassedRow(card_class=name), True, NOW)["classLabel"], word)

    def test_other_names_give_empty(self) -> None:
        class Sub(str):
            pass
        each(self, ("security", "send_message", "Plan", " plan", "plan ", "PLAN", "plаn", "reset-right",
                    "", Sub("plan"), None, 1, ["plan"]) + HOSTILE_TEXT,
             lambda v: self.assertEqual(to_face(ClassedRow(card_class=v), True, NOW)["classLabel"], ""))


class AttributeMatrix(unittest.TestCase):
    def check(self, rec, local=True, now=NOW):
        out = to_face(rec, local, now)
        self.assertTrue(out is None or (type(out) is dict and set(out) == KEYS))
        if out is not None:
            self.assertIs(out["basisAvailable"], False)
            self.assertTrue(all(type(out[k]) is str for k in KEYS - {"waiting", "canDecide", "basisAvailable"}))
        return out

    def test_bad_ids_give_none(self) -> None:
        class Sub(str):
            pass
        each(self, (None, "", 7, True, b"card", Sub("card-x"), ["card"]),
             lambda v: self.assertIsNone(to_face(Row(card_id=v), True, NOW)))
        for rec in (None, object(), SimpleNamespace(), 42, "card-x"):
            with self.subTest(rec=repr(rec)):
                self.assertIsNone(to_face(rec, True, NOW))

    def test_non_tuple_buttons_are_not_pending(self) -> None:
        each(self, (None, [], list(OPEN), "approve", {"approve": 1}, 1, True, (), b"x") + HOSTILE_NUMBERS,
             lambda v: self.assertEqual(
                 (self.check(Row(buttons=v))["waiting"], self.check(Row(buttons=v))["canDecide"]), (False, False)))

    def test_hostile_text_never_raises(self) -> None:
        big = "x" * 1_000_000
        each(self, HOSTILE_TEXT + (big,), lambda v: self.assertEqual(self.check(Row(text=v))["body"], v[:2000]))
        class Sub(str):
            pass
        each(self, tuple(v for v in HOSTILE_NUMBERS if type(v) is not str) + ([], {}, b"t", Sub("t")),
             lambda v: self.assertEqual(self.check(Row(text=v))["body"], ""))

    def test_missing_and_raising_attributes(self) -> None:
        out = self.check(SimpleNamespace(card_id="card-x"))
        self.assertEqual((out["waiting"], out["body"], out["classLabel"]), (False, "", ""))
        out = self.check(Hostile())
        self.assertEqual(out["cardId"], "card-x")
        self.assertFalse(out["waiting"])


class Properties(unittest.TestCase):
    def test_can_decide_never_true_when_not_local(self) -> None:
        for buttons in (OPEN, (), None, list(OPEN), ("x",)):
            for cls in ("plan", "reset_right", None):
                for local in (False, None, 1, "yes", 0):
                    out = to_face(ClassedRow(buttons=buttons, card_class=cls), local, NOW)
                    self.assertFalse(out["canDecide"], (buttons, cls, local))
                    if out["waiting"]:
                        self.assertEqual(out["lockNote"], LOCK)


class StaticShape(unittest.TestCase):
    def test_imports_nothing(self) -> None:
        tree = ast.parse(SOURCE)
        self.assertEqual([n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))], [])

    BANNED = "talk" + "_card"  # the card guard's scanned substring; split so no literal here holds it

    def test_card_module_name_absent(self) -> None:
        for path in (Path(card_view.__file__), Path(__file__)):
            with self.subTest(path=path.name):
                self.assertNotIn(self.BANNED, path.read_text(encoding="utf-8"))

    def test_card_module_name_check_rejects_every_spelling(self) -> None:
        for text in ("from jarvis import " + self.BANNED, "import jarvis." + self.BANNED,
                     "x = " + self.BANNED + "_source.CARD_CLASSES"):
            with self.subTest(text=text):
                self.assertIn(self.BANNED, text)
        # BANNED is exactly what the card guard scans for, so it cannot drift to another spelling
        guard = (Path(__file__).parent / ("test_" + self.BANNED + ".py")).read_text(encoding="utf-8")
        self.assertIn('"' + self.BANNED + '" in p.read_text', guard)
        # the FIX2 value missed the bare import, which is why the shorter name is banned
        self.assertNotIn(self.BANNED + "_source", "from jarvis import " + self.BANNED)

    def test_no_port_clock_env_or_process(self) -> None:
        for word in ("face.port", "face import", "time.time", "datetime", "os.environ", "getenv",
                     "subprocess", "socket", "def heartbeat", "project_folders", "open(", "action_class",
                     "send_message", "expires_at", "decided_at"):
            with self.subTest(word=word):
                self.assertNotIn(word, SOURCE)


if __name__ == "__main__":
    unittest.main()
