"""FACEPORT1: window view model, closed command set and fake service.

Guarantees under test: present() shows the window's last N rows with labels, chips and
open approval cards; ring/focus/mode come from the caller; commands are a closed set with
typed refusals; no exception escapes; the module imports no Qt, no talk_* and no I/O, and
nothing in jarvis/ imports it.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import re
import unicodedata
import unittest
from pathlib import Path

from jarvis import conv_request
from jarvis.face import board, net_server, port, wire
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each

ROOT = Path(__file__).resolve().parents[1]
TS = "2026-11-25T10:56:00+03:00"
STATUS = {"ring": "thinking"}


def entry(**fields):
    base = {"id": 1, "ts": TS, "source": "pc", "who": "salih", "kind": "text", "text": "merhaba"}
    base.update(fields)
    return base


def view(entries, window="small", focus="Proje", mode="yazili", status=STATUS):
    return port.present(entries, status, focus, mode, window, link="ok")


class Liar(str):
    """str subclass that claims to equal anything."""

    def __eq__(self, other):
        return True

    __hash__ = str.__hash__


class Alias(str):
    """str key that hashes like another string and equals anything."""

    def __eq__(self, other):
        return True

    def __hash__(self):
        return hash(self.target)


def alias(text, target):
    key = Alias(text)
    key.target = target
    return key


def swap_key(mapping, key, text="zz"):
    """Copy of mapping whose literal key is replaced by an Alias that poses as it."""
    out = {k: v for k, v in mapping.items() if k != key}
    out[alias(text, key)] = mapping[key]
    return out


CARD =entry(id=9, who="jarvis", kind="approval_card", card_id="card-abc", text="Dosya yazilsin mi?")


class PresentTests(unittest.TestCase):
    def test_text_row_fields(self):
        row = view([entry()]).rows[0]
        self.assertEqual((row.who, row.label, row.text, row.time), ("Salih", "", "merhaba", "10:56"))

    def test_telegram_salih_row_is_telefon(self):
        self.assertEqual(view([entry(source="telegram")]).rows[0].label, "Telefon")
        self.assertEqual(view([entry(source="telegram", who="jarvis")]).rows[0].label, "")

    def test_transcript_row_label(self):
        self.assertEqual(view([entry(kind="transcript")]).rows[0].label, "Anladığım:")

    def test_attachment_is_chip(self):
        att = {"sha256": "0" * 64, "path": "C:\\x\\rapor.pdf", "name": "rapor.pdf", "size": 1200}
        chip = view([entry(kind="file", attachments=[att])]).rows[0].chips[0]
        self.assertEqual(chip, port.Chip("rapor.pdf", 1200, "pdf"))

    def test_open_card_row_has_two_buttons(self):
        vm = view([CARD])
        self.assertEqual(vm.rows[0].card_id, "card-abc")
        self.assertEqual(vm.rows[0].buttons, port.BUTTONS)
        self.assertEqual(vm.open_cards, frozenset({"card-abc"}))

    def test_resolved_card_has_no_buttons(self):
        vm = view([dict(CARD, state="APPROVED")])
        self.assertEqual((vm.rows[0].buttons, vm.open_cards), ((), frozenset()))

    def test_status_fields_are_taken_not_recomputed(self):
        for ring in port.RING_STATES:
            vm = port.present([CARD], {"ring": ring}, "Odak", "sesli", "large", link="ok")
            self.assertEqual((vm.ring, vm.focus_label, vm.mode, vm.window), (ring, "Odak", "sesli", "large"))
        self.assertEqual(view([], focus=None).focus_label, "")

    def test_deterministic(self):
        entries = [entry(id=i, text=f"t{i}") for i in range(50)] + [CARD]
        self.assertEqual(view(entries), view(entries))

    def test_bad_inputs_are_refused(self):
        cases = [
            ("x", STATUS, None, "yazili", "small"),
            ([], {"ring": "dancing"}, None, "yazili", "small"),
            ([], None, None, "yazili", "small"),
            ([], STATUS, 7, "yazili", "small"),
            ([], STATUS, None, "loud", "small"),
            ([], STATUS, None, "yazili", 30),
        ]
        for args in cases:
            self.assertIsInstance(port.present(*args), port.Refusal, args)

    def test_window_shows_only_last_n_of_10k(self):
        entries = [entry(id=i) for i in range(10_000)]
        for size, n in port.WINDOW_ROWS.items():
            rows = view(entries, window=size).rows
            self.assertEqual([r.entry_id for r in rows], list(range(10_000 - n, 10_000)))

    def test_window_shows_every_entry_when_log_is_shorter(self):
        for size, n in port.WINDOW_ROWS.items():
            for length in sorted({0, 1, n // 2, n // 2 + 1, n - 1, n, n + 1, 20, 29, 150, 199, 201}):
                for kind in (list, tuple):
                    rows = view(kind(entry(id=i) for i in range(length)), window=size).rows
                    want = list(range(max(0, length - n), length)) if n else []
                    self.assertEqual([r.entry_id for r in rows], want, (size, length, kind))

    def test_str_subclass_never_matches_a_known_value(self):
        for fields in [{"kind": Liar("kabartma")}, {"who": Liar("mallory")}, {"kind": Liar("text")}]:
            self.assertEqual(view([entry(**fields)]).rows[0].kind, "unsupported", fields)
        self.assertEqual(view([entry(source=Liar("pc"))]).rows[0].label, "")
        vm = view([dict(CARD, state=Liar("APPROVED"))])
        self.assertEqual((vm.rows[0].buttons, vm.open_cards), ((), frozenset()))
        att = {"name": "x.png", "kind": Liar("exe")}
        self.assertEqual(view([entry(kind="file", attachments=[att])]).rows[0].chips[0].kind, "png")
        self.assertIsInstance(port.present([], {"ring": Liar("dancing")}, None, "yazili", "small"), port.Refusal)
        self.assertIsInstance(port.present([], STATUS, None, Liar("loud"), Liar("huge")), port.Refusal)

    def test_liar_window_alone_is_refused(self):
        # every other input valid, so only the exact-type guard on window can refuse
        self.assertIsInstance(port.present([], STATUS, None, "yazili", "small", link="ok"), port.ViewModel)
        self.assertIsInstance(port.present([], STATUS, None, "yazili", Liar("small")), port.Refusal)

    def test_records_refuse_delete(self):
        vm = view([CARD])
        cmd = port.validate({"name": "card_tap", "card_id": "card-abc", "choice": "approve"}, vm)
        self.assertIsInstance(cmd, port.Command)
        for record, field in [(vm, "rows"), (vm, "open_cards"), (vm.rows[0], "card_id"), (cmd, "name")]:
            with self.assertRaises(AttributeError, msg=(type(record).__name__, field)):
                delattr(record, field)
            self.assertTrue(hasattr(record, field), field)

    def test_liar_who_or_kind_never_renders_a_real_row(self):
        # each case renders a real row (or an open card) if the exact-type guard on kind/who is loosened
        for fields in [{"who": Liar("salih")}, {"who": Liar("jarvis")}, {"kind": Liar("text"), "card_id": "card-x"},
                       {"kind": Liar("approval_card"), "card_id": "card-x"}]:
            vm = view([entry(**fields)])
            row = vm.rows[0]
            self.assertIs(type(row.kind), str, fields)
            self.assertEqual((row.kind, row.who, row.text, row.card_id, row.buttons, vm.open_cards),
                             ("unsupported", "Sistem", port.UNSUPPORTED, None, (), frozenset()), fields)

    def test_container_subclass_is_refused(self):
        class Many(list):
            def __getitem__(self, index):
                return [entry(id=i) for i in range(500)]

        for kind in (list, tuple):
            sub = type("Sub", (kind,), {})
            self.assertIsInstance(port.present(sub([entry()]), STATUS, None, "yazili", "small"), port.Refusal)
            att = sub([{"name": "a.pdf", "size": 1}])
            self.assertEqual(view([entry(kind="file", attachments=att)]).rows[0].chips, ())
        self.assertIsInstance(port.present(Many([entry()]), STATUS, None, "yazili", "small"), port.Refusal)

    def test_metaclass_eq_subclass_is_refused(self):
        # a metaclass __eq__ fools `type(x) in (...)`; only identity checks refuse these
        meta = type("Meta", (type,), {"__eq__": lambda cls, other: True, "__hash__": type.__hash__})
        many = meta("Many", (list,), {"__getitem__": lambda self, index: [entry(id=i) for i in range(500)]})
        self.assertIsInstance(port.present(many([entry()]), STATUS, None, "yazili", "small"), port.Refusal)
        att = meta("Att", (list,), {})([{"name": "a.pdf", "size": 1}])
        self.assertEqual(view([entry(kind="file", attachments=att)]).rows[0].chips, ())
        sneaky_id = meta("Id", (int,), {})(7)
        self.assertIsNone(view([entry(id=sneaky_id)]).rows[0].entry_id)

    def test_aliased_or_non_str_keys_are_not_plain(self):
        self.assertIsInstance(port.present([], swap_key(STATUS, "ring"), None, "yazili", "small"), port.Refusal)
        self.assertIsInstance(port.present([], {**STATUS, 1: "x"}, None, "yazili", "small"), port.Refusal)
        for bad in [swap_key(entry(), "who"), swap_key(entry(), "kind"), {**entry(), 1: "x"}]:
            row = view([bad]).rows[0]
            self.assertEqual((row.kind, row.who, row.text), ("unsupported", "Sistem", port.UNSUPPORTED))
        for att in [swap_key({"name": "a.pdf", "size": 1}, "name"), {"name": "a.pdf", "size": 1, 2: "x"}]:
            chip = view([entry(kind="file", attachments=[att])]).rows[0].chips[0]
            self.assertEqual(chip, port.Chip("dosya", None, "file"))

    def test_dict_subclass_is_not_a_plain_mapping(self):
        class Sub(dict):
            pass

        self.assertEqual(view([Sub(entry())]).rows[0].kind, "unsupported")
        chip = view([entry(kind="file", attachments=[Sub(name="a.pdf", size=1)])]).rows[0].chips[0]
        self.assertEqual(chip, port.Chip("dosya", None, "file"))
        self.assertIsInstance(port.present([], Sub(STATUS), None, "yazili", "small"), port.Refusal)

    def test_row_text_is_cleaned_original_kept(self):
        def check(text):
            original = entry(text=text)
            shown = view([original]).rows[0].text
            self.assertFalse(any(unicodedata.category(c).startswith("C") for c in shown if c not in "\n\t"))
            self.assertEqual(original["text"], text)

        each(self, [t for t in HOSTILE_TEXT if type(t) is str] + ["a\u200bb\u2067c\x07"], check)
        self.assertEqual(view([entry(text="a\u202eb\u200bc")]).rows[0].text, "abc")

    def test_unknown_kind_is_neutral_row_not_dropped(self):
        bad = [entry(kind="kabartma"), entry(who="mallory"), "not a mapping", None,
               entry(kind="approval_card", card_id="x y"), entry(text=deep_json())]
        rows = view(bad + [entry(id=2)]).rows
        self.assertEqual(len(rows), 7)
        for row in rows[:5]:
            self.assertEqual((row.kind, row.text, row.buttons), ("unsupported", port.UNSUPPORTED, ()))
        self.assertEqual(rows[6].entry_id, 2)

    def test_hostile_chip_names_are_cleaned(self):
        def check(part):
            att = {"path": f"C:\\in\\{part}", "name": f"..\\..\\{part}\u202e\x00:evil.png"}
            chip = view([entry(kind="file", attachments=[att])]).rows[0].chips[0]
            self.assertTrue(chip.name)
            for bad in ("\\", "/", ":", "\x00", "\u202e"):
                self.assertNotIn(bad, chip.name)
            self.assertEqual(att["path"], f"C:\\in\\{part}")

        each(self, HOSTILE_PATH_PARTS, check)

    def test_hostile_values_never_raise(self):
        class Boom(dict):
            def get(self, *a):
                raise RecursionError("deep")

        for value in list(HOSTILE_NUMBERS) + [deep_json(), Boom(), {"size": 10**400}]:
            entries = [entry(attachments=[value], ts=value, id=value), Boom(), value]
            self.assertIsInstance(view(entries), port.ViewModel)
        self.assertIsInstance(port.present([], Boom(), None, "yazili", "small"), port.Refusal)


VALID = [
    {"name": "send_text", "text": "selam"},
    {"name": "talk_start"},
    {"name": "talk_stop"},
    {"name": "attach_file", "path": "C:\\Users\\s\\rapor.pdf"},
    {"name": "attach_screenshot"},
    {"name": "set_mode", "mode": "sesli"},
    {"name": "card_tap", "card_id": "card-abc", "choice": "approve"},
    {"name": "resize", "size": "large"},
]


class CommandTests(unittest.TestCase):
    def test_the_accepted_send_ids_of_a_view_are_few_distinct_and_well_formed(self):  # NITROONCE1FIX, CDX F1
        full = tuple("%032x" % n for n in range(port.SENT_IDS))
        for good in (None, (), ("a" * 32,), full):
            self.assertTrue(port.is_sent_ids(good), good)
        for bad in ([], ["a" * 32], "a" * 32, full + ("f" * 32,), ("a" * 32, "a" * 32), ("a" * 31,), ("A" * 32,),
                    (1,), (None,), 0, {}):
            self.assertFalse(port.is_sent_ids(bad), bad)

    def test_a_view_says_no_start_unless_the_service_says_yes(self):  # OWNWIN1
        vm = port.present([], {"ring": "idle"}, None, "yazili", "small", "ok")
        self.assertIs(vm.can_start, False)
        self.assertIs(port.device_view(port.common_view(vm), {}).can_start, False)
        # the private layer of a device cannot claim it: only the service writes it
        self.assertIs(port.device_view(port.common_view(vm), {"can_start": True}).can_start, False)
        slots = {name: getattr(vm, name) for name in port.ViewModel.__slots__}
        self.assertIs(port.ViewModel(**{**slots, "can_start": True}).can_start, True)

    def test_closed_set_each_valid_command_is_typed(self):
        self.assertEqual({c["name"] for c in VALID} | {"talk_cancel", "send_to_phone", "pair_code", "transcript_clear",
                                                         "topic_open", "recap", "attach_blob", "detach",
                                                         "attachment_to_phone", "stop_job", "speak_request", "speak_stop", "conveyor_control",
                                                         "show_older", "show_newest", "remaining_add", "remaining_remove",
             "remaining_start", "output_get",  # FACECILA4C, AC2VIEW1
             "phone_approve_on", "phone_approve_off",  # PHONETOGGLESW1
             "brain_choice",  # BRAINPICK3A
             "alert_seen",  # E3PORT1
             "view_open", "view_close",  # E2WIRE1
             "work_go"},  # VXMARK1
                         set(port.COMMANDS))
        vm = view([CARD])
        for command in VALID:
            result = port.validate(command, vm)
            self.assertIsInstance(result, port.Command, command)
            self.assertEqual(result.name, command["name"])

    def test_start_command_is_refused_from_the_phone(self):  # AC2VIEW1
        vm = view([entry()])
        start = {"name": "remaining_start", "item_id": "0123456789abcdef"}
        for device in (None, "0123456789abcdef", port.LOCAL_DEVICE):
            self.assertEqual(port.Refusal("local_only"), port.validate(start, vm, "remote", device))
        self.assertEqual("remaining_start", port.validate(start, vm).name)

    def test_neg_phone_approve_switch_is_refused_from_the_phone(self):  # PHONETOGGLESW1
        vm = view([entry()])
        for name in ("phone_approve_on", "phone_approve_off"):
            for shown in (vm, None):
                for device in (None, "0123456789abcdef", port.LOCAL_DEVICE):
                    with self.subTest(name=name, device=device, shown=shown is not None):
                        self.assertEqual(port.Refusal("local_only"),
                                         port.validate({"name": name}, shown, "remote", device))
            self.assertEqual(name, port.validate({"name": name}, vm).name)

    def test_brain_choice_is_the_same_command_from_a_remote_origin(self):  # BRAINPICK3A; HOSTPACK2
        vm = view([entry()])
        pick = {"name": "brain_choice", "family": "opus", "effort": "max"}
        for device in (None, "0123456789abcdef", port.LOCAL_DEVICE):
            self.assertEqual(port.Command("brain_choice", family="opus", effort="max"),
                             port.validate(pick, vm, "remote", device))  # CHANGED ASSERT (HOSTPACK2, Salih 30 Ara 13:36)
        self.assertEqual(port.Command("brain_choice", family="opus", effort="max"), port.validate(pick, vm))
        for bad in ({"name": "brain_choice"}, {**pick, "family": 7}, {**pick, "extra": 1}):  # the same refusal too
            self.assertIs(port.Refusal, type(port.validate(bad, vm, "remote", "0123456789abcdef")))
            self.assertEqual(port.validate(bad, vm), port.validate(bad, vm, "remote", "0123456789abcdef"))

    def test_neg_the_other_local_only_commands_stay_local_only(self):
        """HOSTPACK2: only brain_choice left the list. port judges these; net_server.REMOTE_COMMANDS keeps the rest out."""
        vm = view([entry()])
        for device in (None, "0123456789abcdef", port.LOCAL_DEVICE):
            self.assertEqual({"pair_code", "remaining_start", "work_go", "phone_approve_on", "phone_approve_off",
                              "view_open", "view_close"},
                             {name for name in port.COMMANDS
                              if port.validate({"name": name}, vm, "remote", device) == port.Refusal("local_only")})
        self.assertEqual({"pair_code", "remaining_start", "work_go", "phone_approve_on", "phone_approve_off",
                          "view_open", "view_close", "card_tap", "attach_screenshot", "attach_file", "send_to_phone",
                          "resize", "recap"}, set(port.COMMANDS) - net_server.REMOTE_COMMANDS)

    def test_neg_remote_device_cannot_open_view(self):  # E2WIRE1
        shown = reply_view(reply_row(output_chip()))
        ask = {"name": "view_open", "entry_id": REPLY, "index": 0}
        for command in (ask, {"name": "view_close"}):
            for vm in (shown, None):
                for device in (None, "0123456789abcdef", port.LOCAL_DEVICE):
                    with self.subTest(name=command["name"], device=device, shown=vm is not None):
                        self.assertEqual(port.Refusal("local_only"), port.validate(command, vm, "remote", device))
        self.assertEqual(port.Command("view_open", entry_id=REPLY, index=0), port.validate(ask, shown))
        self.assertEqual(port.Command("view_close"), port.validate({"name": "view_close"}, shown))

    def test_neg_view_open_needs_a_file_chip_of_a_shown_answer(self):  # E2WIRE1
        shown = reply_view(reply_row(output_chip()))
        for entry_id, index, vm in ((REPLY, 1, shown), (REPLY, -1, shown), (REPLY, True, shown), (REPLY, "0", shown),
                                    ("reply:none", 0, shown), (3, 0, shown), (REPLY, 0, None), (REPLY, 0, reply_view())):
            with self.subTest(entry_id=entry_id, index=index, shown=vm is not None):
                answer = port.validate({"name": "view_open", "entry_id": entry_id, "index": index}, vm)
                self.assertEqual(port.Refusal("unknown_output"), answer)

    def test_neg_a_card_of_another_shape_is_not_canonical(self):  # E2WIRE1
        good = {"kind": "text", "title": "rapor.md", "text": "bir\n\tiki"}
        for fine in (None, good, {**good, "kind": "table"}, {**good, "title": ""},
                     {**good, "text": "a" * port.MAX_HOLO_CHARS}, {**good, "title": "a" * port.MAX_LABEL_CHARS}):
            self.assertTrue(port.is_canonical_holo(fine), repr(fine)[:80])
        for bad in ({}, [], "text", 3, {"kind": "text", "title": "a"}, {**good, "path": "C:/x"},
                    {**good, "kind": "image"}, {**good, "kind": "kabartma"}, {**good, "kind": Liar("kabartma")},
                    {**good, "kind": None}, {**good, "title": None}, {**good, "title": "a\nb"},
                    {**good, "title": "a\u202eb"}, {**good, "title": "a" * (port.MAX_LABEL_CHARS + 1)},
                    {**good, "text": None}, {**good, "text": ""}, {**good, "text": " \n\t"},
                    {**good, "text": "a\x07b"}, {**good, "text": "a\u200bb"}, {**good, "text": "a\r\nb"},
                    {**good, "text": "a" * (port.MAX_HOLO_CHARS + 1)}, {**good, "text": Liar("a")}):
            with self.subTest(bad=repr(bad)[:80]):
                self.assertFalse(port.is_canonical_holo(bad))

    def test_neg_the_open_card_is_not_in_the_shared_view(self):  # E2WIRE1
        card = {"kind": "text", "title": "", "text": "a"}
        vm = port.ViewModel((), "idle", "", "yazili", "normal", holo=card)
        self.assertIsNone(port.common_view(vm).holo)
        self.assertEqual(card, port.device_view(port.common_view(vm), {"holo": card}).holo)

    def test_neg_brain_choice_takes_exactly_two_strings(self):  # BRAINPICK3A
        vm = view([entry()])
        good = {"name": "brain_choice", "family": "opus", "effort": ""}
        self.assertEqual("", port.validate(good, vm).effort)
        for field in ("family", "effort"):
            for bad in (None, 5, True, ["opus"], {"a": 1}, Liar("opus")):
                with self.subTest(field=field, bad=repr(bad)[:40]):
                    self.assertIs(port.Refusal, type(port.validate({**good, field: bad}, vm)))
            missing = {k: v for k, v in good.items() if k != field}
            self.assertIs(port.Refusal, type(port.validate(missing, vm)))

    def test_start_command_takes_only_a_host_item_id(self):  # AC2VIEW1
        vm = view([entry()])
        for bad in ("", "0123456789abcde", "0123456789abcdef0", "0123456789ABCDEF", "0123456789abcdeg",
                    "0123456789abcdef\n", "\u0661" * 16, Liar("0123456789abcdef"), None, 5, ["0123456789abcdef"]):
            with self.subTest(bad=repr(bad)):
                self.assertIs(port.Refusal, type(port.validate({"name": "remaining_start", "item_id": bad}, vm)))
        self.assertEqual(port.Refusal("unknown_item"), port.validate({"name": "remaining_start", "item_id": "x"}, vm))

    def test_unknown_command_or_extra_field_refused(self):
        bad = [{"name": "rm_rf"}, {"name": "SEND_TEXT", "text": "a"}, {}, None, "send_text",
               {"name": 1}, {"name": "talk_start", "x": 1}, {"name": "send_text"},
               {"name": "send_text", "text": "a", "path": "b"}]
        for command in bad:
            self.assertIsInstance(port.validate(command), port.Refusal, command)

    def test_dict_subclass_command_refused(self):
        class Hide(dict):
            def keys(self):
                return ["name"]

        class Sub(dict):
            pass

        for command in [Hide(name="talk_start", x="1"), Sub(name="talk_start"), Hide(name="send_text", text="a")]:
            self.assertIsInstance(port.validate(command), port.Refusal, command)

    def test_str_subclass_command_values_refused(self):
        vm = view([CARD])
        for command in [{"name": Liar("talk_start")}, {"name": "set_mode", "mode": Liar("loud")},
                        {"name": "card_tap", "card_id": Liar("card-zzz"), "choice": "approve"},
                        {"name": "card_tap", "card_id": "card-abc", "choice": Liar("maybe")}]:
            self.assertIsInstance(port.validate(command, vm), port.Refusal, command)

    def test_aliased_or_non_str_command_keys_refused(self):
        vm = view([CARD])
        tap = {"name": "card_tap", "card_id": "card-abc", "choice": "approve"}
        for command in [{alias("extra", "name"): "talk_start"}, swap_key({"name": "talk_start"}, "name"),
                        swap_key({"name": "send_text", "text": "a"}, "text", "path"), swap_key(tap, "choice"),
                        {"name": "talk_start", 1: "x"}]:
            self.assertIsInstance(port.validate(command, vm), port.Refusal, command)

    def test_card_tap_needs_a_real_view_with_plain_open_cards(self):
        tap = {"name": "card_tap", "card_id": "card-a", "choice": "approve"}

        class SubView(port.ViewModel):
            pass

        for cards in ["card-abc", {"card-a"}, ["card-a"], frozenset({alias("card-zzz", "card-a")})]:
            hand = port.ViewModel((), "idle", "", "yazili", "small", cards, link="ok")
            self.assertIsInstance(port.validate(tap, hand), port.Refusal, cards)
            fake = port.FakeService([hand])
            fake.view()
            self.assertIsInstance(fake.send(tap), port.Refusal, cards)
        sub = SubView((), "idle", "", "yazili", "small", frozenset({"card-a"}), link="ok")
        self.assertIsInstance(port.validate(tap, sub), port.Refusal)
        plain = port.ViewModel((), "idle", "", "yazili", "small", frozenset({"card-a"}), link="ok")
        self.assertIsInstance(port.validate(tap, plain), port.Command)

    def test_card_tap_frozenset_subclass_open_cards_refused(self):
        class Always(frozenset):
            def __contains__(self, item):
                return True

        tap = {"name": "card_tap", "card_id": "card-nope", "choice": "approve"}
        forged = port.ViewModel((), "idle", "", "yazili", "small", Always({"card-a"}), link="ok")
        self.assertIsInstance(port.validate(tap, forged), port.Refusal)
        fake = port.FakeService([forged])
        fake.view()
        self.assertIsInstance(fake.send(tap), port.Refusal)

    def test_two_choices_two_buttons_and_both_taps_succeed_on_open_card(self):
        self.assertEqual(port.CHOICES, ("approve", "reject"))
        self.assertEqual(port.BUTTONS, (("approve", "Onayla"), ("reject", "Reddet")))
        vm = view([CARD])
        self.assertEqual(vm.rows[0].buttons, (("approve", "Onayla"), ("reject", "Reddet")))
        for choice in ("approve", "reject"):
            result = port.validate({"name": "card_tap", "card_id": "card-abc", "choice": choice}, vm)
            self.assertEqual(result, port.Command("card_tap", card_id="card-abc", choice=choice))

    def test_send_text_bounds(self):
        for text in ["", "   \n", "a" * (port.MAX_SEND_CHARS + 1), None, 5, b"a", ["a"]]:
            self.assertIsInstance(port.validate({"name": "send_text", "text": text}), port.Refusal)
        cap = port.validate({"name": "send_text", "text": "a" * port.MAX_SEND_CHARS})
        self.assertIsInstance(cap, port.Command)

    def test_attach_file_path_is_opaque_and_untouched(self):
        def check(part):
            path = f"..\\{part}\\x\u202e.txt"
            self.assertEqual(port.validate({"name": "attach_file", "path": path}).path, path)

        each(self, HOSTILE_PATH_PARTS, check)
        self.assertIsInstance(port.validate({"name": "attach_file", "path": ""}), port.Refusal)

    def test_card_tap_choice_and_card_must_match_view(self):
        vm = view([CARD])
        for card_id, choice in [("card-abc", "Approve"), ("card-abc", "yes"), ("card-abc", " approve"),
                                ("card-zzz", "approve"), ("card-abc", "")]:
            command = {"name": "card_tap", "card_id": card_id, "choice": choice}
            self.assertIsInstance(port.validate(command, vm), port.Refusal, command)
        tap = {"name": "card_tap", "card_id": "card-abc", "choice": "reject"}
        self.assertIsInstance(port.validate(tap), port.Refusal)
        self.assertIsInstance(port.validate(tap, view([dict(CARD, state="EXPIRED")])), port.Refusal)

    def test_mode_and_size_closed(self):
        self.assertIsInstance(port.validate({"name": "set_mode", "mode": "loud"}), port.Refusal)
        self.assertIsInstance(port.validate({"name": "resize", "size": "30"}), port.Refusal)

    def test_hostile_command_never_raises(self):
        class Boom(dict):
            def get(self, *a):
                raise RecursionError("deep")

        for value in list(HOSTILE_TEXT) + [deep_json(), Boom({"name": "talk_start"})]:
            self.assertIsInstance(port.validate({"name": "send_text", "text": value}), (port.Command, port.Refusal))
            self.assertIsInstance(port.validate(value), port.Refusal)

    def test_refusal_texts_are_ascii(self):
        reasons = [port.validate(c).reason for c in [None, {"name": "x"}, {"name": "send_text", "text": ""}]]
        reasons.append(port.present(None, STATUS, None, "yazili", "small").reason)
        self.assertTrue(all(r.isascii() for r in reasons))


REPLY = "reply:" + "a" * 32
OUTPUT_JOB = "0123456789abcdef" * 2


def reply_row(*chips, entry_id=REPLY, kind="text", who="jarvis"):
    return port.Row(entry_id=entry_id, kind=kind, who=port.WHO[who], label="JARVIS", text="Hazır", time="10:15",
                    chips=chips)


def reply_view(*rows):
    return port.ViewModel(rows, "idle", "", "yazili", "small", frozenset(), link="ok")


def output_chip(name="rapor.docx", **fields):
    return port.Chip(name=name, size=None, kind="file", **fields)


class WorkbookNameTests(unittest.TestCase):
    """XLSXLABEL1: only a plain .xlsx name has a read-back state."""

    def test_only_a_plain_xlsx_name_is_a_workbook(self):
        for name in ("a.md", "xlsx", "a.xlsx.md", "a.xls", "a.xlsm", "a.xlsx ", "", None, 7, b"a.xlsx", ["a.xlsx"],
                     Liar("a.xlsx")):
            with self.subTest(name=name):
                self.assertIs(port.is_workbook(name), False)
        for name in ("a.xlsx", "ŞUBE.XLSX", "a.md.xlsx"):
            with self.subTest(name=name):
                self.assertIs(port.is_workbook(name), True)

    def test_a_chip_has_no_state_unless_told(self):
        self.assertEqual((output_chip("a.xlsx").state, port.CHIP_STATES), ("", ("", "verified", "unverified")))


class OutputGetTests(unittest.TestCase):
    """CHATFILEGATE1: output_get names a reply row and a chip number in this device's own view, nothing else."""

    def ask(self, shown, **fields):
        command = {"name": "output_get", "entry_id": REPLY, "index": 0, "job": OUTPUT_JOB, **fields}
        return port.validate(command, shown, "remote", port.LOCAL_DEVICE)

    def refused(self, shown, reason="unknown_output", **fields):
        self.assertEqual(self.ask(shown, **fields), port.Refusal(reason))

    def test_row_not_in_view_refused(self):
        good = reply_view(reply_row(output_chip()))
        self.refused(good, entry_id="reply:" + "b" * 32)
        self.refused(reply_view())
        self.refused(None)
        self.refused(object(), "link")
        self.assertIsInstance(self.ask(good, entry_id=Liar("reply:" + "b" * 32)), port.Refusal)
        self.assertIsInstance(self.ask(good, entry_id=alias("reply:x", REPLY)), port.Refusal)

    def test_a_presentation_chip_is_asked_for_like_any_output(self):  # PPTXWIRE1
        self.assertIs(type(self.ask(reply_view(reply_row(output_chip("sunum.pptx"))))), port.Command)
        self.assertIs(port.is_workbook("sunum.pptx"), False)

    def test_salih_row_refused(self):
        self.refused(reply_view(reply_row(output_chip(), who="salih")))

    def test_row_that_is_not_a_reply_refused(self):
        for other in ("e1", "Reply:1", "xreply:1", 7):
            with self.subTest(entry_id=other):
                self.assertIsInstance(self.ask(reply_view(reply_row(output_chip(), entry_id=other)), entry_id=other),
                                      port.Refusal)
        self.refused(reply_view(reply_row(output_chip(), entry_id=7)), entry_id=7)  # typed, not a caught crash

    def test_two_rows_with_one_id_refused(self):
        self.refused(reply_view(reply_row(output_chip("a.docx")), reply_row(output_chip("b.docx"))))

    def test_attachment_chip_refused(self):
        for chip in (output_chip(attachment_id="att_" + "0" * 16), output_chip(origin="nitro"), output_chip(origin="phone"),
                     port.Chip(name="a.png", size=None, kind="image"), "rapor.docx", None):
            with self.subTest(chip=chip):
                self.refused(reply_view(reply_row(chip)))
                self.refused(reply_view(reply_row(output_chip(), chip)), index=1)

    def test_index_out_of_range_refused(self):
        shown = reply_view(reply_row(output_chip("a.docx"), output_chip("b.docx")))
        for index in (-1, -2, 2, 255, 2**53):
            with self.subTest(index=index):
                self.refused(shown, index=index)
        self.refused(reply_view(reply_row()))

    def test_bool_index_refused(self):
        class Int(int):
            pass

        shown = reply_view(reply_row(output_chip("a.docx"), output_chip("b.docx")))
        each(self, (True, False, "0", 0.0, None, Int(0), [0]) + tuple(v for v in HOSTILE_NUMBERS if type(v) is not int),
             lambda v: self.assertIsInstance(self.ask(shown, index=v), port.Refusal))

    def test_bad_job_refused(self):
        shown = reply_view(reply_row(output_chip()))
        for job in ("", OUTPUT_JOB[:31], OUTPUT_JOB + "0", OUTPUT_JOB.upper(), "../" + "0" * 29, "g" * 32):
            with self.subTest(job=job):
                self.refused(shown, "bad_job", job=job)
        each(self, HOSTILE_TEXT + (None, 7, OUTPUT_JOB + "\n", OUTPUT_JOB.encode(), Liar("x")),
             lambda v: self.assertIsInstance(self.ask(shown, job=v), port.Refusal))

    def test_extra_name_or_path_field_refused(self):
        shown = reply_view(reply_row(output_chip()))
        for extra in ("path", "text", "file", "chip_name"):
            with self.subTest(extra=extra):
                self.assertIsInstance(self.ask(shown, **{extra: "rapor.docx"}), port.Refusal)
        for gone in ("entry_id", "index", "job"):
            command = {"name": "output_get", "entry_id": REPLY, "index": 0, "job": OUTPUT_JOB}
            del command[gone]
            with self.subTest(gone=gone):
                self.assertIsInstance(port.validate(command, shown), port.Refusal)

    def test_chips_that_are_not_a_tuple_refused(self):
        row = reply_row(output_chip())
        object.__setattr__(row, "chips", [output_chip()])
        self.refused(reply_view(row))

    def test_an_output_chip_is_a_command_without_its_name(self):
        for origin in ("local", "remote"):
            for name in ("rapor.docx", "..\\gizli.docx", "a\u202eb"):
                with self.subTest(origin=origin, name=name):
                    shown = reply_view(reply_row(output_chip("a.docx"), output_chip(name)))
                    got = port.validate({"name": "output_get", "entry_id": REPLY, "index": 1, "job": OUTPUT_JOB},
                                        shown, origin, port.LOCAL_DEVICE)
                    self.assertEqual(got, port.Command("output_get", entry_id=REPLY, index=1, job=OUTPUT_JOB))
                    self.assertNotIn(name, repr(got))


class FakeServiceTests(unittest.TestCase):
    def test_records_commands_and_replays_views(self):
        first, second = view([CARD]), view([dict(CARD, state="APPROVED")])
        fake = port.FakeService([first, second])
        tap = {"name": "card_tap", "card_id": "card-abc", "choice": "approve"}
        self.assertIsInstance(fake.send(tap), port.Refusal)  # no view replayed yet
        self.assertIs(fake.view(), first)
        self.assertIsInstance(fake.send(tap), port.Command)
        self.assertIs(fake.view(), second)
        self.assertIs(fake.view(), second)
        self.assertIsInstance(fake.send(tap), port.Refusal)
        fake.send({"name": "talk_start"})
        self.assertEqual([c.name for c in fake.commands], ["card_tap", "talk_start"])
        self.assertEqual(len(fake.refused), 2)

    def test_empty_script(self):
        self.assertIsNone(port.FakeService().view())


class SafetyTests(unittest.TestCase):
    def test_port_imports_only_pure_modules(self):
        tree = ast.parse((ROOT / "jarvis" / "face" / "port.py").read_text(encoding="utf-8"))
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(names, {"__future__", "jarvis.face"})
        self.assertFalse(any("Qt" in n or "talk_" in n for n in names))
        face_names = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "jarvis.face"
                      for a in n.names}
        self.assertEqual(face_names, {"pane_values"})
        # ORCH-FACEPORTGAP3 F1: port stays pure transitively through its one jarvis.face import
        pane = ast.parse((ROOT / "jarvis" / "face" / "pane_values.py").read_text(encoding="utf-8"))
        pane_names = {a.name for n in ast.walk(pane) if isinstance(n, ast.Import) for a in n.names}
        pane_names |= {n.module for n in ast.walk(pane) if isinstance(n, ast.ImportFrom)}
        self.assertLessEqual(pane_names, {"math", "re", "collections.abc"})
        self.assertFalse([n for t in (tree, pane) for n in ast.walk(t) if isinstance(n, ast.ImportFrom) and n.level])

    def test_nothing_in_the_app_imports_port(self):
        def unexpected_imports(source, parts):
            if parts in (("jarvis", "face", "pair_form"), ("jarvis", "face", "remaining"), ("jarvis", "face", "net_server")):
                return []
            if parts == ("jarvis", "face", "board_view"):
                return []
            if parts == ("jarvis", "face", "view"):  # FACEVIEW1: the window's one QML adapter
                return []
            return guarded_port_imports(source, parts)

        # FACEBIND1: only the window's local service speaks the port; nothing in the app imports that service yet
        service = ROOT / "jarvis" / "face" / "local_service.py"
        self.assertTrue(port_imports(service.read_text(encoding="utf-8"), ("jarvis", "face", "local_service")))
        host = ROOT / "jarvis" / "face" / "service_host.py"  # FACEHOST1 grant: the host runs the window's service
        shell = ROOT / "jarvis" / "face" / "shell.py"  # FACESHELL2 grant: the window shell builds the local service

        def names_service(path, text):  # the exact-path exception, the same predicate the scan uses
            return path not in (host, shell) and "local_service" in text
        for path in (ROOT / "jarvis").rglob("*.py"):
            if guard_exempt(path):
                continue
            parts = path.relative_to(ROOT).with_suffix("").parts
            text = path.read_text(encoding="utf-8")
            self.assertEqual(unexpected_imports(text, parts), [], path)
            self.assertFalse(names_service(path, text), path)
        text = "from jarvis.face import local_service"
        self.assertFalse(names_service(ROOT / "jarvis" / "face" / "service_host.py", text))
        self.assertFalse(names_service(ROOT / "jarvis" / "face" / "shell.py", text))
        for other in (ROOT / "jarvis" / "service_host.py", ROOT / "jarvis" / "work" / "service_host.py",
                      ROOT / "jarvis" / "face" / "sub" / "service_host.py", ROOT / "jarvis" / "shell.py",
                      ROOT / "jarvis" / "work" / "shell.py", ROOT / "jarvis" / "face" / "sub" / "shell.py"):
            with self.subTest(other=str(other)):
                self.assertTrue(names_service(other, text))
        source = "from jarvis.face.port import clean"
        for parts in (("jarvis", "pair_form"), ("jarvis", "work", "pair_form"),
                      ("jarvis", "face", "sub", "pair_form"), ("jarvis", "work", "face", "pair_form")):
            with self.subTest(parts=parts):
                self.assertEqual(unexpected_imports(source, parts), [1])
        for parts in (("jarvis", "board_view"), ("jarvis", "work", "board_view"),
                      ("jarvis", "face", "sub", "board_view"), ("jarvis", "work", "face", "board_view")):
            with self.subTest(parts=parts):
                self.assertEqual(unexpected_imports(source, parts), [1])
        for parts in (("jarvis", "remaining"), ("jarvis", "work", "remaining"),
                      ("jarvis", "face", "sub", "remaining"), ("jarvis", "work", "face", "remaining")):
            with self.subTest(parts=parts):
                self.assertEqual(unexpected_imports(source, parts), [1])
        for parts in (("jarvis", "view"), ("jarvis", "work", "view"),
                      ("jarvis", "face", "sub", "view"), ("jarvis", "work", "face", "view")):
            with self.subTest(parts=parts):
                self.assertEqual(unexpected_imports(source, parts), [1])

    def test_only_face_wire_may_import_port(self):
        source = "import jarvis.face.port"
        self.assertEqual(guarded_port_imports(source, ("jarvis", "face", "wire")), [])
        for parts in (("jarvis", "x", "wire"), ("jarvis", "face", "sub", "wire"), ("jarvis", "wire"),
                      ("jarvis", "face", "wire2"), ("jarvis", "face", "Wire")):
            with self.subTest(parts=parts):
                self.assertEqual(guarded_port_imports(source, parts), [1])

    def test_face_connect_may_import_port_only_at_its_exact_path(self):  # FACECONNECT1
        source = "import jarvis.face.port as face_port"
        self.assertEqual(guarded_port_imports(source, ("jarvis", "face", "connect")), [])
        for parts in (("jarvis", "connect"), ("jarvis", "work", "connect"), ("jarvis", "face", "sub", "connect"),
                      ("jarvis", "work", "face", "connect"), ("jarvis", "face", "connect2"),
                      ("jarvis", "face", "Connect")):
            with self.subTest(parts=parts):
                self.assertEqual(guarded_port_imports(source, parts), [1])

    def test_only_face_talk_flow_may_import_port(self):  # FACETALK1
        source = "from jarvis.face import mic, port"
        self.assertEqual(guarded_port_imports(source, ("jarvis", "face", "talk_flow")), [])
        for parts in (("jarvis", "talk_flow"), ("jarvis", "work", "talk_flow"), ("jarvis", "face", "sub", "talk_flow"),
                      ("jarvis", "work", "face", "talk_flow"), ("jarvis", "face", "talk_flow2"),
                      ("jarvis", "face", "Talk_flow")):
            with self.subTest(parts=parts):
                self.assertEqual(guarded_port_imports(source, parts), [1])
        text = (ROOT / "jarvis" / "face" / "talk_flow.py").read_text(encoding="utf-8")
        self.assertNotIn("local_service", text)

    def test_only_face_dictation_may_import_port(self):  # FACEDICT1
        source = "import jarvis.face.port as port"
        self.assertEqual(guarded_port_imports(source, ("jarvis", "face", "dictation")), [])
        for parts in (("jarvis", "dictation"), ("jarvis", "work", "dictation"), ("jarvis", "face", "sub", "dictation"),
                      ("jarvis", "work", "face", "dictation"), ("jarvis", "face", "dictation2"),
                      ("jarvis", "face", "Dictation")):
            with self.subTest(parts=parts):
                self.assertEqual(guarded_port_imports(source, parts), [1])
        text = (ROOT / "jarvis" / "face" / "dictation.py").read_text(encoding="utf-8")
        self.assertNotIn("local_service", text)

    def test_only_the_window_service_is_exempt_from_the_guard(self):
        self.assertTrue(guard_exempt(ROOT / "jarvis" / "face" / "local_service.py"))
        self.assertTrue(guard_exempt(ROOT / "jarvis" / "face" / "port.py"))
        self.assertFalse(guard_exempt(ROOT / "jarvis" / "work" / "face" / "local_service.py"))
        self.assertFalse(guard_exempt(ROOT / "jarvis" / "face" / "sub" / "local_service.py"))

    def test_import_guard_sees_every_form(self):
        sub, face, work = ("jarvis", "face", "sub", "x"), ("jarvis", "face", "x"), ("jarvis", "work", "x")
        hits = [
            ("import jarvis.face.port as p", work), ("from jarvis.face import port", work),
            ("from jarvis.face.port import present", work), ("from . import port", face),
            ("from .port import present", face), ("from .. import port", sub), ("from ..port import Row", sub),
            ("from ...face import port", sub), ("from ...face.port import Row", sub),
            ("from . import port", ("jarvis", "face", "__init__")),
            ("__import__('jarvis.face.port')", work), ("__import__('jarvis.face', fromlist=['port'])", work),
            ("importlib.import_module('jarvis.face.port')", work), ("import_module('.port', 'jarvis.face')", work),
        ]
        for source, parts in hits:
            self.assertTrue(port_imports(source, parts), source)
        misses = [("from . import port", work), ("from .work_ports import x", work), ("import jarvis.face.shell", work),
                  ("from .. import shell", sub), ("importlib.import_module('jarvis.face.shell')", work)]
        for source, parts in misses:
            self.assertEqual(port_imports(source, parts), [], source)


def guard_exempt(path):
    """Only jarvis/face/port.py (any face/port.py, as before) and the one window service."""
    return path == ROOT / "jarvis" / "face" / "local_service.py" or (
        path.name == "port.py" and path.parent.name == "face")


def port_imports(source, parts):
    """Line numbers where source (module path parts under ROOT) imports jarvis.face.port, statically or by literal."""
    package = parts[:-1]
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = ".".join(package[: len(package) - node.level + 1] + tuple(filter(None, base.split("."))))
            mods = [base] + [f"{base}.{a.name}" for a in node.names]
        elif isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) in (
                "__import__", "import_module"):
            # fail-closed: any literal naming a "port" module counts, resolved or not
            mods = [c.value for c in ast.walk(node) if isinstance(c, ast.Constant) and type(c.value) is str]
            mods = ["jarvis.face.port" for m in mods if m == "port" or m.endswith(".port") or "face.port" in m]
        else:
            continue
        if any(m == "jarvis.face.port" or m.startswith("jarvis.face.port.") or m.endswith("face.port") for m in mods):
            found.append(node.lineno)
    return found


def guarded_port_imports(source, parts):
    """port_imports, except the app modules allowed to import the port: jarvis/face/wire.py (FRONT 1050 item j) and
    jarvis/face/net_client.py (FACENETC1C: rebuilds every answer through the port records) and
    jarvis/face/connect.py (FACECONNECT1: the unpaired service's empty view and refusals)."""
    allowed = (("jarvis", "face", "wire"), ("jarvis", "face", "net_client"), ("jarvis", "face", "connect"),
               ("jarvis", "face", "talk_flow"),  # FACETALK1: the dictation flow reads port records
               ("jarvis", "face", "dictation"))  # FACEDICT1: the service wrapper rebuilds the view through the port
    return [] if parts in allowed else port_imports(source, parts)


BOARD = {"lanes_running": 2, "lanes_max": 4}
ROW = {"part": "Yuz", "work": "kapi", "status": "acik", "tone": "normal"}
REMAINING = {"v": 1, "title": "Kalan", "updated": 1700000000, "rows": [ROW]}
TOPICS = {"group": "is", "topics": [{"id": "a", "title": "A", "summary": "", "current": False, "needs_you": False}]}
PANE_DEFAULTS = {"board": {}, "remaining": None, "topics": {"group": "", "topics": []}}


class PanePresentTests(unittest.TestCase):
    """FACEPORTGAP3: board / remaining / topics through the view model and present()."""

    def test_old_view_model_equals_one_with_explicit_defaults(self) -> None:
        old = view([entry()])
        self.assertEqual({name: getattr(old, name) for name in PANE_DEFAULTS}, PANE_DEFAULTS)
        fields = dict(zip(port.ViewModel.__slots__, old._key()))
        self.assertEqual(port.ViewModel(**{**fields, **PANE_DEFAULTS}), old)
        self.assertEqual(hash(port.ViewModel(**{**fields, **PANE_DEFAULTS})), hash(old))
        self.assertIsNot(view([]).board, view([]).board)  # no shared mutable default

    def test_remaining_ids_are_split_off_and_dropped_on_any_mismatch(self) -> None:
        # REMAININGADD1QR2FIX F2: present() moves the feed's "ids" into ViewModel.remaining_ids
        ids = ["0123456789abcdef"]

        def got(doc):
            return port.present([entry()], STATUS, "Proje", "yazili", "small", "ok", remaining=doc)
        ok = got({**REMAINING, "ids": ids})
        self.assertEqual((REMAINING, ("0123456789abcdef",)), (ok.remaining, ok.remaining_ids))
        self.assertTrue(port.is_canonical_remaining_ids(ok.remaining_ids))
        self.assertEqual((REMAINING, ()), (got(REMAINING).remaining, got(REMAINING).remaining_ids))  # old service
        mismatched = {"two ids, one row": ids * 2, "no ids": [], "upper": ["0123456789ABCDEF"], "short": ["0" * 15],
                      "not a list": "0123456789abcdef", "number": [7], "none": None}
        for name, value in mismatched.items():
            with self.subTest(ids=name):
                bad = got({**REMAINING, "ids": value})
                self.assertEqual((REMAINING, ()), (bad.remaining, bad.remaining_ids))  # rows kept, no ids
        broken = got({**REMAINING, "v": 2, "ids": ids})  # a refused document never keeps its ids
        self.assertEqual((None, ()), (broken.remaining, broken.remaining_ids))
        self.assertFalse(port.is_canonical_remaining_ids(["0123456789abcdef"]))  # list, not tuple
        self.assertTrue(port.is_canonical_remaining_ids(()))

    def test_canonical_panes_pass_unchanged_and_count_nothing(self) -> None:
        before = dict(port.DROPPED)
        got = port.present([entry()], STATUS, "Proje", "yazili", "small", "ok",
                           board=BOARD, remaining=REMAINING, topics=TOPICS)
        self.assertEqual((got.board, got.remaining, got.topics), (BOARD, REMAINING, TOPICS))
        self.assertEqual(port.DROPPED, before)
        hash(got)

    def test_shape_matrix_is_cleaned_or_defaulted_and_counted(self) -> None:
        baseline = view([entry()])
        many = {**REMAINING, "rows": [ROW] * 21}
        dup = {"group": "is", "topics": [TOPICS["topics"][0], {"id": "a", "title": "B"}]}
        cases = [("board", value) for value in ("x", [], {"bogus": 1}, {"lanes_running": -1}, {**BOARD, "x": 1})]
        cases += [("remaining", value) for value in ("x", [], {}, {**REMAINING, "v": 2}, many)]
        cases += [("topics", value) for value in ("x", [], {"group": 5}, dup)]
        cases += [(name, value) for name in PANE_DEFAULTS for value in (*HOSTILE_TEXT[:5], *HOSTILE_NUMBERS[:5])]

        def check(case):
            name, value = case
            before = port.DROPPED[name]
            got = port.present([entry()], STATUS, "Proje", "yazili", "small", "ok", **{name: value})
            self.assertIsInstance(got, port.ViewModel)
            expected = {"board": port.pane_values.board, "remaining": port.pane_values.remaining,
                        "topics": port.pane_values.topics}[name](value)
            self.assertEqual(getattr(got, name), expected)
            self.assertTrue(getattr(port, "is_canonical_" + name)(getattr(got, name)))
            self.assertEqual(got._key()[:8], baseline._key()[:8])  # other fields untouched
            for other in PANE_DEFAULTS:
                if other != name:
                    self.assertEqual(getattr(got, other), PANE_DEFAULTS[other])
            self.assertEqual(port.DROPPED[name], before + 1)
        each(self, cases, check)
        self.assertEqual(port.present([], STATUS, None, "yazili", "small", remaining=many).remaining["rows"], [ROW] * 20)
        self.assertEqual(len(port.present([], STATUS, None, "yazili", "small", topics=dup).topics["topics"]), 1)

    def test_float_pane_numbers_become_round_ints_and_count_nothing(self) -> None:
        # FACEPORTGAP3CFIX: the wire has no floats, so present() rounds (half even) every pane float
        lane = {"id": "l", "doing": "", "since": 1700000000.5}
        topic = {**TOPICS["topics"][0], "last_at": 1.5}
        cases = [
            ("board", {"usage_pct": 42.5, "plan_pct": 43.5, "projected_pct": 199.6, "reset_at": 0.4, "updated": -0.0,
                       "stale": True, "lanes_running": 1, "lanes": [lane]},
             {"usage_pct": 42, "plan_pct": 44, "projected_pct": 200, "reset_at": 0, "updated": 0,
              "stale": True, "lanes_running": 1, "lanes": [{**lane, "since": 1700000000}]}),
            ("board", {"usage_pct": 200.0, "updated": 4102444800.0}, {"usage_pct": 200, "updated": 4102444800}),
            ("remaining", {**REMAINING, "updated": 42.0}, {**REMAINING, "updated": 42}),
            ("topics", {"group": "is", "topics": [topic]}, {"group": "is", "topics": [{**topic, "last_at": 2}]}),
        ]

        def exact(value):  # json tells 42 from 42.0 and true from 1; key order is not the point
            return json.dumps(value, sort_keys=True)

        for name, given, expected in cases:
            with self.subTest(name=name, given=repr(given)[:80]):
                self.assertTrue(getattr(port.pane_values, "is_canonical_" + name)(given))
                self.assertFalse(getattr(port, "is_canonical_" + name)(given))
                before = dict(port.DROPPED)
                got = getattr(port.present([], STATUS, None, "yazili", "small", **{name: given}), name)
                self.assertEqual(port.DROPPED, before)  # normalisation, not a drop
                self.assertEqual(exact(got), exact(expected))
                self.assertTrue(getattr(port, "is_canonical_" + name)(got))

    def test_pane_text_never_keeps_a_lone_surrogate(self) -> None:
        # FACEPORTGAP3CFIX2: pane_values checks text by type and length only, so present() strips category Cs
        def no_cs(value):
            text = json.dumps(value, ensure_ascii=False)
            return not any(unicodedata.category(ch) == "Cs" for ch in text)

        variants = ("\ud800", "\udfff", "\udc00\ud800", "x\ud800y", "\ud800x", "x\udbff")
        for bad in variants:
            cases = [("board", {"lanes": [{"id": bad, "doing": bad}], "queue_head": [bad]}),
                     ("remaining", {**REMAINING, "title": bad, "rows": [{**ROW, "status": bad}]}),
                     ("topics", {"group": bad, "topics": [{"id": "a", "title": bad, "summary": bad}]})]
            for name, given in cases:
                with self.subTest(bad=ascii(bad), name=name):
                    before = dict(port.DROPPED)
                    got = getattr(port.present([], STATUS, None, "yazili", "small", **{name: given}), name)
                    self.assertTrue(no_cs(got))
                    self.assertTrue(getattr(port, "is_canonical_" + name)(got))
                    self.assertEqual(port.DROPPED, {**before, name: before[name] + 1})
                    json.dumps(got, ensure_ascii=False).encode("utf-8")  # the wire's own encoding
        ok = {**REMAINING, "title": "K\U0001F600"}  # a valid astral pair is not a surrogate in Python
        self.assertEqual(port.present([], STATUS, None, "yazili", "small", remaining=ok).remaining, ok)

    def test_hostile_pane_values_never_raise(self) -> None:
        def check(value):
            got = port.present([entry()], STATUS, "Proje", "yazili", "small", "ok",
                               board=value, remaining=value, topics=value)
            self.assertIsInstance(got, port.ViewModel)
        each(self, (*HOSTILE_TEXT, *HOSTILE_NUMBERS, deep_json(), {"rows": deep_json()}), check)

    def test_fake_service_holds_pane_values(self) -> None:
        empty = port.FakeService()
        self.assertEqual((empty.board, empty.remaining, empty.topics), ({}, None, {"group": "", "topics": []}))
        full = port.FakeService(board=BOARD, remaining=REMAINING, topics=TOPICS)
        self.assertEqual((full.board, full.remaining, full.topics), (BOARD, REMAINING, TOPICS))


class TopicRecapTests(unittest.TestCase):
    """FACETOPICCMD1B: topic_open / recap commands and the topic_switch / recap view flags."""

    TOPIC_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}")
    OTHER = {"text": "x", "path": "p", "mode": "yazili", "card_id": "card-1", "choice": "approve", "size": "large",
             "entry_id": 1, "blob_id": "0" * 32}

    def assertRefused(self, command, **kwargs):
        self.assertIsInstance(port.validate(command, **kwargs), port.Refusal)

    def test_valid_topic_open_and_recap_from_both_origins(self) -> None:
        for origin in port.ORIGINS:
            for topic_id in ("a", "x" * 64, "is:plan-1.a_B", "0", "...", ":"):
                with self.subTest(origin=origin, topic_id=topic_id):
                    got = port.validate({"name": "topic_open", "topic_id": topic_id}, origin=origin)
                    self.assertEqual(got, port.Command("topic_open", topic_id=topic_id))
                    self.assertEqual(port.validate({"name": "topic_open", "topic_id": topic_id}, view([]), origin), got)
            with self.subTest(origin=origin, name="recap"):
                self.assertEqual(port.validate({"name": "recap"}, origin=origin), port.Command("recap"))
                self.assertEqual(port.validate({"name": "recap"}, view([]), origin), port.Command("recap"))
        self.assertEqual(port.validate({"name": "topic_open", "topic_id": "t"}, origin="remote").topic_id, "t")
        self.assertEqual(port.Command("send_text", text="x").topic_id, "")  # the new field defaults to ""

    def test_bad_topic_id_is_refused(self) -> None:
        bad = ["", "x" * 65, "a/b", "a b", "a\x00b", "a\\b", "ç", "a\n", " a", "a​", "\U0001F600", Liar("a"),
               b"a", 1, ["a"], {"a": 1}, *(v for v in HOSTILE_NUMBERS if type(v) is not str)]  # "1" is a valid id
        each(self, bad, lambda value: self.assertRefused({"name": "topic_open", "topic_id": value}))
        each(self, HOSTILE_TEXT + HOSTILE_PATH_PARTS, lambda value: self.assertIsInstance(
            port.validate({"name": "topic_open", "topic_id": value}),
            port.Command if type(value) is str and self.TOPIC_RE.fullmatch(value) else port.Refusal))

    def test_any_other_field_is_refused(self) -> None:
        for field, value in self.OTHER.items():
            with self.subTest(field=field):
                self.assertRefused({"name": "topic_open", "topic_id": "t", field: value})
                self.assertRefused({"name": "recap", field: value})
        self.assertRefused({"name": "recap", "topic_id": "t"})
        self.assertRefused({"name": "recap", "topic_id": ""})
        self.assertRefused({"name": "topic_open"})
        self.assertRefused({"name": "topic_open", "topic_id": "t", "bogus": 1})

    def test_link_gate_still_applies(self) -> None:
        down = port.present([], STATUS, None, "yazili", "small", link="down")
        self.assertRefused({"name": "topic_open", "topic_id": "t"}, view=down)
        self.assertRefused({"name": "recap"}, view=down)

    def test_present_takes_the_flags_and_cleans_non_bools(self) -> None:
        base = view([])
        self.assertEqual((base.topic_switch, base.recap), (False, False))
        for switch in (False, True):
            for recap in (False, True):
                got = port.present([], STATUS, "Proje", "yazili", "small", link="ok", topic_switch=switch, recap=recap)
                self.assertEqual((got.topic_switch, got.recap), (switch, recap))
        hostile = [0, 1, -1, 10**400, 2**63, "True", "", None, [], 1.0, float("nan"), Liar("x")]
        for name in ("topic_switch", "recap"):
            def check(value, name=name):
                before = dict(port.DROPPED)
                got = port.present([], STATUS, "Proje", "yazili", "small", link="ok", **{name: value})
                self.assertIsInstance(got, port.ViewModel)
                self.assertIs(getattr(got, name), False)
                self.assertEqual(port.DROPPED, {**before, name: before[name] + 1})
            each(self, hostile, check)
        before = dict(port.DROPPED)
        port.present([], STATUS, "Proje", "yazili", "small", link="ok", topic_switch=True, recap=False)
        self.assertEqual(port.DROPPED, before)  # a real bool is never counted

    def test_fake_service_holds_flags_and_records_commands(self) -> None:
        self.assertEqual((port.FakeService().topic_switch, port.FakeService().recap), (False, False))
        flagged = port.present([], STATUS, "Proje", "yazili", "small", link="ok", topic_switch=True, recap=True)
        fake = port.FakeService(views=[flagged], topic_switch=True, recap=True)
        self.assertEqual((fake.topic_switch, fake.recap), (True, True))
        self.assertIs(fake.view(), flagged)
        fake.send({"name": "topic_open", "topic_id": "is:1"})
        fake.send({"name": "recap"})
        fake.send({"name": "topic_open", "topic_id": "a/b"})
        self.assertEqual(fake.commands, [port.Command("topic_open", topic_id="is:1"), port.Command("recap")])
        self.assertEqual(len(fake.refused), 1)


JOBS = {"skipped": 0,
        "running": [{"id": "job-1", "kind": "kod", "title": "Rapor", "state": "sürüyor", "stoppable": True, "parent": None}],
        "done": [{"id": "job-2", "kind": "kod", "title": "Özet", "state": "bitti", "stoppable": False, "parent": None}]}
DETAIL = {"id": "job-1", "step": "Kaynakları okuyor", "next": "Taslağı yazacak", "blocked": "", "done": 2, "total": 5,
          "preview": "İlk paragraf", "at": "2026-12-22T09:30:00+00:00", "openable": False}


WAITING = {"id": "job-3", "kind": "kod", "title": "Sunum", "state": "sırada", "stoppable": True, "parent": None}


class QueuedJobsTests(unittest.TestCase):
    """AC2VIEW1: the optional queued pane; a waiting row is only there and only waiting rows are."""

    def refused(self, jobs):
        self.assertFalse(port.is_canonical_jobs(jobs))
        before = port.DROPPED["jobs"]
        shown = port.present([entry()], STATUS, "Proje", "yazili", "small", "ok", jobs=jobs)
        self.assertIsNone(shown.jobs)
        self.assertEqual(before + 1, port.DROPPED["jobs"])

    def test_queued_in_the_running_pane_is_not_canonical(self):
        self.refused({**JOBS, "running": [WAITING]})
        self.refused({**JOBS, "done": [WAITING]})
        self.refused({**JOBS, "running": [WAITING], "queued": []})

    def test_unknown_pane_is_still_refused(self):
        for name in ("scheduled", "waiting", "Queued", "", None, 1):
            with self.subTest(name=name):
                self.refused({**JOBS, name: []})
                self.refused({**JOBS, "queued": [WAITING], name: []})
        for name in JOBS:
            with self.subTest(missing=name):
                self.refused({k: v for k, v in {**JOBS, "queued": [WAITING]}.items() if k != name})

    def test_queued_pane_holds_only_good_waiting_rows(self):
        for bad in (None, (), (WAITING,), {}, "x", 1, JOBS["running"], JOBS["done"], [None], [{**WAITING, "path": "x"}],
                    [{**WAITING, "stoppable": 1}], [WAITING, {**WAITING, "state": "zamanlandı"}]):
            with self.subTest(bad=repr(bad)[:40]):
                self.refused({**JOBS, "queued": bad})

    def test_queued_pane_is_capped(self):
        rows = [{**WAITING, "id": f"q-{n}"} for n in range(port.JOB_RUNNING_CAP + 1)]
        self.assertTrue(port.is_canonical_jobs({**JOBS, "queued": rows[:-1]}))
        self.refused({**JOBS, "queued": rows})

    def test_three_key_jobs_still_canonical(self):
        for jobs in (None, JOBS, {"skipped": 0, "running": [], "done": []}, {**JOBS, "queued": []},
                     {**JOBS, "queued": [WAITING]}):
            with self.subTest(jobs=repr(jobs)[:40]):
                self.assertTrue(port.is_canonical_jobs(jobs))
                shown = port.present([entry()], STATUS, "Proje", "yazili", "small", "ok", jobs=jobs)
                self.assertEqual(jobs, shown.jobs)

    def test_a_waiting_job_can_have_a_detail_row(self):
        row = {**DETAIL, "id": "job-3"}
        for jobs, want in (({**JOBS, "queued": [WAITING]}, (row,)), (JOBS, ())):
            shown = port.present([entry()], STATUS, "Proje", "yazili", "small", "ok", jobs=jobs, job_detail=[row])
            self.assertEqual(want, shown.job_detail)


class JobDetailTests(unittest.TestCase):
    """AC3PORT1: job_detail rows go through present() only in their exact shape and for a job that is shown."""

    def got(self, rows, jobs=JOBS):
        """(job_detail, how many drops were counted) of present()."""
        before = dict(port.DROPPED)
        shown = port.present([entry()], STATUS, "Proje", "yazili", "small", "ok", jobs=jobs, job_detail=rows)
        self.assertIsInstance(shown, port.ViewModel)
        self.assertTrue(port.is_canonical_job_detail(shown.job_detail, shown.jobs))
        dropped = port.DROPPED["job_detail"] - before["job_detail"]
        self.assertEqual({**before, "job_detail": before["job_detail"] + dropped}, port.DROPPED)
        return shown.job_detail, dropped

    def refused(self, row):
        """One bad row is dropped and counted, its good neighbour stays, and it is never canonical."""
        good = {**DETAIL, "id": "job-2"}
        self.assertEqual(((good,), 1), self.got([row, good]))
        self.assertFalse(port.is_canonical_job_detail((row,), JOBS))

    def test_job_detail_with_extra_or_missing_key_is_dropped(self) -> None:
        self.refused({**DETAIL, "path": "x"})
        for key in DETAIL:
            with self.subTest(missing=key):
                self.refused({k: v for k, v in DETAIL.items() if k != key})
        self.refused(swap_key(DETAIL, "step"))
        for row in (None, [], "x", 1, tuple(DETAIL.items())):
            with self.subTest(row=repr(row)[:30]):
                self.refused(row)

    def test_job_detail_over_the_cap_is_dropped(self) -> None:
        for key, cap in (("step", 120), ("next", 120), ("blocked", 120), ("preview", 600)):
            with self.subTest(key=key):
                full = {**DETAIL, key: "ş" * cap}
                self.assertEqual(((full,), 0), self.got([full]))
                self.refused({**DETAIL, key: "ş" * (cap + 1)})
        items = [{**JOBS["running"][0], "id": f"job-{n}"} for n in range(9)]
        jobs = {**JOBS, "running": items, "done": []}
        rows = [{**DETAIL, "id": item["id"]} for item in items]
        self.assertEqual((tuple(rows[:8]), 0), self.got(rows[:8], jobs))
        self.assertEqual(((), 1), self.got(rows, jobs))
        self.assertFalse(port.is_canonical_job_detail(tuple(rows), jobs))

    def test_job_detail_for_an_unknown_job_id_is_dropped(self) -> None:
        for bad in ("job-3", "", None, 1, [], Liar("job-1")):
            with self.subTest(id=repr(bad)):
                self.refused({**DETAIL, "id": bad})
        for jobs in (None, {"skipped": 0, "running": [], "done": []}):
            with self.subTest(jobs=jobs):
                self.assertEqual(((), 1), self.got([DETAIL], jobs))
                self.assertFalse(port.is_canonical_job_detail((DETAIL,), jobs))

    def test_job_detail_repeated_for_one_job_keeps_the_first(self) -> None:
        again = {**DETAIL, "step": "Yazıyor"}
        self.assertEqual(((DETAIL,), 1), self.got([DETAIL, again]))
        self.assertFalse(port.is_canonical_job_detail((DETAIL, again), JOBS))

    def test_job_detail_with_a_bad_text_is_dropped(self) -> None:
        for key in ("step", "next", "blocked", "preview"):
            for bad in (None, 1, ["x"], Liar("x")):
                with self.subTest(key=key, bad=repr(bad)):
                    self.refused({**DETAIL, key: bad})

    def test_job_detail_with_bad_counts_is_dropped(self) -> None:
        for done, total in ((-1, 5), (6, 5), (0, 1000), (True, 5), (0, True), (1.0, 5), (1, 5.0), ("1", 5), (None, 5), (0, None)):
            with self.subTest(done=done, total=total):
                self.refused({**DETAIL, "done": done, "total": total})
        for done, total in ((0, 0), (999, 999)):
            row = {**DETAIL, "done": done, "total": total}
            self.assertEqual(((row,), 0), self.got([row]))

    def test_job_detail_with_a_bad_time_is_dropped(self) -> None:
        for bad in ("", None, 1, "2026-12-22", "2026-02-30T09:30:00+00:00", "2026-12-22T25:30:00+00:00",
                    "2026-12-22T09:30:00Z", "2026-12-22T09:30:00.5+00:00", "2026-12-22T09:30:00+03:00"):
            with self.subTest(at=bad):
                self.refused({**DETAIL, "at": bad})

    def test_job_detail_with_a_non_bool_openable_is_dropped(self) -> None:
        for bad in (None, 0, 1, "true"):
            with self.subTest(openable=bad):
                self.refused({**DETAIL, "openable": bad})

    def test_job_detail_that_is_no_list_is_dropped_whole(self) -> None:
        for bad in ("x", 1, True, DETAIL, {"job-1"}, iter([DETAIL])):
            with self.subTest(value=repr(bad)[:30]):
                self.assertEqual(((), 1), self.got(bad))
                self.assertFalse(port.is_canonical_job_detail(bad, JOBS))
        self.assertFalse(port.is_canonical_job_detail([DETAIL], JOBS))  # a list is not the view's own form
        self.assertFalse(port.is_canonical_job_detail((DETAIL,), "x"))  # never raises on a bad jobs value

    def test_job_detail_texts_are_shown_as_a_clean_one_line_copy(self) -> None:
        # the producer keeps marks this window does not show (emoji selector, NBSP): cleaned, never a lost row
        raw = {**DETAIL, "blocked": "\u26a0\ufe0f izin\u00a0bekliyor\u202e", "preview": "bir\niki\ud800"}
        shown = {**DETAIL, "blocked": "\u26a0 izin bekliyor", "preview": "bir iki"}
        self.assertEqual(((shown,), 0), self.got([raw]))
        self.assertFalse(port.is_canonical_job_detail((raw,), JOBS))

    def test_job_detail_is_a_copy_and_none_counts_nothing(self) -> None:
        row = dict(DETAIL)
        (shown,), _ = self.got([row])
        row["step"] = "x"
        self.assertEqual(DETAIL, shown)
        for empty in (None, (), []):
            self.assertEqual(((), 0), self.got(empty))


WARM = {"on": True, "minutes": 12}


class WarmTests(unittest.TestCase):
    """E1SHOW1: the warm field goes through present() only in its exact, closed shape."""

    def shown(self, **more):
        return port.present([entry()], STATUS, "Proje", "yazili", "small", "ok", **more)

    def test_neg_bad_warm_field_is_refused(self) -> None:
        bad = (0, 1, True, "x", [], (), {}, {"on": True}, {"minutes": 5}, {**WARM, "extra": 1}, {**WARM, "on": 1},
               {**WARM, "on": None}, {**WARM, "minutes": True}, {**WARM, "minutes": 5.0}, {**WARM, "minutes": "5"},
               {**WARM, "minutes": None}, {**WARM, "minutes": -1}, {**WARM, "minutes": 31}, {"on": False, "minutes": 1},
               swap_key(WARM, "on"), type("Sub", (dict,), {})(WARM), {**WARM, "minutes": type("N", (int,), {})(5)})
        for value in bad:
            with self.subTest(value=repr(value)[:60]):
                self.assertIs(port.is_canonical_warm(value), False)
                self.assertEqual(port.Refusal("warm"), self.shown(warm=value))

    def test_neg_chip_has_no_session_id(self) -> None:
        for key in ("session", "chat", "session_id"):
            with self.subTest(key=key):
                self.assertEqual(port.Refusal("warm"), self.shown(warm={**WARM, key: "s-1"}))
        self.assertEqual({"on", "minutes"}, set(self.shown(warm=WARM).warm))

    def test_warm_is_a_copy_and_absent_by_default(self) -> None:
        self.assertIsNone(self.shown().warm)
        for good in (WARM, {"on": True, "minutes": 0}, {"on": True, "minutes": 30}, {"on": False, "minutes": 0}):
            mine = dict(good)
            seen = self.shown(warm=mine).warm
            mine["minutes"] = 7
            self.assertEqual(good, seen)


class LaneCapTests(unittest.TestCase):
    """LANECAP2: the window takes 0 to LANES_MAX lanes, the conveyor's own cap."""

    def ask(self, n):
        return {"name": "conveyor_control", "action": "set_lanes", "slice": "", "n": n}

    def body(self, n):
        fields = {"action": "set_lanes", "slice": "", "n": n}
        return json.dumps({"wire": wire.WIRE, "name": "conveyor_control", "fields": fields}).encode()

    def refused(self, n):
        self.assertIsInstance(port.validate(self.ask(n)), port.Refusal)
        with self.assertRaises(wire.WireError):
            wire.decode_command(self.body(n))

    def test_nine_to_twelve_lanes_pass_port_and_wire(self) -> None:
        for n in (0, 8, 9, 12):
            with self.subTest(n=n):
                command = port.validate(self.ask(n))
                self.assertIsInstance(command, port.Command)
                self.assertEqual(command, wire.decode_command(self.body(n)))
                self.assertEqual(command, wire.decode_command(wire.encode_command(command)))

    def test_neg_thirteen_lanes_refused_in_port_and_wire(self) -> None:
        for n in (13, -1, 10**6):
            with self.subTest(n=n):
                self.refused(n)

    def test_neg_bool_lanes_refused(self) -> None:
        for n in (True, False):
            with self.subTest(n=n):
                self.refused(n)

    def test_window_and_conveyor_have_the_same_cap(self) -> None:
        def script(name):
            spec = importlib.util.spec_from_file_location(name + "_lanecap2", ROOT / "scripts" / (name + ".py"))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

        cap = script("conveyor").MAX_LANES_CAP
        caps = {"port": port.LANES_MAX, "board": board.LANES_MAX, "conv_request": conv_request.MAX_LANES,
                "conveyor_ctl": script("conveyor_ctl").MAX_LANES_CAP}
        self.assertEqual(12, port.LANES_MAX)
        for name, value in caps.items():
            with self.subTest(name=name):
                self.assertIs(type(value), int)
                self.assertEqual(cap, value)



class SendIdTests(unittest.TestCase):
    """NITROONCE1: send_text may carry an id; no other command may, and an odd id is refused."""

    ID = "0123456789abcdef" * 2

    def test_the_id_is_optional_and_kept(self):
        self.assertEqual({"send_text": ("send_id",)}, port.OPTIONAL)
        self.assertEqual(("text",), port.COMMANDS["send_text"])  # an older window's proposal stays whole
        plain = port.validate({"name": "send_text", "text": "hi"})
        self.assertEqual(("hi", ""), (plain.text, plain.send_id))
        self.assertEqual({"text": "hi"}, port.command_fields(plain))
        named = port.validate({"name": "send_text", "text": "hi", "send_id": self.ID})
        self.assertEqual(("hi", self.ID), (named.text, named.send_id))
        self.assertEqual({"text": "hi", "send_id": self.ID}, port.command_fields(named))
        self.assertNotEqual(plain, named)

    def test_neg_an_odd_id_is_refused(self):
        for bad in ("", self.ID[:-1], self.ID + "0", self.ID.upper(), "g" * 32, "\u0661" * 32, self.ID[:-1] + "\n",
                    Liar(self.ID), self.ID.encode(), 0, 1.0, None, True, [self.ID], {"id": self.ID}):
            with self.subTest(repr(bad)):
                self.assertIsInstance(port.validate({"name": "send_text", "text": "hi", "send_id": bad}), port.Refusal)

    def test_neg_no_other_command_takes_an_id(self):
        vm = view([CARD])
        for command in VALID:
            if command["name"] != "send_text":
                with self.subTest(command["name"]):
                    self.assertIsInstance(port.validate({**command, "send_id": self.ID}, vm), port.Refusal)
        self.assertIsInstance(port.validate({"name": "send_text", "send_id": self.ID}), port.Refusal)

    def test_a_device_id_is_exact(self):
        for good in ("0123456789abcdef", port.LOCAL_DEVICE):
            self.assertTrue(port.is_device(good), good)
        for bad in ("", "0123456789abcde", "0123456789ABCDEF", "0123456789abcdef0", "remote", Liar("local"), None, 1,
                    ["local"], b"local"):
            self.assertFalse(port.is_device(bad), repr(bad))


class AsPictureRowTests(unittest.TestCase):
    """ASIMAGE2: a row says whether its reply was asked for as a picture; anything but the real True is False."""

    def test_the_field_is_false_until_it_is_said(self):
        self.assertIs(port.Row(1, "text", "JARVIS", "", "x", "").as_picture, False)
        rows = view([entry(id="a"), entry(id="b", as_picture=True), entry(id="c", as_picture=False)]).rows
        self.assertEqual([r.as_picture for r in rows], [False, True, False])

    def test_neg_only_the_real_true_counts(self):
        for value in (None, 1, 0, "true", "", [], [True], {}, 1.0):
            with self.subTest(repr(value)):
                self.assertIs(view([entry(id="a", as_picture=value)]).rows[0].as_picture, False)


if __name__ == "__main__":
    unittest.main()
