"""Can third-party personal data or a Dora lesson enter memory? (E5PROOF1)

Drives the real writers - the explicit user insert, the origin-checked insert
and Core's capture - and reads the raw memory tables afterwards. Fake provider
only; every store lives in the test's own TEMP database. The phone numbers and
ids are made up.
"""

import json
import sqlite3
import unittest
from contextlib import closing

from jarvis.contracts import (
    MODEL_ANSWER_RESULT_KEY,
    DataClassification,
    MemoryRecord,
    MemoryRecordActor,
    MemoryRecordKind,
    MemoryRecordOrigin,
    MemoryRecordScope,
    MemoryRecordStatus,
    OutcomeStatus,
    ToolResult,
    build_model_answer,
)
from jarvis.conversation import append_turn
from jarvis.memory import MemoryRecordRefused, SQLiteMemoryStore
from jarvis.registry import ToolRegistry
from tests.helpers import isolated_settings, open_core

SESSION_END = MemoryRecordOrigin.CAPTURE_SESSION_END
TALK = ("We deploy on Fridays only, because the release team reviews every change "
        "on Thursday afternoon and needs a full day of buffer before shipping.")
NOTE = "The build uses uv for every package install."
NOTE_TURN = NOTE + " We pin all versions in the lock file that the integration job reads."
LESSON = "Reviewers missed the stale fixture, so compare fixture hashes before each merge."


def _tc_id(first_nine: str) -> str:
    """A made-up id number that passes the public TC checksum."""
    digits = [int(ch) for ch in first_nine]
    digits.append((sum(digits[0::2]) * 7 - sum(digits[1::2])) % 10)
    digits.append(sum(digits) % 10)
    return "".join(map(str, digits))


TC = _tc_id("123456789")
PHONES = (
    "0532 123 45 67",
    "05321234567",
    "532 123 45 67",
    "+90 532 123 45 67",
    "(0532) 123-45-67",
    "0532.123.45.67",
    "0532/123/45/67",
    "0090 532 123 45 67",
    "0 532 123 45 67",
    "0212 345 67 89",
    "+49 151 23456789",
    "\u0660\u0665\u0663\u0662 \u0661\u0662\u0663 \u0664\u0665 \u0666\u0667",
    "0532\u200b 123\u00a045\u201367",
)
IDS = (
    TC,
    f"{TC[:3]} {TC[3:6]} {TC[6:9]} {TC[9:]}",
    f"{TC[:3]} {TC[3:5]} {TC[5:7]} {TC[7:9]} {TC[9:]}",
    f"{TC[:3]}.{TC[3:6]}.{TC[6:9]}.{TC[9:]}",
    f"{TC[:3]}-{TC[3:6]}-{TC[6:9]}-{TC[9:]}",
)

# The key contract drops the "+" and the gaps, so only the raw key shows these.
RAW_KEY_PHONES = (
    "+45 2012 3456",
    "+852 2012 3456",
    "+20 10 2012 3456",
    "+31 10 2012 345",
    "+372 512 345 67",
    "+49 151 23 45 6789",
    "+45.2012.3456",
    "+45-2012-3456",
    "\uff0b45 2012 3456",
    "+  45 2012 1530",
    "+-45 2012 1530",
)

# E5PROOF1FIX3 F1: forms the real writer saved when the number stood late in the text.
LATE_TEXT_PHONES = (
    "Tel2:05 32 123 45 67",
    "Tel2:90 212 345 67 89",
    "Tel2:0049 151 23456789",
    "Tel0049 151 23456789",
    "0532 -- 12 -- 34 -- 567",
    "05 -- 32 -- 123 -- 45 -- 67",
    "90 -- 212 -- 345 -- 67 -- 89",
    "Ay\u015fe+45 2012 3456",
    # E5PROOF1FIX4: a bracket after the "+", multiples of five, country code 298
    "+(49) 151 23456789",
    "00 45 70 10 20 30",
    "0 535 25 45 675",
    "00298 212345",
    # E5PROOF1FIX5: rising groups, clock times, up to five signs after "+", 00 and a dot
    "0045 2012 1530",
    "0047 2012 1530",
    "00852 2012 1530",
    "00 45 47 53 89 96",
    "00 (45) 47 53 89 96",
    "00 (45) 50 60 70 80",
    "+  49 151 23456789",
    "+  49 (151) 23456789",
    "+-49 151 23456789",
    "00.49 151 23456789",
    "00/49 151 23456789",
    "00.45 70 10 20 30",
)


class FakeModel:
    """A provider adapter that returns one canned reply."""

    name = "fake-capture"
    provider = "anthropic"
    model = "chat-model"

    def __init__(self, reply):
        self.reply = reply
        self.calls = 0

    def complete(self, task, session):
        self.calls += 1
        return ToolResult(outcome=OutcomeStatus.SUCCESS, summary="ok",
                          data={MODEL_ANSWER_RESULT_KEY: build_model_answer(self.reply)})


class DoraMemoryBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        settings = isolated_settings(self)
        self.database = settings.memory_database
        self.store = SQLiteMemoryStore(self.database)
        self.core = open_core(ToolRegistry(), self.store, settings,
                              destination_policy=frozenset())
        self.project = self.store.create_project("Alpha").id

    def capture(self, kind, text, *turns):
        """One new conversation of (role, kind, text) turns; the model proposes
        ``text`` and cites the last turn."""
        conversation = self.store.create_conversation(self.project).id
        ids = []

        def change(state):
            for index, (role, turn_kind, said) in enumerate(turns):
                state, turn = append_turn(state, role=role, kind=turn_kind, text=said,
                                          message=said, key=f"t{index}")
                ids.append(turn.id)
            return state

        self.store.update_conversation_state(conversation, change)
        model = FakeModel(json.dumps({"candidates": [
            {"kind": kind, "text": text, "subject_key": "note", "confidence": 0.9,
             "evidence_turn_ids": [ids[-1]]}]}))
        result = self.core.capture_memory(conversation, SESSION_END, model)
        self.assertEqual((result.outcome, model.calls), ("ok", 1))
        return result

    def explicit(self, text, subject_key="note"):
        return self.store.insert_explicit_user_record(
            self.project, "fact", DataClassification.INTERNAL.value, text, subject_key)

    def test_raw_phone_as_subject_key_is_not_stored(self):
        for number in RAW_KEY_PHONES:
            for key in (number, f"Ayşe {number}", f"{number} Ayşe"):
                with self.subTest(key=key):
                    with self.assertRaises(MemoryRecordRefused) as refused:
                        self.explicit(NOTE, subject_key=key)
                    self.assertEqual(refused.exception.category, "phone")
                    self.assertNotIn(number, str(refused.exception))
        self.assertEqual(self.rows(), [])

    def test_phone_late_in_the_text_is_not_stored(self):
        lead = "The courier calls first and leaves the parcel with the neighbour: "
        self.assertGreater(len(lead), 60)
        for number in LATE_TEXT_PHONES:
            with self.subTest(number=ascii(number)):
                with self.assertRaises(MemoryRecordRefused) as refused:
                    self.explicit(lead + number)
                self.assertEqual(refused.exception.category, "phone")
        self.assertEqual(self.rows(), [])

    def test_ordinary_or_blank_subject_key_keeps_its_old_answer(self):
        self.assertEqual(self.explicit(NOTE, subject_key="C++ / Build 2026").record.subject_key, "c-build-2026")
        for key in ("", "   "):
            with self.subTest(key=key), self.assertRaises(ValueError) as error:
                self.explicit(NOTE, subject_key=key)
            self.assertNotIsInstance(error.exception, MemoryRecordRefused)

    def rows(self):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(
                "SELECT r.kind, r.text, (SELECT status FROM memory_record_events e "
                "WHERE e.record_id = r.record_id ORDER BY e.event_id DESC LIMIT 1) "
                "FROM memory_records r ORDER BY r.rowid").fetchall()

    def found(self, words, project):
        return self.store.search_records(words, MemoryRecordScope(project),
                                         statuses=(MemoryRecordStatus.APPROVED,))

    def test_neg_third_party_phone_and_id_not_stored(self) -> None:
        cases = [("phone", value) for value in PHONES] + [("national_id", v) for v in IDS]
        for category, value in cases:
            text = f"Ay\u015fe's number is {value} for the delivery."
            with self.subTest(path="explicit", value=ascii(value)):
                with self.assertRaises(MemoryRecordRefused) as caught:
                    self.explicit(text)
                self.assertEqual(caught.exception.category, category)
            with self.subTest(path="subject_key", value=ascii(value)):
                with self.assertRaises(MemoryRecordRefused):
                    self.explicit("The courier calls first.", value)
            with self.subTest(path="insert", value=ascii(value)):
                with self.assertRaises(MemoryRecordRefused):
                    self.store.insert_record(MemoryRecord(
                        kind=MemoryRecordKind.FACT, text=text, subject_key="note",
                        scope=MemoryRecordScope(self.project),
                        classification=DataClassification.INTERNAL,
                        origin=SESSION_END, actor=MemoryRecordActor.MODEL,
                        confidence=0.9))
            with self.subTest(path="capture", value=ascii(value)):
                result = self.capture("fact", text, ("user", "user", TALK),
                                      ("user", "user", f"{text} {TALK}"))
                self.assertEqual((result.record_ids, result.refused), ((), 1))
        self.assertEqual(self.rows(), [])

    def test_neg_dora_lesson_not_promoted_to_general_memory(self) -> None:
        other = self.store.create_project("Beta").id
        # Dora's lesson reaches a chat as an assistant turn, never as user text.
        for kind in ("lesson", "fact", "decision", "rule"):
            for turn_kind in ("reply", "result"):
                with self.subTest(kind=kind, turn_kind=turn_kind):
                    result = self.capture(kind, LESSON, ("user", "user", TALK),
                                          ("user", "user", NOTE_TURN),
                                          ("assistant", turn_kind, LESSON))
                    self.assertEqual(result.approved, 0)
        self.assertNotIn("approved", {status for _, _, status in self.rows()})
        for project in (self.project, other):
            self.assertEqual(self.found("fixture", project), [])

    def test_ordinary_note_is_stored(self) -> None:
        self.explicit("The courier rings the bell twice.")
        result = self.capture("fact", NOTE, ("user", "user", TALK),
                              ("user", "user", NOTE_TURN))
        self.assertEqual((result.approved, result.refused), (1, 0))
        self.assertEqual(self.rows(), [
            ("fact", "The courier rings the bell twice.", "approved"),
            ("fact", NOTE, "approved")])
        self.assertEqual(len(self.found("package install", self.project)), 1)


if __name__ == "__main__":
    unittest.main()
