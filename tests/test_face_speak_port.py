"""SPEAKPORT1: the speak_request / speak_stop wire contract and the speech view shape.

Pure: no network, no engine, no live data; views are built in memory.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from jarvis.face import net_server, port, wire
from jarvis.face.wire import WireError
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]
GOOD = {"job": "0123456789abcdef" * 2, "state": "running", "ready": 3, "error": None}


def view():
    return port.present([], {"ring": "thinking"}, "Proje", "yazili", "small", link="ok")


class SpeakCommandTests(unittest.TestCase):
    def test_names_fields_and_remote(self):  # acceptance 1, CK02
        self.assertEqual(port.COMMANDS["speak_request"], ("entry_id",))
        self.assertEqual(port.COMMANDS["speak_stop"], ())
        self.assertLessEqual({"speak_request", "speak_stop"}, net_server.REMOTE_COMMANDS)

    def test_entry_id_is_a_non_negative_int(self):  # GİRDİ: entry_id int >= 0
        for good in (0, 3, port.MAX_SIZE):
            self.assertIs(type(port.validate({"name": "speak_request", "entry_id": good}, view())), port.Command)

        def check(value):
            self.assertIs(type(port.validate({"name": "speak_request", "entry_id": value}, view())), port.Refusal)
        each(self, (*HOSTILE_NUMBERS, -1, port.MAX_SIZE + 1, "3", [], {}, 1.0, *HOSTILE_TEXT), check)

    def test_int_guard_is_the_refuser(self):  # mutation: removing the int guard changes this reason (port skips entry_id's str check)
        for value in (True, "3", -1, port.MAX_SIZE + 1):
            with self.subTest(value=value):
                result = port.validate({"name": "speak_request", "entry_id": value}, view())
                self.assertEqual(result.reason, "entry id must be a non-negative int")

    def test_extra_or_missing_fields_refused(self):  # GİRDİ: speak_stop has no fields; extras refused
        for bad in ({"name": "speak_request"}, {"name": "speak_request", "entry_id": 1, "x": 1},
                    {"name": "speak_stop", "entry_id": 1}, {"name": "speak_stop", "job_id": "a" * 32}):
            with self.subTest(bad=bad):
                self.assertIs(type(port.validate(bad, view())), port.Refusal)
        self.assertIs(type(port.validate({"name": "speak_stop"}, view())), port.Command)

    def test_wire_round_trip_and_extra_fields(self):  # GİRDİ: extra fields refused at the wire
        for raw in ({"name": "speak_request", "entry_id": 7}, {"name": "speak_stop"}):
            command = port.validate(raw, view())
            back = wire.decode_command(wire.encode_command(command))
            self.assertEqual((back.name, back.entry_id), (command.name, command.entry_id))
        for name, fields in (("speak_request", {"entry_id": 1, "x": 1}), ("speak_stop", {"entry_id": 1}),
                             ("speak_request", {})):
            with self.subTest(name=name, fields=fields):
                body = json.dumps({"wire": wire.WIRE, "name": name, "fields": fields}).encode()
                self.assertRaises(WireError, wire.decode_command, body)


class SpeechShapeTests(unittest.TestCase):
    BAD = (1, "x", [], {}, {**GOOD, "job": "A" * 32}, {**GOOD, "job": "a" * 31}, {**GOOD, "state": "x"},
           {**GOOD, "ready": 256}, {**GOOD, "ready": -1}, {**GOOD, "ready": True}, {**GOOD, "error": ""},
           {**GOOD, "error": "e" * 41}, {**GOOD, "error": "a\nb"}, {**GOOD, "x": 1},
           {k: v for k, v in GOOD.items() if k != "error"})

    def test_canonical(self):  # acceptance 3: the speech shape
        for good in (None, GOOD, {**GOOD, "state": "engine_error", "ready": 255, "error": "e" * 40}):
            self.assertTrue(port.is_canonical_speech(good))
        each(self, self.BAD, lambda v: self.assertFalse(port.is_canonical_speech(v)))

    def _body(self, speech):
        boot, version = "b" * 32, 1
        data = json.loads(wire.encode_view(boot, version, view()))
        data["view"]["speech"] = speech
        return json.dumps(data).encode()

    def test_private_layer_round_trip(self):  # acceptance 3: only the device layer carries speech
        shared = view()
        mine = port.device_view(shared, {"speech": GOOD})
        self.assertEqual(wire.decode_view(wire.encode_view("b" * 32, 1, mine))[2].speech, GOOD)
        self.assertIsNone(port.common_view(mine).speech)
        self.assertIn("speech", port.PRIVATE_FIELDS)

    def test_wire_refuses_bad_speech(self):
        each(self, (None, *self.BAD), lambda v: self.assertRaises(WireError, wire.decode_view, self._body(v)))
        self.assertEqual(wire.decode_view(self._body(GOOD))[2].speech, GOOD)

    def test_shape_guard_is_the_refuser(self):  # mutation: without the shape check a bad speech passes decode
        with mock.patch.object(port, "is_canonical_speech", lambda v: True):
            self.assertEqual(wire.decode_view(self._body({**GOOD, "ready": 999}))[2].speech["ready"], 999)


class SpeakStaticTests(unittest.TestCase):
    def test_brain_and_telegram_cannot_reach(self):  # negative 3
        files = [p for p in (ROOT / "jarvis").rglob("*.py")
                 if "brain" in p.name or "telegram" in p.name or p.name.startswith("talk_tg")]
        self.assertTrue(files)
        for path in files:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertNotIn("speak_request", text)
                self.assertNotIn("speak_stop", text)

    def test_outbox_no_cache(self):  # acceptance 4: chunk responses carry no-cache headers
        self.assertIn("Cache-Control: no-store", net_server._OUT_HEADERS)


if __name__ == "__main__":
    unittest.main()
