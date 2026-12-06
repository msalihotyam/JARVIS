"""FACEPORTGAP4B: the gate (port + wire) learns attachments: chip fields, draft chips, phone_ready, three commands."""

import json
import unittest

from jarvis.face import net_server, port, wire
from jarvis.face.wire import WireError
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each
from tests.test_face_net_server import Harness, req

ATT = "att_0123456789abcdef"
BLOB = "0123456789abcdef" * 2
ENTRIES = [{"id": 1, "kind": "text", "who": "salih", "text": "bak", "attachments": [{"name": "rapor.pdf", "size": 10}]}]
VIEW = port.present(ENTRIES, {"ring": "idle"}, None, "yazili", "small", "ok")
NEW = {"attach_blob": {"blob_id": BLOB}, "detach": {"attachment_id": ATT}, "attachment_to_phone": {"attachment_id": ATT}}
BAD_ATT = ("att_" + "0" * 15, "att_" + "A" * 16, "att_" + "0" * 17, "ATT_" + "0" * 16, "att-" + "0" * 16, "",
           "C:\\Users\\x\\att_0123456789abcdef", "../att_0123456789abcdef", [ATT], ATT + "," + ATT, ATT + " " + ATT,
           ATT + ATT, 5, None, True, {"id": ATT}, ATT + "\n", " " + ATT)
BAD_BLOB = ("", "0" * 31, "0" * 33, "0" * 1000, "A" * 32, "g" * 32, "0" * 31 + "/", " " + "0" * 31, [BLOB], 7, None)


def with_(record, **changes):
    return type(record)(**{**dict(zip(type(record).__slots__, record._key())), **changes})


def chip(**fields):
    return port.Chip("rapor.pdf", 10, "pdf", **fields)


def attached():
    row = with_(VIEW.rows[0], chips=(chip(attachment_id=ATT, origin="phone", phone="sent"), chip()))
    return with_(VIEW, rows=(row,), phone_ready=True,
                 draft_chips=(chip(attachment_id=ATT, origin="pc", phone="sending"), chip(origin="pc", phone="failed")))


def body(view=None):
    return json.loads(wire.encode_view("b1", 1, view or attached()))


def raw(data):
    return json.dumps(data).encode()


class RecordTests(unittest.TestCase):
    def test_old_chip_constructions_keep_working_with_defaults(self) -> None:
        old = port.Chip("a.txt", 1, "txt")
        self.assertEqual((old.attachment_id, old.origin, old.phone), ("", "", ""))
        self.assertEqual(old, port.Chip("a.txt", 1, "txt", attachment_id="", origin="", phone=""))
        self.assertEqual(port.CHIP_ORIGINS, ("", "pc", "phone"))
        self.assertEqual(port.PHONE_STATES, ("", "sending", "sent", "failed"))

    def test_view_model_defaults_and_unchanged_present(self) -> None:
        self.assertEqual((VIEW.draft_chips, VIEW.phone_ready), ((), False))
        self.assertEqual(VIEW.rows[0].chips, (port.Chip("rapor.pdf", 10, "pdf"),))

    def test_is_attachment_id(self) -> None:
        self.assertTrue(port.is_attachment_id(ATT))
        each(self, BAD_ATT + HOSTILE_TEXT + HOSTILE_PATH_PARTS + HOSTILE_NUMBERS,
             lambda v: self.assertFalse(port.is_attachment_id(v)))


class CommandTests(unittest.TestCase):
    def test_the_three_commands_and_the_unchanged_ones(self) -> None:
        self.assertEqual({k: port.COMMANDS[k] for k in NEW},
                         {"attach_blob": ("blob_id",), "detach": ("attachment_id",),
                          "attachment_to_phone": ("attachment_id",)})
        self.assertEqual((port.COMMANDS["send_to_phone"], port.COMMANDS["attach_screenshot"]), (("entry_id",), ()))
        for origin in ("local", "remote"):
            for name, fields in NEW.items():
                with self.subTest(origin=origin, name=name):
                    command = port.validate({"name": name, **fields}, VIEW, origin)
                    self.assertEqual(command, port.Command(name, **fields))
                    out = wire.encode_command(command)
                    self.assertEqual(wire.decode_command(out), command)
                    self.assertEqual(wire.encode_command(wire.decode_command(out)), out)

    def test_bad_attachment_ids_are_refused(self) -> None:
        for name in ("detach", "attachment_to_phone"):
            for origin in ("local", "remote"):
                each(self, BAD_ATT + HOSTILE_TEXT + HOSTILE_PATH_PARTS + HOSTILE_NUMBERS + HOSTILE_JSON,
                     lambda v: self.assertIsInstance(
                         port.validate({"name": name, "attachment_id": v}, VIEW, origin), port.Refusal))

    def test_bad_blob_ids_are_refused(self) -> None:
        for origin in ("local", "remote"):
            each(self, BAD_BLOB + HOSTILE_TEXT + HOSTILE_PATH_PARTS + HOSTILE_NUMBERS,
                 lambda v: self.assertIsInstance(port.validate({"name": "attach_blob", "blob_id": v}, VIEW, origin),
                                                 port.Refusal))

    def test_no_other_field_and_no_missing_field(self) -> None:
        cases = [{"name": "detach"}, {"name": "attach_blob"}, {"name": "detach", "attachment_id": ATT, "text": "x"},
                 {"name": "attach_blob", "blob_id": BLOB, "attachment_id": ATT},
                 {"name": "attachment_to_phone", "attachment_id": ATT, "entry_id": 1},
                 {"name": "detach", "blob_id": BLOB}, {"name": "attachment_to_phone", "attachment_ids": [ATT]}]
        each(self, cases, lambda c: self.assertIsInstance(port.validate(c, VIEW, "remote"), port.Refusal))


class WireTests(unittest.TestCase):
    def test_defaults_are_never_written_so_an_old_decoder_still_reads_the_view(self) -> None:
        out = wire.encode_view("b1", 1, VIEW)
        for key in ("draft_chips", "phone_ready", "attachment_id", "origin", "phone"):
            self.assertNotIn(f'"{key}"'.encode(), out)
        self.assertEqual(set(json.loads(out)["view"]["rows"][0]["chips"][0]), {"name", "size", "kind"})
        plain = with_(VIEW, rows=(with_(VIEW.rows[0], chips=(chip(attachment_id=ATT),)),))
        self.assertEqual(set(json.loads(wire.encode_view("b1", 1, plain))["view"]["rows"][0]["chips"][0]),
                         {"name", "size", "kind", "attachment_id"})

    def test_attachments_round_trip_byte_identical(self) -> None:
        view = attached()
        out = wire.encode_view("b1", 1, view)
        self.assertEqual(wire.decode_view(out), ("b1", 1, view))
        self.assertEqual(wire.encode_view(*wire.decode_view(out)), out)
        for origin in port.CHIP_ORIGINS:
            for phone in port.PHONE_STATES:
                one = with_(VIEW, draft_chips=(chip(attachment_id=ATT, origin=origin, phone=phone),))
                with self.subTest(origin=origin, phone=phone):
                    self.assertEqual(wire.decode_view(wire.encode_view("b1", 2, one)), ("b1", 2, one))

    def test_a_view_without_the_new_fields_decodes_with_defaults(self) -> None:
        data = body()
        for key in ("draft_chips", "phone_ready"):
            del data["view"][key]
        data["view"]["rows"][0]["chips"] = [{"name": "rapor.pdf", "size": 10, "kind": "pdf"}]
        _boot, _version, view = wire.decode_view(raw(data))
        self.assertEqual((view.draft_chips, view.phone_ready, view.rows[0].chips), ((), False, (chip(),)))
        explicit = {"name": "rapor.pdf", "size": 10, "kind": "pdf", "attachment_id": "", "origin": "", "phone": ""}
        data["view"]["rows"][0]["chips"] = [explicit]
        self.assertEqual(wire.decode_view(raw(data))[2].rows[0].chips, (chip(),))

    def test_a_bad_chip_is_refused_in_drafts_and_rows(self) -> None:
        bad = [{"phone": "done"}, {"origin": "nitro"}, {"origin": "PC"}, {"phone": "SENT"}, {"x": 1}, {"blob_id": BLOB}]
        bad += [{"attachment_id": v} for v in BAD_ATT if v != ""]
        bad += [{key: v} for key in ("attachment_id", "origin", "phone") for v in HOSTILE_JSON + (None, 1, True, [])]
        for where in ("draft_chips", "rows"):
            def check(extra):
                data = body()
                chips = data["view"]["draft_chips"] if where == "draft_chips" else data["view"]["rows"][0]["chips"]
                chips[0] = {**chips[0], **extra}
                self.assertRaises(WireError, wire.decode_view, raw(data))
            with self.subTest(where=where):
                each(self, bad, check)

    def test_phone_ready_and_draft_chips_shapes_are_refused(self) -> None:
        def view_with(key, value):
            data = body()
            data["view"][key] = value
            self.assertRaises(WireError, wire.decode_view, raw(data))
        each(self, (1, 0, "true", "True", None, [], {}), lambda v: view_with("phone_ready", v))
        each(self, ([], None, "x", {}, [None], [1], [[]], [{}]), lambda v: view_with("draft_chips", v))
        for bad in ({"phone_ready": 1}, {"phone_ready": "true"}, {"draft_chips": [chip()]}, {"draft_chips": None},
                    {"draft_chips": ({"name": "a"},)}, {"draft_chips": (chip(phone="done"),)}):
            with self.subTest(encode=repr(bad)):
                self.assertRaises(WireError, wire.encode_view, "b1", 1, with_(VIEW, **bad))

    def test_limits_unchanged(self) -> None:
        self.assertEqual((wire.MAX_VIEW_BYTES, wire.MAX_COMMAND_BYTES), (2 * 1024 * 1024, 64 * 1024))


LAYER = {"draft_chips": (chip(attachment_id=ATT, origin="pc", phone="sending"),)}


class LayerFake(port.FakeService):
    """VIEWDEV1D: per-device views like LocalService: the common VIEW plus the asking device's private layer."""

    def __init__(self):
        super().__init__((VIEW,))
        self.layers = {}

    def view(self, device=None):
        self.current = port.device_view(VIEW, self.layers.get(device, {}))
        return self.current

    def send(self, command, device=""):
        return super().send(command)


class OriginTests(unittest.TestCase):
    def send(self, h, key, peer, name, fields):
        return h.ask(req("POST", "/command", wire.encode_command(port.Command(name, **fields)), key=key), peer)

    def test_remote_and_local_origins_reach_the_service(self) -> None:
        self.assertLessEqual(set(NEW), net_server.REMOTE_COMMANDS)
        for local in (False, True):
            h = Harness(self, local=local, service=LayerFake())
            device, key, peer = (*h.local, net_server.LOOPBACK) if local else (*h.pair(), "100.64.0.7")
            h.service.layers[device] = LAYER  # the chip lives in the asking device's private layer
            for name, fields in NEW.items():
                with self.subTest(local=local, name=name):
                    status, out = self.send(h, key, peer, name, fields)
                    self.assertEqual((status, wire.decode_command_response(out)), (200, (None, None)))
            self.assertEqual(h.service.commands, [port.Command(n, **f) for n, f in NEW.items()])

    def test_a_chip_in_another_devices_layer_is_refused(self) -> None:
        h = Harness(self, service=LayerFake())
        owner, owner_key = h.pair("owner")
        _other, other_key = h.pair("other")
        h.service.layers[owner] = LAYER
        for name in ("detach", "attachment_to_phone"):
            with self.subTest(name=name):
                status, out = self.send(h, other_key, "100.64.0.7", name, {"attachment_id": ATT})
                self.assertEqual((status, wire.decode_command_response(out)[0]),
                                 (200, port.Refusal("chip is not in this device's view")))
        self.assertEqual((h.service.commands, h.service.refused), ([], []))  # refused at the gate, no service call
        status, out = self.send(h, owner_key, "100.64.0.7", "detach", {"attachment_id": ATT})
        self.assertEqual((status, wire.decode_command_response(out)), (200, (None, None)))  # the owner still may

    def test_bad_ids_are_refused_for_both_origins(self) -> None:
        for local in (False, True):
            h = Harness(self, local=local)
            key, peer = (h.local[1], net_server.LOOPBACK) if local else (h.pair()[1], "100.64.0.7")
            for name, fields in (("detach", {"attachment_id": "att_" + "0" * 15}),
                                 ("attachment_to_phone", {"attachment_id": "ATT_" + "0" * 16}),
                                 ("attach_blob", {"blob_id": "A" * 32})):
                with self.subTest(local=local, name=name):
                    status, out = self.send(h, key, peer, name, fields)
                    self.assertEqual(status, 200)
                    self.assertIsInstance(wire.decode_command_response(out)[0], port.Refusal)
            self.assertEqual(h.service.commands, [])


if __name__ == "__main__":
    unittest.main()
