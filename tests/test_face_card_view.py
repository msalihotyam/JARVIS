"""FACECARDVIEW1: one approval card record -> the display-ready card dict (contract item 15).

Records are local stand-ins with the same field names and status words as the card state
machine's Card; the real card log, talk/ and data/ are never touched, and no clock is read.
"""
import ast
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from jarvis.face import card_view
from jarvis.face.card_view import LOCK_NOTE, to_face
from jarvis.face.timefmt import clock, left
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

NOW = 1_700_000_000
KEYS = {"cardId", "title", "body", "classLabel", "waiting", "leftLabel", "canDecide", "lockNote",
        "basisAvailable", "resultLabel"}
SOURCE = Path(card_view.__file__).read_text(encoding="utf-8")


@dataclass(frozen=True)
class Rec:
    card_id: object = "card-" + "a" * 32
    status: object = "PENDING"
    expires_at: object = NOW + 600
    title: object = "Plan: haftalık özet"
    body: object = "Ayrıntı"
    action_class: object = "plan"
    decided_at: object = None


class Hostile:
    card_id = "card-x"

    @property
    def status(self):
        raise RuntimeError("boom")

    def __getattr__(self, name):
        raise ValueError(name)


class ScenarioTable(unittest.TestCase):
    def test_table(self) -> None:
        done = NOW - 60
        rows = (
            ("plan pending local", Rec(), True,
             dict(classLabel="Plan", waiting=True, leftLabel=left(NOW + 600, NOW), canDecide=True,
                  lockNote="", resultLabel="")),
            ("plan pending remote", Rec(), False,
             dict(classLabel="Plan", waiting=True, canDecide=False, lockNote=LOCK_NOTE, resultLabel="")),
            ("security pending remote", Rec(action_class="security"), False,
             dict(classLabel="Güvenlik", waiting=True, canDecide=False, lockNote=LOCK_NOTE)),
            ("approved", Rec(status="APPROVED", decided_at=done), True,
             dict(waiting=False, canDecide=False, lockNote="", leftLabel="",
                  resultLabel="Onaylandı · " + clock(done, 180))),
            ("rejected", Rec(status="REJECTED", decided_at=done), False,
             dict(waiting=False, canDecide=False, lockNote="", resultLabel="Reddedildi · " + clock(done, 180))),
            ("expired", Rec(status="EXPIRED"), True,
             dict(waiting=False, canDecide=False, resultLabel="Süresi doldu, ret sayıldı")),
            ("pending past expiry", Rec(expires_at=NOW - 1), True,
             dict(waiting=False, canDecide=False, lockNote="", resultLabel="Süresi doldu, ret sayıldı")),
            ("expiry equal to now", Rec(expires_at=NOW), True, dict(waiting=False, canDecide=False)),
            ("no expiry", Rec(expires_at=None), True,
             dict(waiting=True, leftLabel="", canDecide=True, resultLabel="")),
            ("unknown outcome", Rec(status="LOST"), True, dict(waiting=False, resultLabel="")),
            ("unknown class", Rec(action_class="nope"), True, dict(classLabel="")),
            ("message class", Rec(action_class="send_message"), True, dict(classLabel="Mesaj")),
        )
        for name, rec, local, want in rows:
            with self.subTest(name):
                out = to_face(rec, local, NOW)
                self.assertEqual(set(out), KEYS)
                self.assertIs(out["basisAvailable"], False)
                self.assertEqual(out["cardId"], rec.card_id)
                for key, value in want.items():
                    self.assertEqual(out[key], value, key)

    def test_tz_is_used_and_bad_tz_does_not_raise(self) -> None:
        rec = Rec(status="APPROVED", decided_at=0)
        self.assertEqual(to_face(rec, True, NOW, tz=0)["resultLabel"], "Onaylandı · 00:00")
        self.assertEqual(to_face(rec, True, NOW)["resultLabel"], "Onaylandı · 03:00")
        self.assertIsInstance(to_face(rec, True, NOW, tz=float("nan")), dict)

    def test_local_must_be_exactly_true(self) -> None:
        for local in (1, "True", 1.0, [1], None):
            with self.subTest(local=local):
                out = to_face(Rec(), local, NOW)
                self.assertFalse(out["canDecide"])
                self.assertEqual(out["lockNote"], LOCK_NOTE)

    def test_unknown_now_with_known_expiry_is_not_waiting(self) -> None:
        out = to_face(Rec(), True, None)
        self.assertFalse(out["waiting"])
        self.assertFalse(out["canDecide"])
        self.assertEqual(out["resultLabel"], "")

    def test_text_is_cut(self) -> None:
        out = to_face(Rec(title="t" * 500, body="b" * 5000), True, NOW)
        self.assertEqual(out["title"], "t" * 200)
        self.assertEqual(out["body"], "b" * 2000)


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
             lambda v: self.assertIsNone(to_face(Rec(card_id=v), True, NOW)))
        for rec in (None, object(), SimpleNamespace(), 42, "card-x"):
            with self.subTest(rec=repr(rec)):
                self.assertIsNone(to_face(rec, True, NOW))

    def test_hostile_times_never_raise(self) -> None:
        values = HOSTILE_NUMBERS + (10**400, -1, 4102444801, float("inf"))
        each(self, values, lambda v: self.check(Rec(expires_at=v)))
        each(self, values, lambda v: self.check(Rec(status="APPROVED", decided_at=v)))
        each(self, values, lambda v: self.check(Rec(), now=v))
        for flag in (True, False):
            with self.subTest(bool_time=flag):
                self.assertEqual(self.check(Rec(status="APPROVED", decided_at=flag))["resultLabel"], "Onaylandı")
                self.assertEqual(self.check(Rec(expires_at=flag))["leftLabel"], "")

    def test_hostile_text_never_raises(self) -> None:
        big = "x" * 1_000_000
        each(self, HOSTILE_TEXT + (big,), lambda v: self.check(Rec(title=v, body=v, action_class=v, status=v)))
        out = self.check(Rec(title=big, body=big))
        self.assertEqual((len(out["title"]), len(out["body"])), (200, 2000))
        each(self, HOSTILE_NUMBERS + ([], {}), lambda v: self.assertEqual(
            self.check(Rec(title=v, body=v, action_class=v))["title"], "" if type(v) is not str else v[:200]))

    def test_missing_and_raising_attributes(self) -> None:
        out = self.check(SimpleNamespace(card_id="card-x"))
        self.assertEqual((out["waiting"], out["resultLabel"], out["title"]), (False, "", ""))
        out = self.check(Hostile())
        self.assertEqual(out["cardId"], "card-x")
        self.assertFalse(out["waiting"])


class Properties(unittest.TestCase):
    def test_can_decide_never_true_when_not_local(self) -> None:
        for status in ("PENDING", "APPROVED", "REJECTED", "EXPIRED", "", None):
            for expiry in (None, NOW - 5, NOW, NOW + 5, float("nan"), True):
                for now in (NOW, None, 0, 4102444800):
                    for local in (False, None, 1, "yes", 0):
                        out = to_face(Rec(status=status, expires_at=expiry), local, now)
                        self.assertFalse(out["canDecide"], (status, expiry, now, local))
                        if out["waiting"]:
                            self.assertEqual(out["lockNote"], LOCK_NOTE)


class StaticShape(unittest.TestCase):
    def test_imports_only_timefmt(self) -> None:
        found = []
        for node in ast.walk(ast.parse(SOURCE)):
            if isinstance(node, ast.Import):
                found += [(a.name, None) for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                found.append((node.module, {a.name for a in node.names}))
        self.assertEqual(found, [("jarvis.face.timefmt", {"clock", "left"})])

    def test_no_port_clock_env_or_process(self) -> None:
        for word in ("face.port", "face import", "time.time", "datetime", "os.environ", "getenv",
                     "subprocess", "socket", "def heartbeat", "project_folders", "open("):
            with self.subTest(word=word):
                self.assertNotIn(word, SOURCE)


if __name__ == "__main__":
    unittest.main()
