"""FACEWIRE1C: wire form between the face service and a window (pure bytes <-> port records)."""
import ast
import json
import random
import re
import unittest
from pathlib import Path

from jarvis.face import port, wire
from jarvis.face.wire import WireError
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each

SOURCE = Path(wire.__file__)
ENTRIES = [
    {"id": 1, "kind": "text", "who": "salih", "source": "telegram", "text": "Merhaba\nsatir",
     "attachments": [{"name": "rapor.pdf", "size": 10}], "ts": "2026-11-28T10:15:00"},
    {"id": "e2", "kind": "approval_card", "who": "jarvis", "card_id": "card-1", "text": "Onay?"},
    {"id": 3, "kind": "transcript", "who": "jarvis", "text": "duydum"},
    {"kind": "bogus"},
]
VIEW = port.present(ENTRIES, {"ring": "idle"}, "Odak", "sesli", "large", "ok")
PAIR = {"code": "12345678", "expires_in": 300}


def body(**data):
    return json.dumps({"wire": 1, **data}, ensure_ascii=False).encode("utf-8")


def text_command(text):
    return body(name="send_text", fields={"text": text})


def raw_command(value_json):
    return b'{"wire":1,"name":"send_text","fields":{"text":' + value_json + b"}}"


class WireCase(unittest.TestCase):
    def assertReason(self, reason, fn, *args, **kwargs):
        with self.assertRaises(WireError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.reason, reason)

    def assertOnlyWireError(self, fn, *args):
        try:
            fn(*args)
        except WireError as error:
            self.assertRegex(error.reason, wire.WIRE_ID_RE)


class JsonRulesTests(WireCase):
    """Contract a, c, g, i (command side)."""

    def test_wire_version_is_the_exact_int_one(self) -> None:
        for data in ({"name": "talk_start", "fields": {}}, {"wire": 2, "name": "talk_start", "fields": {}},
                     {"wire": "1", "name": "talk_start", "fields": {}}, {"wire": True, "name": "talk_start", "fields": {}},
                     {"wire": 1.0, "name": "talk_start", "fields": {}}, {"wire": 0, "name": "talk_start", "fields": {}}):
            with self.subTest(data=data):
                self.assertReason("wire_version", wire.decode_command, json.dumps(data).encode())
        self.assertEqual(wire.decode_command(body(name="talk_start", fields={})), port.Command("talk_start"))

    def test_duplicate_and_unknown_keys_are_refused(self) -> None:
        self.assertReason("duplicate_key", wire.decode_command, b'{"wire":1,"wire":1,"name":"talk_start","fields":{}}')
        self.assertReason("duplicate_key", wire.decode_command, raw_command(b'"a","text":"b"'))
        self.assertReason("shape", wire.decode_command, body(name="talk_start", fields={}, extra=1))
        self.assertReason("fields", wire.decode_command, body(name="send_text", fields={"text": "a", "path": "b"}))
        self.assertReason("name", wire.decode_command, body(name="format_disk", fields={}))
        self.assertReason("shape", wire.decode_command, b"[1]")

    def test_numbers_nan_and_int_range(self) -> None:
        for literal in (b"NaN", b"Infinity", b"-Infinity", b"1.5", b"1e400"):
            with self.subTest(literal=literal):
                self.assertReason("number", wire.decode_command, raw_command(literal))
        phone = b'{"wire":1,"name":"send_to_phone","fields":{"entry_id":%d}}'
        self.assertReason("int_range", wire.decode_command, phone % (2**53 + 1))
        self.assertReason("int_range", wire.decode_command, phone % -(2**53 + 1))
        self.assertReason("int_range", wire.decode_command, raw_command(b"1" + b"0" * 400))
        self.assertEqual(wire.decode_command(phone % 2**53), port.Command("send_to_phone", entry_id=2**53))
        self.assertReason("fields", wire.decode_command, b'{"wire":1,"name":"send_to_phone","fields":{"entry_id":true}}')
        self.assertReason("fields", wire.decode_command, raw_command(b"1"))

    def test_depth_is_capped_at_sixteen(self) -> None:
        self.assertReason("depth", wire.decode_command, raw_command(deep_json(15).encode()))
        self.assertReason("fields", wire.decode_command, raw_command(deep_json(14).encode()))
        self.assertOnlyWireError(wire.decode_command, raw_command(deep_json(5000).encode()))
        with self.assertRaises(WireError):
            wire.decode_command(raw_command(deep_json(5000).encode()))

    def test_utf8_only(self) -> None:
        self.assertReason("utf8", wire.decode_command, raw_command(b'"a\xffb"'))
        self.assertReason("utf8", wire.decode_command, b"\xef\xbb\xbf" + text_command("a"))
        self.assertReason("utf8", wire.decode_command, text_command("a").decode().encode("utf-16"))
        self.assertReason("utf8", wire.decode_command, raw_command(b'"a\\ud800b"'))
        self.assertReason("utf8", wire.decode_command, b'{"wire":1,"name":"send_text","fields":{"\\udfff":"a"}}')
        self.assertReason("json", wire.decode_command, b"")
        self.assertReason("body", wire.decode_command, text_command("a").decode())
        self.assertEqual(wire.decode_command(text_command("ş€😀")).text, "ş€😀")

    def test_command_size_is_checked_before_parsing(self) -> None:
        exact = text_command("a")
        exact += b" " * (wire.MAX_COMMAND_BYTES - len(exact))
        self.assertEqual(len(exact), 65536)
        self.assertEqual(wire.decode_command(exact), port.Command("send_text", text="a"))
        self.assertReason("too_large", wire.decode_command, exact + b" ")
        self.assertReason("too_large", wire.decode_command, b"\xff" * 65537)  # not even decoded

    def test_hostile_json_corpus(self) -> None:
        def check(text):
            for case in (text.encode(), raw_command(text.encode())):
                with self.assertRaises(WireError):
                    wire.decode_command(case)
        each(self, HOSTILE_JSON, check)


class ViewTests(WireCase):
    """Contract b, h, i (view side)."""

    def test_round_trip_is_equal_and_byte_identical(self) -> None:
        out = wire.encode_view("boot-1", 7, VIEW)
        self.assertEqual(wire.decode_view(out), ("boot-1", 7, VIEW))
        self.assertEqual(wire.encode_view(*wire.decode_view(out)), out)
        self.assertEqual(set(json.loads(out)), {"wire", "boot", "version", "view"})
        self.assertEqual(VIEW.open_cards, frozenset({"card-1"}))

    def test_the_accepted_send_ids_are_optional_bounded_and_checked(self) -> None:  # NITROONCE1FIX, CDX F1
        slots = {s: getattr(VIEW, s) for s in port.ViewModel.__slots__}
        self.assertIsNone(VIEW.sent_ids)
        self.assertNotIn("sent_ids", json.loads(wire.encode_view("b", 1, VIEW))["view"])
        for ids in ((), ("a" * 32,), tuple("%032x" % n for n in range(port.SENT_IDS))):
            with self.subTest(ids=ids):
                view = port.ViewModel(**{**slots, "sent_ids": ids})
                out = wire.encode_view("b", 1, view)
                self.assertEqual(json.loads(out)["view"]["sent_ids"], list(ids))  # written even when empty
                self.assertEqual(wire.decode_view(out), ("b", 1, view))
                bare = wire.encode_view("b", 1, view, sends=False)  # a window that did not ask gets the old shape
                self.assertEqual(bare, wire.encode_view("b", 1, VIEW))
                self.assertIsNone(wire.decode_view(bare)[2].sent_ids)
        data = json.loads(wire.encode_view("b", 1, VIEW))
        many = ["%032x" % n for n in range(port.SENT_IDS + 1)]
        for bad in (None, "a" * 32, {}, 1, ["a" * 32, "a" * 32], many, ["a" * 31], ["A" * 32], [1], [None], [["a" * 32]]):
            with self.subTest(bad=bad):
                data["view"]["sent_ids"] = bad
                self.assertReason("view", wire.decode_view, json.dumps(data).encode())

    def test_can_start_is_an_optional_closed_boolean_that_only_a_window_that_asks_gets(self) -> None:  # OWNWIN1
        slots = {s: getattr(VIEW, s) for s in port.ViewModel.__slots__}
        self.assertIs(VIEW.can_start, False)
        old = wire.encode_view("b", 1, VIEW)
        self.assertNotIn("can_start", json.loads(old)["view"])  # an older service writes the same bytes
        self.assertIs(wire.decode_view(old)[2].can_start, False)
        view = port.ViewModel(**{**slots, "can_start": True})
        out = wire.encode_view("b", 1, view)
        self.assertIs(json.loads(out)["view"]["can_start"], True)
        self.assertEqual(wire.decode_view(out), ("b", 1, view))
        self.assertEqual(wire.encode_view("b", 1, view, starts=False), old)
        data = json.loads(old)
        for bad in (None, 0, 1, 1.0, "x", "true", [], {}):
            with self.subTest(bad=bad):
                data["view"]["can_start"] = bad
                self.assertReason("number" if type(bad) is float else "view", wire.decode_view, json.dumps(data).encode())
                self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**slots, "can_start": bad}))

    def test_view_query(self) -> None:
        self.assertEqual(wire.parse_view_query("since=0"), (0, None))
        self.assertEqual(wire.parse_view_query("since=5&boot=abc"), (5, "abc"))
        self.assertEqual(wire.parse_view_query("boot=a.b_c-1&since=%d" % 2**53), (2**53, "a.b_c-1"))
        bad = ["", "since=-1", "since=1&since=2", "boot=x", "since=1&x=2", "since=1e3", "since=%31", "since=" + "1" * 17,
               "since=%d" % (2**53 + 1), "since=1&", "since=1&boot=a b", "since=1&boot=" + "a" * 129, None, b"since=1"]
        for query in bad:
            with self.subTest(query=query):
                self.assertReason("query", wire.parse_view_query, query)

    def test_transcripts_key_is_carried_only_by_the_view(self) -> None:
        data = json.loads(wire.encode_view("b", 1, VIEW))
        targets = ((data, "shape"), (data["view"]["rows"][0], "row"), (data["view"]["rows"][0]["chips"][0], "chip"),
                   (data["view"], "transcripts"))
        for target, reason in targets:
            target["transcripts"] = []
            with self.subTest(reason=reason):
                self.assertReason(reason, wire.decode_view, json.dumps(data).encode())
            del target["transcripts"]
        self.assertReason("fields", wire.decode_command, body(name="talk_start", fields={"transcripts": 1}))

    def test_every_view_value_is_checked(self) -> None:
        def mutate(change):
            data = json.loads(wire.encode_view("b", 1, VIEW))
            change(data)
            return json.dumps(data, ensure_ascii=False).encode("utf-8")

        cases = [
            ("view", lambda d: d["view"].update(ring="html")),
            ("view", lambda d: d["view"].update(extra=1)),
            ("view", lambda d: d["view"].update(window="ring")),
            ("view", lambda d: d["view"].update(link="maybe")),
            ("view", lambda d: d["view"].update(focus_label="a\u202eb")),
            ("view", lambda d: d["view"].update(open_cards=["card-1", "card-1"])),
            ("open_cards", lambda d: d["view"].update(open_cards=[])),
            ("open_cards", lambda d: d["view"]["rows"][1].update(buttons=[])),
            ("row", lambda d: d["view"]["rows"][0].update(kind="html")),
            ("row", lambda d: d["view"]["rows"][0].update(text="a\u202eb")),
            ("row", lambda d: d["view"]["rows"][0].update(label="a\nb")),
            ("row", lambda d: d["view"]["rows"][0].update(time="25:00")),
            ("row", lambda d: d["view"]["rows"][0].update(who="root")),
            ("row", lambda d: d["view"]["rows"][0].update(entry_id="")),
            ("row", lambda d: d["view"]["rows"][0].update(card_id="card-9")),
            ("row", lambda d: d["view"]["rows"][0].update(buttons=[list(b) for b in port.BUTTONS])),
            ("row", lambda d: d["view"]["rows"][1].update(card_id="card 1")),
            ("row", lambda d: d["view"]["rows"][1].update(buttons=[["approve", "Sil"]])),
            ("chip", lambda d: d["view"]["rows"][0]["chips"][0].update(name="../x")),
            ("chip", lambda d: d["view"]["rows"][0]["chips"][0].update(size=-1)),
            ("chip", lambda d: d["view"]["rows"][0]["chips"][0].update(kind="exe")),
            ("boot", lambda d: d.update(boot="a b")),
            ("version", lambda d: d.update(version=-1)),
            ("version", lambda d: d.update(version=True)),
        ]
        for reason, change in cases:
            with self.subTest(reason=reason):
                self.assertReason(reason, wire.decode_view, mutate(change))

    def test_unknown_state_value_refused(self) -> None:
        """XLSXLABEL1: the state on a chip is one of a closed list; anything else refuses the whole view."""
        data = json.loads(wire.encode_view("b", 1, VIEW))
        chip = data["view"]["rows"][0]["chips"][0]
        for state in ("unknown", "Verified", " verified", "doğrulandı", "<b>", None, True, 0, [], ["verified"], {}):
            chip["state"] = state
            with self.subTest(state=state):
                self.assertReason("chip", wire.decode_view, json.dumps(data).encode())

    def test_row_without_state_reads_as_before(self) -> None:
        out = wire.encode_view("b", 1, VIEW)
        self.assertNotIn(b'"state"', out)  # no value, no field: an older window still reads the row
        chip = wire.decode_view(out)[2].rows[0].chips[0]
        self.assertEqual((chip, chip.state), (VIEW.rows[0].chips[0], ""))

    def test_state_survives_the_wire(self) -> None:
        for state in port.CHIP_STATES:
            made = port.Chip(name="a.xlsx", size=None, kind="file", state=state)
            row = port.Row(**{**{s: getattr(VIEW.rows[0], s) for s in port.Row.__slots__}, "chips": (made,)})
            vm = port.ViewModel(**{**{s: getattr(VIEW, s) for s in port.ViewModel.__slots__},
                                   "rows": (row,) + tuple(VIEW.rows[1:])})
            with self.subTest(state=state):
                out = wire.encode_view("b", 1, vm)
                self.assertEqual(out.count(b'"state"'), 1 if state else 0)
                self.assertEqual(wire.decode_view(out)[2].rows[0].chips, (made,))

    def test_view_size_limit_on_encode_and_decode(self) -> None:
        out = wire.encode_view("b", 1, VIEW)
        exact = out + b" " * (wire.MAX_VIEW_BYTES - len(out))
        self.assertEqual(wire.decode_view(exact), ("b", 1, VIEW))
        self.assertReason("too_large", wire.decode_view, exact + b" ")
        self.assertReason("too_large", wire.decode_view, b" " * (wire.MAX_VIEW_BYTES + 1))
        big = port.present([{"id": n, "kind": "text", "who": "jarvis", "text": "\u20ac" * 4000} for n in range(200)],
                           {"ring": "idle"}, "", "sesli", "full")
        self.assertEqual(len(big.rows[-1].text), 4000)  # wire never truncates: it refuses
        self.assertReason("too_large", wire.encode_view, "b", 1, big)

    def test_hostile_ids_that_present_passes_through_fail_closed(self) -> None:
        for entry_id in ("a\u202eb", "", 10**400, 2**53 + 1):
            view = port.present([{"id": entry_id, "kind": "text", "who": "jarvis"}], {"ring": "idle"}, "", "sesli", "small")
            with self.subTest(entry_id=repr(entry_id)[:20]):
                with self.assertRaises(WireError):
                    wire.encode_view("b", 1, view)
        # documented, kept: a present() view wire would refuse raises a typed WireError (the server answers 500);
        # wire never repairs or drops a row to make it sendable (contract item i)
        for entry_id, reason in (("a\u202eb", "row"), ("", "row"), (10**400, "int_range"), (2**53 + 1, "int_range")):
            view = port.present([{"id": entry_id, "kind": "text", "who": "jarvis"}], {"ring": "idle"}, "", "sesli", "small")
            with self.subTest(entry_id=repr(entry_id)[:20]):
                self.assertEqual(view.rows[0].entry_id, entry_id)
                self.assertReason(reason, wire.encode_view, "b", 1, view)
        self.assertReason("view", wire.encode_view, "b", 1, port.Refusal("link"))
        self.assertReason("boot", wire.encode_view, "a/b", 1, VIEW)


class CommandTests(WireCase):
    """Contract c and R2 / R3."""

    def test_decode_is_shape_only_and_validate_still_refuses(self) -> None:
        command = wire.decode_command(text_command(""))
        self.assertEqual(command, port.Command("send_text", text=""))
        self.assertIsInstance(port.validate({"name": "send_text", "text": command.text}), port.Refusal)
        tap = wire.decode_command(body(name="card_tap", fields={"card_id": "card-9", "choice": "approve"}))
        self.assertIsInstance(port.validate({"name": "card_tap", "card_id": tap.card_id, "choice": tap.choice}, VIEW),
                              port.Refusal)

    def test_every_command_round_trips(self) -> None:
        values = {"text": "merhaba", "path": "C:\\x\\y.txt", "mode": "yazili", "card_id": "card-1", "choice": "reject",
                  "size": "large", "entry_id": 3, "blob_id": "0" * 32, "topic_id": "t1",
                  "attachment_id": "att_" + "0" * 16, "job_id": "j1", "action": "set_lanes", "slice": "", "n": 3,
                  "proposal_id": "rec-1", "item_id": "0" * 16, "index": 0, "job": "0" * 32,
                  "family": "opus", "effort": "max", "alert_id": "job:1"}
        for name, fields in port.COMMANDS.items():
            command = port.Command(name, **{f: values[f] for f in fields})
            out = wire.encode_command(command)
            with self.subTest(name=name):
                self.assertEqual(wire.decode_command(out), command)
                self.assertEqual(wire.encode_command(wire.decode_command(out)), out)
        self.assertReason("int_range", wire.encode_command, port.Command("send_to_phone", entry_id=2**53 + 1))
        self.assertReason("fields", wire.encode_command, port.Command("send_text"))
        self.assertReason("command", wire.encode_command, {"name": "send_text", "text": "a"})

    def test_neg_brain_choice_with_a_null_or_extra_field_never_decodes(self) -> None:  # BRAINPICK3A
        """"" is the CLI's own effort; null, a number, a missing or a third field is no Command."""
        fields = {"family": "opus", "effort": ""}
        self.assertEqual(wire.decode_command(body(name="brain_choice", fields=fields)),
                         port.Command("brain_choice", **fields))
        for bad in ({**fields, "effort": None}, {**fields, "effort": 1}, {"family": "opus"}, {**fields, "model": "x"}):
            with self.subTest(fields=bad):
                self.assertReason("fields", wire.decode_command, body(name="brain_choice", fields=bad))

    def test_output_get_index_is_an_exact_int_on_the_wire(self) -> None:
        """CHATFILEGATE1: a bool, text or null index never becomes a Command; nor does a name or a path."""
        fields = {"entry_id": "reply:1", "index": 0, "job": "0" * 32}
        for bad in (True, False, "0", "", None, [0], {"n": 0}):
            with self.subTest(index=bad):
                self.assertReason("fields", wire.decode_command, body(name="output_get", fields={**fields, "index": bad}))
        for extra in ("name", "path"):
            with self.subTest(extra=extra):
                self.assertReason("fields", wire.decode_command, body(name="output_get", fields={**fields, extra: "x"}))
        self.assertEqual(wire.decode_command(body(name="output_get", fields=fields)), port.Command("output_get", **fields))

    def test_pair_code_result_is_local_only(self) -> None:
        pair = port.Command("pair_code")
        self.assertEqual(wire.encode_command_response(pair, "remote", "pair_code", PAIR), b'{"ok":true,"wire":1}')
        self.assertEqual(wire.encode_command_response(pair, "remote", "pair_code", {"bad": 1}), b'{"ok":true,"wire":1}')
        self.assertEqual(wire.encode_command_response(pair, "local", "pair_code"), b'{"ok":true,"wire":1}')
        out = wire.encode_command_response(pair, "local", "pair_code", PAIR)
        self.assertEqual(out, b'{"ok":true,"result":{"code":"12345678","expires_in":300},"wire":1}')
        self.assertEqual(wire.decode_command_response(out, pair_code=True), (None, PAIR))
        self.assertReason("bad_result", wire.decode_command_response, out)
        self.assertReason("bad_result", wire.decode_command_response, out, pair_code=1)
        self.assertEqual(wire.encode_command_response(port.Command("talk_start"), "local", "talk_start", PAIR),
                         b'{"ok":true,"wire":1}')
        for result in ({"code": "\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668", "expires_in": 30},
                       {"code": "1234567", "expires_in": 30}, {"code": "12345678", "expires_in": 0},
                       {"code": "12345678", "expires_in": 301}, {"code": "12345678", "expires_in": True},
                       {"code": "12345678", "expires_in": 30, "x": 1}, {"code": 12345678, "expires_in": 30}, "12345678"):
            with self.subTest(result=result):
                self.assertReason("bad_result", wire.encode_command_response, pair, "local", "pair_code", result)
                self.assertReason("bad_result", wire.decode_command_response, body(ok=True, result=result), pair_code=True)

    def test_ok_and_refused_responses(self) -> None:
        self.assertEqual(wire.decode_command_response(b'{"ok":true,"wire":1}'), (None, None))
        self.assertReason("shape", wire.decode_command_response, body(ok=False))
        self.assertReason("shape", wire.decode_command_response, body(ok=1))
        self.assertReason("shape", wire.decode_command_response, body(ok=True, refused="x"))
        refused = wire.encode_command_response(port.Refusal("link"), "remote", "send_text")
        self.assertEqual(refused, b'{"refused":"link","wire":1}')
        self.assertEqual(wire.decode_command_response(refused), (port.Refusal("link"), None))
        self.assertReason("refused", wire.decode_command_response, body(refused="a\u202eb"))
        self.assertReason("refused", wire.decode_command_response, body(refused=""))
        self.assertReason("refused", wire.encode_command_response, port.Refusal("a\nb"), "local", "send_text")
        self.assertReason("outcome", wire.encode_command_response, None, "local", "send_text")


class BlobTests(WireCase):
    """Contract e."""

    def headers(self, name, kind="file"):
        return {"X-Face-Kind": kind, "X-Face-Name": name}

    def test_names(self) -> None:
        self.assertEqual(wire.decode_blob_headers(self.headers("rapor%20son.pdf")), ("file", "rapor son.pdf"))
        self.assertEqual(wire.decode_blob_headers(self.headers("%C5%9Fey.ogg", "audio")), ("audio", "şey.ogg"))
        self.assertEqual(wire.decode_blob_headers(self.headers("a" * 120))[1], "a" * 120)
        bad = ["a" * 121, "%61" * 121, "%2E%2E%2Fx", "../x", "a:b", "a\\b", "a%5Cb", "%E2%80%AE", "%E2%80%8B", "%G1",
               "%4", "%", "%C0%AF", "%00", "%0D%0Ax", "", ".", "..", "%20", "a b", "ş", None, 1]
        for name in bad:
            with self.subTest(name=name):
                self.assertReason("name", wire.decode_blob_headers, self.headers(name))
        self.assertReason("name", wire.decode_blob_headers, {"X-Face-Kind": "file"})

    def test_kinds_and_query(self) -> None:
        for kind in ("Audio", "FILE", "image", "", None):
            with self.subTest(kind=kind):
                self.assertReason("kind", wire.decode_blob_headers, self.headers("a.txt", kind))
        self.assertReason("kind", wire.decode_blob_headers, {"X-Face-Name": "a.txt"})
        self.assertReason("query", wire.decode_blob_headers, self.headers("a.txt"), "x=1")
        self.assertReason("query", wire.decode_blob_headers, self.headers("a.txt"), None)

    def test_header_names_match_ascii_case_insensitively(self) -> None:
        for kind_key, name_key in (("x-face-kind", "x-face-name"), ("X-FACE-KIND", "X-FACE-NAME"),
                                   ("x-FaCe-KiNd", "X-fAcE-nAmE")):
            with self.subTest(key=kind_key):
                self.assertEqual(wire.decode_blob_headers({kind_key: "file", name_key: "a.txt"}), ("file", "a.txt"))
        two = {"X-Face-Kind": "file", "x-face-kind": "file", "X-Face-Name": "a.txt"}
        self.assertReason("kind", wire.decode_blob_headers, two)
        self.assertReason("name", wire.decode_blob_headers,
                          {"X-Face-Kind": "file", "X-Face-Name": "a.txt", "X-FACE-NAME": "b.txt"})

        class Repeated:  # http.server's HTTPMessage: the same header twice, both in items()
            def items(self):
                return [("X-Face-Kind", "file"), ("X-Face-Name", "a.txt"), ("X-Face-Name", "a.txt")]
        self.assertReason("name", wire.decode_blob_headers, Repeated())
        # lookalikes that str.lower() maps onto ASCII, whitespace and non-str keys are not the header
        for key in ("X-Face-Kind", "X-Face-Kİnd", " X-Face-Kind", "X-Face-Kind ", b"X-Face-Kind", 1):
            with self.subTest(key=repr(key)):
                self.assertReason("kind", wire.decode_blob_headers, {key: "file", "X-Face-Name": "a.txt"})
        self.assertReason("name", wire.decode_blob_headers, {"X-Face-Kind": "file", "X-Faſe-Name": "a.txt"})
        self.assertReason("decode", wire.decode_blob_headers, None)

    def test_encode_round_trips_or_refuses(self) -> None:
        def check(name):
            try:
                headers = wire.encode_blob_headers("file", name)
            except WireError:
                return
            self.assertRegex(headers["X-Face-Name"], r"\A[!-~]+\Z")
            self.assertEqual(wire.decode_blob_headers(headers), ("file", name))
        each(self, HOSTILE_TEXT + HOSTILE_PATH_PARTS + ("rapor son.pdf", "şey.ogg", "%41"), check)
        self.assertEqual(wire.encode_blob_headers("audio", "%41"), {"X-Face-Kind": "audio", "X-Face-Name": "%2541"})

    def test_blob_response(self) -> None:
        out = wire.encode_blob_response("blob-1")
        self.assertEqual(out, b'{"id":"blob-1","wire":1}')
        self.assertEqual(wire.decode_blob_response(out), (None, "blob-1"))
        self.assertEqual(wire.decode_blob_response(wire.encode_blob_response(port.Refusal("full"))),
                         (port.Refusal("full"), None))
        for bad in ("", "a b", "../x", "a" * 129, 1, None):
            with self.subTest(id=bad):
                self.assertReason("id", wire.encode_blob_response, bad)
                self.assertReason("id", wire.decode_blob_response, body(id=bad))


class PairTests(WireCase):
    """Contract f."""

    def test_round_trips(self) -> None:
        out = wire.encode_pair_request("12345678", "Salih PC")
        self.assertEqual(out, '{"code":"12345678","name":"Salih PC","wire":1}'.encode())
        self.assertEqual(wire.decode_pair_request(out), ("12345678", "Salih PC"))
        out = wire.encode_pair_response("0123456789abcdef", "A" * 52)
        self.assertEqual(wire.decode_pair_response(out), ("0123456789abcdef", "A" * 52))
        self.assertIn(wire.STATUS_UNAUTHORIZED, wire.EMPTY_BODY)

    def test_bad_values(self) -> None:
        for code, name in (("1234567", "PC"), ("123456789", "PC"), ("1234567a", "PC"), (12345678, "PC"),
                           ("\u0661" * 8, "PC"), ("12345678", ""), ("12345678", "  "), ("12345678", "a\u202eb"),
                           ("12345678", "a\nb"), ("12345678", "a" * 129), ("12345678", None)):
            with self.subTest(code=code, name=name):
                self.assertReason("pair", wire.encode_pair_request, code, name)
                self.assertReason("pair", wire.decode_pair_request, body(code=code, name=name))
        for device_id, key in (("", "k"), ("d", ""), ("a b", "k"), ("d", "k/../x"), ("d", "k" * 129), (1, "k")):
            with self.subTest(device_id=device_id, key=key):
                self.assertReason("pair", wire.encode_pair_response, device_id, key)
                self.assertReason("pair", wire.decode_pair_response, body(device_id=device_id, key=key))
        self.assertReason("shape", wire.decode_pair_request, body(code="12345678", name="PC", key="x"))


class ContractTests(WireCase):
    """Contract d, j; typed error; fuzz and round-trip properties."""

    def test_status_constants(self) -> None:
        self.assertEqual((wire.STATUS_OK, wire.STATUS_REFUSED, wire.STATUS_NO_CHANGE, wire.STATUS_MALFORMED,
                          wire.STATUS_UNAUTHORIZED, wire.STATUS_NOT_FOUND, wire.STATUS_SERVER_ERROR),
                         (200, 200, 204, 400, 401, 404, 500))
        self.assertEqual(wire.EMPTY_BODY, frozenset({204, 400, 401, 404, 500}))
        self.assertEqual((wire.WIRE, wire.VIEW_WAIT_SECONDS, wire.MAX_COMMAND_BYTES, wire.MAX_VIEW_BYTES),
                         (1, 25, 65536, 2097152))

    def test_wire_id_matches_the_talk_boundary_id(self) -> None:
        from jarvis.talk_boundary import ID_RE
        self.assertEqual((wire.WIRE_ID_RE.pattern, wire.WIRE_ID_RE.flags), (ID_RE.pattern, ID_RE.flags))

    def test_wire_error_reason_is_an_id(self) -> None:
        self.assertEqual(WireError("bad reason!").reason, "wire")
        self.assertEqual(WireError(None).reason, "wire")
        self.assertEqual(WireError("too_large").reason, "too_large")
        reasons = []
        for node in ast.walk(ast.parse(SOURCE.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("WireError", "_check"):
                arg = node.args[-1]
                if isinstance(arg, ast.Constant):
                    reasons.append(arg.value)
        self.assertGreater(len(reasons), 20)
        for reason in reasons:
            self.assertRegex(reason, re.compile(r"\A[A-Za-z0-9_.-]{1,128}\Z"))

    def test_static_imports_and_names(self) -> None:
        source = SOURCE.read_text(encoding="utf-8")
        imported = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add("." * node.level + (node.module or ""))
        self.assertEqual(imported, {"json", "re", "jarvis.face.port"})
        self.assertNotIn("def heartbeat", source)
        self.assertNotIn("talk" + "_card", source)
        self.assertNotIn("talk_boundary", source)

    def test_decoders_raise_only_wire_error(self) -> None:
        rng = random.Random(1)
        decoders = (wire.decode_view, wire.decode_command, wire.decode_command_response, wire.decode_blob_response,
                    wire.decode_pair_request, wire.decode_pair_response, wire.decode_pair_locked)
        valid = [wire.encode_view("b", 1, VIEW), wire.encode_command(port.Command("send_text", text="a")),
                 b'{"ok":true,"wire":1}',
                 wire.encode_blob_response("x"), wire.encode_pair_request("12345678", "PC"),
                 wire.encode_pair_response("d", "k"), wire.encode_pair_locked(5)]
        for decode, good in zip(decoders, valid):
            self.assertEqual(json.loads(good)["wire"], 1)
            self.assertReason("wire_version", decode, good.replace(b'"wire":1', b'"wire":2'))
        for _ in range(300):
            good = bytearray(rng.choice(valid))
            for _ in range(rng.randint(1, 4)):
                good[rng.randrange(len(good))] = rng.randrange(256)
            noise = bytes(rng.randrange(256) for _ in range(rng.randint(0, 64)))
            for decode in decoders:
                self.assertOnlyWireError(decode, bytes(good))
                self.assertOnlyWireError(decode, noise)
            text = noise.decode("latin-1")
            self.assertOnlyWireError(wire.parse_view_query, text)
            self.assertOnlyWireError(wire.decode_blob_headers, {"X-Face-Kind": "file", "X-Face-Name": text})
        for odd in (None, 1, [], "x", bytearray(b"{}"), object()):
            for decode in decoders + (wire.parse_view_query, wire.decode_blob_headers):
                self.assertOnlyWireError(decode, odd)

    def test_hostile_numbers_into_encoders(self) -> None:
        def check(n):
            with self.assertRaises(WireError):
                wire.encode_view("b", n, VIEW)
            with self.assertRaises(WireError):
                wire.encode_pair_request(n, "PC")
            if type(n) is not str:  # "1" is a valid blob id
                with self.assertRaises(WireError):
                    wire.encode_blob_response(n)
            with self.assertRaises(WireError):
                wire.encode_command_response(port.Command("pair_code"), "local", "pair_code",
                                             {"code": "12345678", "expires_in": n})
            self.assertOnlyWireError(wire.encode_command, port.Command("send_to_phone", entry_id=n))
            self.assertOnlyWireError(wire.encode_blob_headers, "file", n)
        each(self, HOSTILE_NUMBERS, check)

    def test_view_round_trip_property(self) -> None:
        rng = random.Random(7)
        texts = HOSTILE_TEXT + HOSTILE_PATH_PARTS + ("", "Merhaba\ndünya", None, 5)
        for case in range(40):
            entries = []
            for n in range(rng.randint(0, 40)):
                kind = rng.choice(port.KINDS + ("bogus",))
                entry = {"id": rng.choice([n, f"e{n}", None, 2**53]), "kind": kind,
                         "who": rng.choice(tuple(port.WHO) + ("root",)), "text": rng.choice(texts),
                         "ts": rng.choice(["2026-11-28T10:15:00", "2026-11-28 23:59:59", "bad", None]),
                         "source": rng.choice(["telegram", None]),
                         "attachments": [{"name": rng.choice(texts), "size": rng.choice([None, 0, 10, 2**53, -1, True]),
                                          "kind": rng.choice(["pdf", "exe", None])} for _ in range(rng.randint(0, 3))]}
                if kind == "approval_card":
                    entry.update(card_id=rng.choice([f"card-{n}", "card 1", None]), state=rng.choice(["PENDING", "DONE"]))
                entries.append(entry)
            view = port.present(entries, {"ring": rng.choice(port.RING_STATES)}, rng.choice(HOSTILE_TEXT + ("", None)),
                                rng.choice(port.MODES), rng.choice(tuple(port.WINDOW_ROWS)), rng.choice(port.LINK_STATES))
            with self.subTest(case=case):
                self.assertIsInstance(view, port.ViewModel)
                out = wire.encode_view(f"boot-{case}", case, view)
                self.assertEqual(wire.decode_view(out), (f"boot-{case}", case, view))
                self.assertEqual(wire.encode_view(*wire.decode_view(out)), out)

    def test_command_round_trip_property(self) -> None:
        rng = random.Random(11)
        ok = 0
        for name, fields in sorted(port.COMMANDS.items()):
            for _ in range(15):
                values = {f: (rng.choice([0, 7, 2**53, 2**53 + 1, "e1", "a\u202eb"]) if f == "entry_id"
                              else rng.choice([0, 7, 255]) if f == "index"  # its wire type; the rest is refused below
                              else rng.choice(HOSTILE_TEXT + ("x", "card-1", "approve", "large"))) for f in fields}
                command = port.Command(name, **values)
                try:
                    out = wire.encode_command(command)
                except WireError:
                    risky = [v for v in values.values() if (type(v) is int and v > 2**53)
                             or (type(v) is str and (re.search("[\ud800-\udfff]", v) or len(v) > 60000))
                             or name == "conveyor_control"]  # CDX F2: its n must be an int 0-12 on the wire
                    self.assertTrue(risky, values)
                    continue
                ok += 1
                self.assertEqual(wire.decode_command(out), command)
                self.assertEqual(wire.encode_command(wire.decode_command(out)), out)
        self.assertGreaterEqual(ok, len(port.COMMANDS))


BLOB = "0123456789abcdef" * 2
DONE = {"blob_id": BLOB, "state": "done", "text": "Merhaba\ndünya", "truncated": True, "reason": ""}


class TranscriptWireTests(WireCase):
    """FACEPORTGAP2: view.transcripts on the wire; a bad entry is a WireError, never repaired."""

    def view(self, items):
        return port.present(ENTRIES, {"ring": "idle"}, "Odak", "sesli", "large", "ok", items)

    def test_view_with_transcripts_round_trips_byte_identically(self) -> None:
        items = [DONE, {**DONE, "blob_id": "a" * 32, "state": "pending", "text": "", "truncated": False},
                 {**DONE, "blob_id": "b" * 32, "state": "failed", "text": "", "truncated": False, "reason": "stt.timeout-1"}]
        view = self.view(items)
        self.assertEqual(len(view.transcripts), 3)
        out = wire.encode_view("b", 2, view)
        self.assertEqual(wire.decode_view(out), ("b", 2, view))
        self.assertEqual(wire.encode_view("b", 2, wire.decode_view(out)[2]), out)
        self.assertEqual(json.loads(out)["view"]["transcripts"], items)

    def test_empty_transcripts_are_omitted(self) -> None:
        self.assertNotIn(b"transcripts", wire.encode_view("b", 1, VIEW))
        self.assertEqual(wire.encode_view("b", 1, self.view([])), wire.encode_view("b", 1, VIEW))

    def test_malformed_entry_is_refused_not_repaired(self) -> None:
        data = json.loads(wire.encode_view("b", 1, self.view([DONE])))
        bad = ([], [DONE] * 9, {"a": 1}, "x", [1], [[DONE]], [{**DONE, "text": "a\u202eb"}], [{**DONE, "text": "a\x00"}],
               [{**DONE, "text": "x" * (port.MAX_TRANSCRIPT_CHARS + 1)}], [{**DONE, "truncated": 1}],
               [{**DONE, "state": "lost"}], [{**DONE, "extra": 1}], [{"blob_id": BLOB, "state": "pending"}],
               [{**DONE, "blob_id": BLOB.upper()}], [{**DONE, "state": "failed"}], [{**DONE, "reason": "x"}],
               [DONE, {**DONE, "state": "pending"}])
        for items in bad:
            data["view"]["transcripts"] = items
            with self.subTest(items=repr(items)[:60]):
                self.assertReason("transcripts", wire.decode_view, json.dumps(data).encode())

    def test_encoder_refuses_a_bad_transcript(self) -> None:
        fields = dict(zip(port.ViewModel.__slots__, VIEW._key()))
        for transcripts, reason in (((port.Transcript("x", "done"),), "transcripts"),
                                    ([port.Transcript(BLOB, "done")], "view"), ((DONE,), "view")):
            view = port.ViewModel(**{**fields, "transcripts": transcripts})
            with self.subTest(transcripts=repr(transcripts)[:60]):
                self.assertReason(reason, wire.encode_view, "b", 1, view)

    def test_transcript_clear_round_trips_shape_only(self) -> None:
        command = port.Command("transcript_clear", blob_id=BLOB)
        self.assertEqual(wire.decode_command(wire.encode_command(command)), command)
        loose = wire.decode_command(body(name="transcript_clear", fields={"blob_id": "../x"}))
        self.assertIsInstance(port.validate({"name": "transcript_clear", "blob_id": loose.blob_id}), port.Refusal)


PANE_ROW = {"part": "Yuz", "work": "tel", "status": "acik", "tone": "needs_you"}
PANES = {"board": {"lanes_running": 1, "lanes_max": 3},
         "remaining": {"v": 1, "title": "Kalan", "updated": 1700000000, "rows": [PANE_ROW]},
         "topics": {"group": "is", "topics": [{"id": "a", "title": "A", "summary": "", "current": True,
                                               "needs_you": False}]}}


def pane_view(**panes):
    return port.present(ENTRIES, {"ring": "idle"}, "Odak", "sesli", "large", "ok", **panes)


def card_view(card):
    shown = pane_view()
    return port.ViewModel(**{**{s: getattr(shown, s) for s in port.ViewModel.__slots__}, "holo": card})


class PaneWireTests(WireCase):
    """FACEPORTGAP3: pane data on the wire; default panes are omitted so old views stay byte-identical."""

    def test_round_trip_is_byte_stable_with_and_without_panes(self) -> None:
        rng = random.Random(3)
        for i in range(40):
            entries = [{"id": n, "kind": "text", "who": rng.choice(("salih", "jarvis")), "text": "t" * rng.randrange(5)}
                       for n in range(rng.randrange(4))]
            panes = {name: value for name, value in PANES.items() if rng.random() < 0.5}
            view = port.present(entries, {"ring": "idle"}, rng.choice((None, "Odak")), "sesli", "large", **panes)
            with self.subTest(i=i, panes=sorted(panes)):
                out = wire.encode_view("b", i, view)
                self.assertEqual(wire.decode_view(out), ("b", i, view))
                self.assertEqual(wire.encode_view("b", i, wire.decode_view(out)[2]), out)
                self.assertEqual(set(panes) & set(json.loads(out)["view"]), set(panes))

    def test_bad_pane_on_the_wire_is_a_typed_refusal(self) -> None:
        data = json.loads(wire.encode_view("b", 1, pane_view(**PANES)))
        dup = {"group": "is", "topics": [PANES["topics"]["topics"][0], {**PANES["topics"]["topics"][0], "title": "B"}]}
        bad = [("board", {"bogus": 1}), ("board", {"lanes_running": -1}), ("board", None), ("board", []),
               ("remaining", {**PANES["remaining"], "rows": [PANE_ROW] * 21}), ("remaining", {"v": 2}),
               ("remaining", "x"), ("topics", dup), ("topics", None), ("topics", {"group": "is"})]
        for name, value in bad:
            with self.subTest(name=name, value=repr(value)[:60]):
                self.assertReason("view", wire.decode_view,
                                  json.dumps({**data, "view": {**data["view"], name: value}}).encode())

    def test_remaining_ids_round_trip_and_bad_ids_are_refused(self) -> None:
        # REMAININGADD1QR2FIX F2: the remote half of option A
        ids = ["0123456789abcdef"]
        view = pane_view(remaining={**PANES["remaining"], "ids": ids})
        self.assertEqual(tuple(ids), view.remaining_ids)
        out = wire.encode_view("b", 1, view)
        data = json.loads(out)
        self.assertEqual(ids, data["view"]["remaining_ids"])
        self.assertNotIn("ids", data["view"]["remaining"])
        self.assertEqual(("b", 1, view), wire.decode_view(out))
        self.assertEqual(out, wire.encode_view("b", 1, wire.decode_view(out)[2]))
        self.assertNotIn("remaining_ids", json.loads(wire.encode_view("b", 1, pane_view(**PANES)))["view"])  # old bytes
        for value in ([], ["0123456789ABCDEF"], ["0" * 15], ["0" * 17], [7], "0123456789abcdef", None, ids * 21):
            with self.subTest(value=repr(value)[:60]):
                self.assertReason("view", wire.decode_view,
                                  json.dumps({**data, "view": {**data["view"], "remaining_ids": value}}).encode())
        fields = dict(zip(port.ViewModel.__slots__, view._key()))
        for value in (["0123456789abcdef"], ("0123456789ABCDEF",), ("x",)):
            with self.subTest(encode=repr(value)):
                self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**fields, "remaining_ids": value}))

    def test_pre_slice_views_decode_to_the_defaults(self) -> None:
        out = wire.encode_view("b", 1, VIEW)
        self.assertFalse({"board", "remaining", "topics"} & set(json.loads(out)["view"]))
        self.assertEqual(wire.encode_view("b", 1, pane_view(board={}, topics={"group": "", "topics": []})), out)
        _, _, got = wire.decode_view(out)
        self.assertEqual((got.board, got.remaining, got.topics), ({}, None, {"group": "", "topics": []}))
        self.assertEqual(got, VIEW)

    def test_encoder_refuses_a_non_canonical_pane(self) -> None:
        fields = dict(zip(port.ViewModel.__slots__, VIEW._key()))
        for name, value in (("board", {"bogus": 1}), ("remaining", "x"), ("topics", [])):
            with self.subTest(name=name):
                self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**fields, name: value}))

    def test_float_pane_numbers_go_out_as_round_ints(self) -> None:
        # FACEPORTGAP3CFIX: pane_values keeps finite floats, the wire has none; present() rounds half even
        topic = {**PANES["topics"]["topics"][0], "last_at": 1700000000.5}
        cases = [({"board": {"usage_pct": 42.5}}, "board", {"usage_pct": 42}),
                 ({"board": {"usage_pct": 43.5, "updated": 1700000001.5}}, "board",
                  {"usage_pct": 44, "updated": 1700000002}),
                 ({"remaining": {**PANES["remaining"], "updated": 1700000000.25}}, "remaining",
                  {**PANES["remaining"], "updated": 1700000000}),
                 ({"topics": {"group": "is", "topics": [topic]}}, "topics",
                  {"group": "is", "topics": [{**topic, "last_at": 1700000000}]})]
        for panes, name, expected in cases:
            with self.subTest(panes=repr(panes)[:80]):
                view = pane_view(**panes)
                out = wire.encode_view("b", 1, view)
                self.assertEqual(wire.decode_view(out), ("b", 1, view))
                sent = json.loads(out)["view"][name]
                self.assertEqual(json.dumps(sent, sort_keys=True), json.dumps(expected, sort_keys=True))

    def test_lone_surrogate_pane_text_is_stripped_so_the_view_encodes(self) -> None:
        # FACEPORTGAP3CFIX2: pane files are JSON on disk; "\ud800" there loads as a lone surrogate (category Cs)
        def loaded(value):
            return json.loads(json.dumps(value))  # ensure_ascii escapes it, json.loads turns it back into one

        lane = {"id": "l1", "doing": "a\ud800b"}
        row = {**PANE_ROW, "work": "\udfffte\udc00\ud800l"}
        topic = {**PANES["topics"]["topics"][0], "title": "A\ud800", "summary": "\ud800s\udfff"}
        astral = "\U0001F600"  # a valid pair stays
        cases = [
            ({"board": {"lanes": [lane, {"id": "\ud800", "doing": ""}], "queue_head": ["q\udfff", "\udc00"]}}, "board",
             {"lanes": [{"id": "l1", "doing": "ab"}], "queue_head": ["q"]}),
            ({"remaining": {**PANES["remaining"], "title": "K\ud800" + astral, "rows": [row]}}, "remaining",
             {**PANES["remaining"], "title": "K" + astral, "rows": [{**PANE_ROW, "work": "tel"}]}),
            ({"topics": {"group": "\ud800is", "topics": [topic, {**topic, "id": "b", "title": "\ud800"}]}}, "topics",
             {"group": "is", "topics": [{**topic, "title": "A", "summary": "s"}]}),
        ]
        for panes, name, expected in cases:
            with self.subTest(name=name):
                before = port.DROPPED[name]
                view = pane_view(**loaded(panes))
                self.assertIsInstance(view, port.ViewModel)
                self.assertEqual(port.DROPPED[name], before + 1)  # cleaned, so counted like other cleaned values
                out = wire.encode_view("b", 1, view)
                self.assertEqual(wire.decode_view(out), ("b", 1, view))
                self.assertEqual(json.loads(out)["view"][name], expected)

    def test_decoder_still_refuses_a_float_pane_number(self) -> None:
        data = json.loads(wire.encode_view("b", 1, pane_view(**PANES)))
        topic = {**PANES["topics"]["topics"][0], "last_at": "@"}
        places = [("board", {"usage_pct": "@"}), ("board", {"updated": "@"}),
                  ("remaining", {**PANES["remaining"], "updated": "@"}), ("topics", {"group": "is", "topics": [topic]})]
        for name, value in places:
            for number in ("42.5", "42.0", "1e3", "-0.0"):
                with self.subTest(name=name, number=number):
                    body = json.dumps({**data, "view": {**data["view"], name: value}}).replace('"@"', number)
                    self.assertReason("number", wire.decode_view, body.encode())

    def test_encoder_refuses_a_float_pane_built_past_present(self) -> None:
        fields = dict(zip(port.ViewModel.__slots__, VIEW._key()))
        for name, value in (("board", {"usage_pct": 42.5}), ("board", {"updated": 42.0}),
                            ("remaining", {**PANES["remaining"], "updated": 42.0})):
            with self.subTest(name=name, value=value):
                self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**fields, name: value}))

    def test_view_size_limit_holds_with_pane_data(self) -> None:
        view = pane_view(**PANES)
        out = wire.encode_view("b", 1, view)
        exact = out + b" " * (wire.MAX_VIEW_BYTES - len(out))
        self.assertEqual(len(exact), wire.MAX_VIEW_BYTES)
        self.assertEqual(wire.decode_view(exact), ("b", 1, view))
        self.assertReason("too_large", wire.decode_view, exact + b" ")


class TopicRecapWireTests(WireCase):
    """FACETOPICCMD1B: topic_open / recap commands and the two view flags on the wire."""

    def test_both_commands_round_trip(self) -> None:
        for command in (port.Command("topic_open", topic_id="is:plan-1.a_B"), port.Command("recap")):
            with self.subTest(name=command.name):
                out = wire.encode_command(command)
                self.assertEqual(wire.decode_command(out), command)
                self.assertEqual(wire.encode_command(wire.decode_command(out)), out)
        self.assertEqual(wire.decode_command(body(name="recap", fields={})), port.Command("recap"))
        self.assertReason("fields", wire.decode_command, body(name="recap", fields={"topic_id": "a"}))
        self.assertReason("fields", wire.decode_command, body(name="topic_open", fields={}))
        self.assertReason("fields", wire.decode_command,
                          body(name="topic_open", fields={"topic_id": "a", "text": "x"}))

    def test_flags_round_trip_true_and_false(self) -> None:
        for switch in (False, True):
            for recap in (False, True):
                view = pane_view(topic_switch=switch, recap=recap)
                with self.subTest(switch=switch, recap=recap):
                    self.assertEqual((view.topic_switch, view.recap), (switch, recap))
                    out = wire.encode_view("b", 2, view)
                    self.assertEqual(wire.decode_view(out), ("b", 2, view))
                    self.assertEqual(wire.encode_view("b", 2, wire.decode_view(out)[2]), out)
                    sent = json.loads(out)["view"]
                    self.assertEqual({k for k in ("topic_switch", "recap") if k in sent},
                                     {k for k, v in (("topic_switch", switch), ("recap", recap)) if v})
                    self.assertTrue(all(sent[k] is True for k in ("topic_switch", "recap") if k in sent))

    def test_both_false_is_byte_identical_and_old_fixtures_decode_to_false(self) -> None:
        out = wire.encode_view("b", 1, VIEW)
        self.assertEqual(wire.encode_view("b", 1, pane_view(topic_switch=False, recap=False)), out)
        self.assertFalse({"topic_switch", "recap"} & set(json.loads(out)["view"]))
        old = json.loads(out)  # the pre-slice view: no flag keys at all
        _, _, got = wire.decode_view(json.dumps(old).encode())
        self.assertEqual((got.topic_switch, got.recap), (False, False))
        explicit = {**old, "view": {**old["view"], "topic_switch": False, "recap": False}}
        self.assertEqual(wire.decode_view(json.dumps(explicit).encode())[2], got)  # like a pane at its default

    def test_a_non_bool_flag_on_the_wire_is_refused(self) -> None:
        data = json.loads(wire.encode_view("b", 1, VIEW))
        for name in ("topic_switch", "recap"):
            for value in (None, 0, 1, "x", "true", [], {}, -1):
                with self.subTest(name=name, value=repr(value)[:40]):
                    self.assertReason("view", wire.decode_view,
                                      json.dumps({**data, "view": {**data["view"], name: value}}).encode())
            for value in (1.0, 10**30):  # the number rules may answer first; any WireError is a refusal
                with self.subTest(name=name, value=value), self.assertRaises(WireError):
                    wire.decode_view(json.dumps({**data, "view": {**data["view"], name: value}}).encode())

    def test_encoder_refuses_a_non_bool_flag_built_past_present(self) -> None:
        fields = dict(zip(port.ViewModel.__slots__, VIEW._key()))
        for name in ("topic_switch", "recap"):
            for value in (0, 1, None, "x", 10**30):
                with self.subTest(name=name, value=repr(value)[:40]):
                    self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**fields, name: value}))


class ShowOlderWireTests(WireCase):
    """FACECILA4C: show_older / show_newest commands and the folded view field on the wire."""

    def test_both_commands_round_trip_and_refuse_any_field(self) -> None:
        for name in ("show_older", "show_newest"):
            with self.subTest(name=name):
                out = wire.encode_command(port.Command(name))
                self.assertEqual(wire.decode_command(out), port.Command(name))
                self.assertEqual(wire.encode_command(wire.decode_command(out)), out)
                for fields in ({"text": "a"}, {"n": 1}, {"topic_id": "a"}):
                    self.assertReason("fields", wire.decode_command, body(name=name, fields=fields))

    def test_folded_zero_is_omitted_and_old_views_decode_to_zero(self) -> None:
        out = wire.encode_view("b", 1, VIEW)
        self.assertNotIn("folded", json.loads(out)["view"])
        old = json.loads(out)
        self.assertEqual(wire.decode_view(out)[2].folded, 0)
        explicit = {**old, "view": {**old["view"], "folded": 0}}
        self.assertEqual(wire.decode_view(json.dumps(explicit).encode())[2], VIEW)

    def test_folded_round_trips_and_a_non_int_is_refused_both_ways(self) -> None:
        fields = dict(zip(port.ViewModel.__slots__, VIEW._key()))
        for good in (1, 100, wire.FOLDED_MAX):
            view = port.ViewModel(**{**fields, "folded": good})
            out = wire.encode_view("b", 1, view)
            self.assertEqual(wire.decode_view(out), ("b", 1, view))
            self.assertEqual(json.loads(out)["view"]["folded"], good)
        data = json.loads(wire.encode_view("b", 1, VIEW))
        for bad in (True, False, -1, 1.5, wire.FOLDED_MAX + 1, port.MAX_SIZE, "1", None, [], {}):
            with self.subTest(value=repr(bad)[:40]):
                self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**fields, "folded": bad}))
                with self.assertRaises(WireError):  # the number rules may answer first; any WireError is a refusal
                    wire.decode_view(json.dumps({**data, "view": {**data["view"], "folded": bad}}).encode())


JOBS = {"skipped": 0,
        "running": [{"id": f"job-{n}", "kind": "kod", "title": "Rapor", "state": "sürüyor", "stoppable": True,
                     "parent": None} for n in range(1, 9)],
        "done": []}
DETAIL = {"id": "job-1", "step": "Kaynakları okuyor", "next": "Taslağı yazacak", "blocked": "", "done": 2, "total": 5,
          "preview": "İlk paragraf", "at": "2026-12-22T09:30:00+00:00", "openable": False}


class QueuedJobsWireTests(WireCase):
    """AC2VIEW1: the optional queued pane on the wire; old three-key values keep their bytes."""

    ROW = {"id": "job-w", "kind": "kod", "title": "Sunum", "state": "sırada", "stoppable": True, "parent": None}

    def test_bad_queued_pane_is_refused_both_ways(self) -> None:
        view = pane_view(jobs={**JOBS, "queued": [self.ROW]})
        data = json.loads(wire.encode_view("b", 1, view))
        fields = dict(zip(port.ViewModel.__slots__, view._key()))
        for bad in ({**JOBS, "queued": None}, {**JOBS, "queued": JOBS["running"]}, {**JOBS, "running": [self.ROW]},
                    {**JOBS, "scheduled": []}, {**JOBS, "queued": [{**self.ROW, "path": "x"}]}):
            with self.subTest(bad=repr(bad)[-60:]):
                raw = json.dumps({**data, "view": {**data["view"], "jobs": bad}}).encode()
                self.assertReason("view", wire.decode_view, raw)
                self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**fields, "jobs": bad}))

    def test_queued_pane_round_trips_byte_stable(self) -> None:
        for jobs in (JOBS, {**JOBS, "queued": []}, {**JOBS, "queued": [self.ROW]}):
            view = pane_view(jobs=jobs)
            out = wire.encode_view("b", 1, view)
            self.assertEqual(("b", 1, view), wire.decode_view(out))
            self.assertEqual(out, wire.encode_view("b", 1, wire.decode_view(out)[2]))
            self.assertEqual("queued" in jobs, b'"queued"' in out)


class JobDetailWireTests(WireCase):
    """AC3PORT1: job_detail on the wire; absent at its default, a bad row refuses the view, nothing is repaired."""

    def test_bad_job_detail_is_refused_both_ways(self) -> None:
        view = pane_view(jobs=JOBS, job_detail=[DETAIL])
        data = json.loads(wire.encode_view("b", 1, view))
        nine = [{**DETAIL, "id": f"job-{n}"} for n in range(1, 10)]
        bad_rows = [{**DETAIL, "path": "x"}, {k: v for k, v in DETAIL.items() if k != "at"}, {**DETAIL, "id": "job-9"},
                    {**DETAIL, "step": "x" * 121}, {**DETAIL, "preview": "a\u202eb"}, {**DETAIL, "done": 6},
                    {**DETAIL, "at": "dün"}, {**DETAIL, "openable": 0}]
        for value in (None, [], {}, "x", 1, [DETAIL, DETAIL], nine, *([row] for row in bad_rows)):
            with self.subTest(decode=repr(value)[:60]):
                self.assertReason("view", wire.decode_view,
                                  json.dumps({**data, "view": {**data["view"], "job_detail": value}}).encode())
        fields = dict(zip(port.ViewModel.__slots__, view._key()))
        looks_right = (type("Row", (dict,), {})(DETAIL),), type("Rows", (tuple,), {})((DETAIL,))  # equal, not plain
        for value in (None, [DETAIL], [], (DETAIL, DETAIL), tuple(nine), *((row,) for row in bad_rows),
                      5, (5,), (None,), ({**DETAIL, "done": 1.0},), *looks_right):
            with self.subTest(encode=repr(value)[:60]):
                self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**fields, "job_detail": value}))

    def test_job_detail_without_its_jobs_is_refused(self) -> None:
        view = pane_view(jobs=JOBS, job_detail=[DETAIL])
        data = json.loads(wire.encode_view("b", 1, view))
        del data["view"]["jobs"]
        self.assertReason("view", wire.decode_view, json.dumps(data).encode())
        fields = dict(zip(port.ViewModel.__slots__, view._key()))
        self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**fields, "jobs": None}))

    def test_old_view_without_job_detail_decodes_to_the_default(self) -> None:
        for old in (VIEW, pane_view(jobs=JOBS)):
            out = wire.encode_view("b", 1, old)
            self.assertNotIn("job_detail", json.loads(out)["view"])  # old bytes, so an old window still reads them
            self.assertEqual((), wire.decode_view(out)[2].job_detail)
            self.assertEqual(old, wire.decode_view(out)[2])

    def test_job_detail_round_trips(self) -> None:
        full = [{**DETAIL, "id": f"job-{n}", "step": "ş" * 120, "next": "ğ" * 120, "blocked": "ı" * 120,
                 "preview": "\u20ac" * 600, "done": 999, "total": 999, "openable": True} for n in range(1, 9)]
        mixed = [{**DETAIL, "id": "job-9"}, DETAIL, {**DETAIL, "id": "job-2", "blocked": "\u26a0\ufe0f bekliyor"}]
        for rows, kept in (([DETAIL], 1), (full, 8), (mixed, 2)):  # what present() keeps is always sendable
            view = pane_view(jobs=JOBS, job_detail=rows)
            with self.subTest(rows=len(rows)):
                self.assertEqual(kept, len(view.job_detail))
                out = wire.encode_view("b", 1, view)
                self.assertEqual([dict(r) for r in view.job_detail], json.loads(out)["view"]["job_detail"])
                self.assertEqual(("b", 1, view), wire.decode_view(out))
                self.assertEqual(out, wire.encode_view("b", 1, wire.decode_view(out)[2]))
        self.assertEqual(tuple(full), pane_view(jobs=JOBS, job_detail=full).job_detail)


class WarmWireTests(WireCase):
    """E1SHOW1: warm on the wire; absent without a source, a bad value refuses the view both ways."""

    WARM = {"on": True, "minutes": 12}

    def test_neg_bad_warm_field_is_refused(self) -> None:
        view = pane_view(warm=self.WARM)
        data = json.loads(wire.encode_view("b", 1, view))
        fields = dict(zip(port.ViewModel.__slots__, view._key()))
        bad = (0, "x", [], {}, {"on": True}, {"on": 1, "minutes": 5}, {"on": True, "minutes": "5"},
               {"on": True, "minutes": 31}, {"on": False, "minutes": 5}, {**self.WARM, "session": "s-1"})
        for value in (None, *bad):  # null is no way to say "no source"
            with self.subTest(decode=repr(value)):
                self.assertReason("view", wire.decode_view,
                                  json.dumps({**data, "view": {**data["view"], "warm": value}}).encode())
        for value in bad:
            with self.subTest(encode=repr(value)):
                self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**fields, "warm": value}))
        class Odd(dict):
            """Same bytes and equal to WARM after the round trip, so only the exact type check can refuse it."""
        self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**fields, "warm": Odd(self.WARM)}))

    def test_neg_missing_warm_field_shows_no_chip(self) -> None:
        out = wire.encode_view("b", 1, VIEW)
        self.assertNotIn("warm", json.loads(out)["view"])  # old bytes, so an old window still reads them
        self.assertIsNone(wire.decode_view(out)[2].warm)

    def test_warm_round_trips(self) -> None:
        for warm in (self.WARM, {"on": True, "minutes": 0}, {"on": False, "minutes": 0}):
            with self.subTest(warm=warm):
                view = pane_view(warm=warm)
                out = wire.encode_view("b", 1, view)
                self.assertEqual(warm, json.loads(out)["view"]["warm"])
                self.assertEqual(("b", 1, view), wire.decode_view(out))


class SendIdWireTests(WireCase):
    """NITROONCE1: the id of a send on the wire; a send without one keeps its old bytes."""

    ID = "0123456789abcdef" * 2

    def test_a_send_with_an_id_round_trips(self) -> None:
        command = port.Command("send_text", text="merhaba", send_id=self.ID)
        out = wire.encode_command(command)
        self.assertEqual({"text": "merhaba", "send_id": self.ID}, json.loads(out)["fields"])
        self.assertEqual(command, wire.decode_command(out))
        self.assertEqual(out, wire.encode_command(wire.decode_command(out)))

    def test_neg_a_send_without_an_id_does_not_name_the_field(self) -> None:
        out = wire.encode_command(port.Command("send_text", text="merhaba"))
        self.assertEqual(b'{"fields":{"text":"merhaba"},"name":"send_text","wire":1}', out)
        self.assertEqual("", wire.decode_command(out).send_id)

    def test_neg_an_odd_id_or_one_on_another_command_never_decodes(self) -> None:
        for bad in ("", self.ID[1:], self.ID + "0", self.ID.upper(), "g" * 32, "\u0661" * 32, 1, None, True, [], {}):
            with self.subTest(repr(bad)):
                self.assertReason("fields", wire.decode_command,
                                  body(name="send_text", fields={"text": "a", "send_id": bad}))
        self.assertReason("fields", wire.decode_command, body(name="send_text", fields={"send_id": self.ID}))
        self.assertReason("fields", wire.decode_command, body(name="talk_start", fields={"send_id": self.ID}))
        self.assertReason("fields", wire.encode_command, port.Command("send_text", text="a", send_id="x"))


class PairLockedWireTests(WireCase):
    """NITROONCE1: the 429 pair answer names whole minutes and nothing else."""

    def test_the_minutes_round_trip(self) -> None:
        self.assertEqual((429, 24 * 60), (wire.STATUS_BUSY, wire.MAX_LOCK_MINUTES))
        for minutes in (1, 5, wire.MAX_LOCK_MINUTES):
            self.assertEqual(minutes, wire.decode_pair_locked(wire.encode_pair_locked(minutes)))
        self.assertEqual({"wire": wire.WIRE, "locked": 5}, json.loads(wire.encode_pair_locked(5)))

    def test_neg_odd_minutes_never_pass(self) -> None:
        for bad in (0, -1, wire.MAX_LOCK_MINUTES + 1, True, "5", None, [5]):
            with self.subTest(repr(bad)):
                self.assertReason("locked", wire.encode_pair_locked, bad)
                self.assertReason("locked", wire.decode_pair_locked, body(locked=bad))
        for bad in (2.0, 5e300):
            self.assertReason("number", wire.encode_pair_locked, bad)
            self.assertReason("number", wire.decode_pair_locked, body(locked=bad))
        self.assertReason("shape", wire.decode_pair_locked, body(locked=5, code="12345678"))
        for raw in (b"", b"{", b"[]", None, "x", b" " * (wire.MAX_COMMAND_BYTES + 1)):
            self.assertOnlyWireError(wire.decode_pair_locked, raw)
            with self.assertRaises(WireError):
                wire.decode_pair_locked(raw)


class HoloWireTests(WireCase):
    """E2WIRE1: the open card goes over the wire exactly as the port knows it, or the whole answer is refused."""

    CARD = {"kind": "text", "title": "a.md", "text": "bir\niki"}

    def test_the_open_card_round_trips(self):
        for card in (self.CARD, {"kind": "table", "title": "a.csv", "text": "a,b"}):
            view = card_view(card)
            self.assertEqual(("b", 1, view), wire.decode_view(wire.encode_view("b", 1, view)))

    def test_an_old_service_without_the_field_shows_no_card(self):
        data = json.loads(wire.encode_view("b", 1, VIEW))
        self.assertNotIn("holo", data["view"])
        self.assertIsNone(wire.decode_view(json.dumps(data).encode())[2].holo)

    def test_neg_a_card_of_another_shape_is_refused_both_ways(self):
        view = card_view(self.CARD)
        data = json.loads(wire.encode_view("b", 1, view))
        fields = dict(zip(port.ViewModel.__slots__, view._key()))
        bad = ("x", 1, [], {}, {**self.CARD, "kind": "image"}, {**self.CARD, "text": " "}, {**self.CARD, "text": 5},
               {**self.CARD, "text": "x" * (port.MAX_HOLO_CHARS + 1)}, {**self.CARD, "path": "C:/x"},
               {"kind": "text", "title": "a.md"})
        for value in bad:
            with self.subTest(str(value)[:60]):
                raw = json.dumps({**data, "view": {**data["view"], "holo": value}}).encode()
                self.assertReason("view", wire.decode_view, raw)
                self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**fields, "holo": value}))
        null = json.dumps({**data, "view": {**data["view"], "holo": None}}).encode()
        self.assertReason("view", wire.decode_view, null)

    def test_neg_a_card_that_only_looks_right_after_json_is_not_sent(self):
        class Card(dict):
            pass

        class Text(str):
            pass

        fields = dict(zip(port.ViewModel.__slots__, card_view(self.CARD)._key()))
        for value in (Card(self.CARD), {**self.CARD, "text": Text("bir")}):
            with self.subTest(type(value).__name__):
                self.assertReason("view", wire.encode_view, "b", 1, port.ViewModel(**{**fields, "holo": value}))


class AsPictureWireTests(WireCase):
    """ASIMAGE2: "as_picture" travels like "failed", and only to a window that asks for it."""

    def setUp(self):
        self.view = port.present([{"id": 1, "kind": "text", "who": "salih", "text": "a"},
                                  {"id": 2, "kind": "text", "who": "jarvis", "text": "b", "as_picture": True},
                                  {"id": 3, "kind": "text", "who": "jarvis", "text": "c"}],
                                 {"ring": "idle"}, "Odak", "sesli", "large", "ok")

    def mutated(self, value, at=2):
        data = json.loads(wire.encode_view("b", 1, self.view))
        data["view"]["rows"][at]["as_picture"] = value
        return json.dumps(data, ensure_ascii=False).encode("utf-8")

    def test_round_trip_and_only_a_true_one_is_written(self):
        out = wire.encode_view("b", 1, self.view)
        self.assertEqual(wire.decode_view(out), ("b", 1, self.view))
        rows = json.loads(out)["view"]["rows"]
        self.assertEqual([r.get("as_picture") for r in rows], [None, True, None])

    def test_neg_a_row_without_it_or_with_a_non_bool_is_false(self):
        self.assertIs(wire.decode_view(self.mutated(True))[2].rows[2].as_picture, True)
        for value in (None, 1, 0, "true", "", [], [True], {}):
            with self.subTest(repr(value)):
                self.assertIs(wire.decode_view(self.mutated(value))[2].rows[2].as_picture, False)

    def test_neg_only_a_row_of_jarvis_is_a_picture(self):
        for who in ("Salih", "Sistem"):
            with self.subTest(who):
                data = json.loads(self.mutated(True))
                data["view"]["rows"][2]["who"] = who
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.assertEqual([r.as_picture for r in wire.decode_view(raw)[2].rows], [False, True, False])

    def test_neg_a_view_for_a_window_that_does_not_ask_is_the_old_one(self):
        plain = port.ViewModel(**{**{s: getattr(self.view, s) for s in port.ViewModel.__slots__}, "rows": tuple(
            port.Row(**{**{s: getattr(r, s) for s in port.Row.__slots__}, "as_picture": False}) for r in self.view.rows)})
        out = wire.encode_view("b", 1, wire.without_pictures(self.view))
        self.assertNotIn(b"as_picture", out)
        self.assertEqual(out, wire.encode_view("b", 1, plain))
        self.assertEqual(wire.decode_view(out)[2], plain)

    def test_neg_a_non_bool_is_not_sent(self):
        for value in (None, 1, 0, "true", [True]):
            row = port.Row(1, "text", "JARVIS", "", "x", "", as_picture=value)
            bad = port.ViewModel((row,), "idle", "", port.MODES[0], "large")
            for name, sent in (("asks", bad), ("does not ask", wire.without_pictures(bad))):
                with self.subTest(value=repr(value), window=name):
                    self.assertReason("view", wire.encode_view, "b", 1, sent)


if __name__ == "__main__":
    unittest.main()
