"""Pairing form transitions, hostile inputs and code redaction."""

import ast
import random
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

from jarvis.face import pair_form
from jarvis.face.pair_form import Edit, Pair, Reset, Result, Submit, start, step
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each


CODE = "76358129"
TYPED_CODE = "7635 - 8129"
VALID = {"address": "100.64.0.1", "port": "48117", "code": TYPED_CODE, "name": "Salon"}
ERRORS = {
    "address": "Predator'ın Tailscale adresini yaz (100. ile başlar)",
    "port": "Port 1024 ile 65535 arasında olmalı",
    "code": "Kod 8 haneli",
    "name": "Bu bilgisayara bir ad ver",
}


class PairFormTests(unittest.TestCase):
    def advance(self, form, event):
        updated, effects = step(form, event)
        secrets = {CODE, TYPED_CODE, form.code, updated.code} - {""}
        for record in (form, updated, *effects):
            for rendered in (repr(record), str(record)):
                self.assertIn("code=<hidden>", rendered)
                for secret in secrets:
                    self.assertNotIn(secret, rendered)
        for state in (form, updated):
            for message in (state.message, *state.errors.values()):
                for secret in secrets:
                    self.assertNotIn(secret, message)
        return updated, effects

    def filled(self, **overrides):
        form = start()
        for field, text in {**VALID, **overrides}.items():
            form, effects = self.advance(form, Edit(field, text))
            self.assertEqual(effects, ())
        return form

    def test_start_empty_and_reset(self):
        form = start()
        self.assertEqual((form.address, form.port, form.code, form.name), ("", "48117", "", ""))
        self.assertEqual((form.status, form.message, form.errors, form.can_submit), ("idle", "", {}, False))
        with self.assertRaises(FrozenInstanceError):
            form.name = "changed"
        self.assertEqual(self.advance(form, Submit()), (form, ()))
        ready = self.filled()
        sending, _ = self.advance(ready, Submit())
        done, _ = self.advance(sending, Result("ok"))
        failed, _ = self.advance(sending, Result("unpaired"))
        for state in (form, ready, sending, done, failed):
            self.assertEqual(self.advance(state, Reset()), (form, ()))

    def test_submit_normalizes_one_effect_and_ignores_edits_while_sending(self):
        typed = "  Sa\u202alon\x00  "
        form = self.filled(address="127.0.0.5", port="00048117", name=typed)
        self.assertEqual((form.port, form.code, form.name), ("00048117", TYPED_CODE, typed))
        self.assertTrue(form.can_submit)
        sending, effects = self.advance(form, Submit())
        self.assertEqual(effects, (Pair("127.0.0.5", 48117, CODE, "Salon"),))
        self.assertEqual((sending.status, sending.message, sending.can_submit), ("sending", "Eşleştiriliyor…", False))
        for event in (Submit(), Edit("code", ""), Edit("address", "100.64.0.2")):
            ignored, effects = self.advance(sending, event)
            self.assertIs(ignored, sending)
            self.assertEqual(effects, ())
        done, effects = self.advance(sending, Result("ok"))
        self.assertEqual((done.status, done.code, done.message, done.can_submit), ("done", "", "Eşleşti", False))
        self.assertEqual(effects, ())
        edited, _ = self.advance(done, Edit("code", TYPED_CODE))
        self.assertFalse(edited.can_submit)
        self.assertEqual(self.advance(edited, Submit()), (edited, ()))

    def test_failure_messages_clear_code_and_allow_retry(self):
        outcomes = {
            "unpaired": "Kod yanlış ya da süresi dolmuş. Predator'dan yeni kod al.",
            "unreachable": "Predator'a ulaşılamıyor. Tailscale açık mı?",
            "wire_version": "Sürüm uyuşmuyor. Bu bilgisayardaki paketi güncelle.",
            CODE: "Eşleştirilemedi.",
        }
        form = self.filled()
        sending, _ = self.advance(form, Submit())
        for outcome, message in outcomes.items():
            with self.subTest(message=message):
                failed, effects = self.advance(sending, Result(outcome))
                self.assertEqual((failed.status, failed.message, effects), ("failed", message, ()))
                self.assertEqual((failed.code, failed.errors, failed.can_submit), ("", {}, False))
                self.assertEqual((failed.address, failed.port, failed.name), (form.address, form.port, form.name))
                self.assertEqual(self.advance(failed, Submit()), (failed, ()))
                retry, _ = self.advance(failed, Edit("code", TYPED_CODE))
                self.assertTrue(retry.can_submit)
                self.assertEqual(self.advance(retry, Submit()), self.advance(form, Submit()))

    def test_field_matrix_and_validation_on_every_edit(self):
        large = "x" * 1_000_000
        invalid = {
            "address": ("0.0.0.0", "192.168.1.5", "10.0.0.1", "8.8.8.8", "100.64.0.1 ", "100.300.1.1",
                        "predator", "::1", "100.63.255.255", "100.128.0.0", large),
            "port": ("0", "80", "65536", "48117 ", "4e4", "４８１１７", "9" * 5000),
            "code": ("1234567", "123456789", "１２３４５６７８", "abcdefgh", "1234\t5678"),
            "name": ("   ", "\u202e", "\x00", large, "x" * 41),
        }
        valid = {
            "address": ("127.0.0.0", "127.255.255.255", "100.64.0.0", "100.127.255.255"),
            "port": ("1024", "65535", "0" * 5000 + "48117"),
            "code": ("1234-5678", "1234 5678"),
            "name": ("x", "x" * 40, HOSTILE_TEXT[0], "A\x00B"),
        }
        form = self.filled()
        for field in VALID:
            with self.subTest(field=field):
                def check(text, error):
                    edited, effects = self.advance(form, Edit(field, text))
                    self.assertIs(getattr(edited, field), text)
                    self.assertEqual(effects, ())
                    self.assertEqual(edited.errors, {field: ERRORS[field]} if error else {})
                    self.assertEqual(edited.can_submit, bool(text) and not error)
                    return edited

                each(self, invalid[field], lambda text: check(text, True))
                each(self, valid[field], lambda text: check(text, False))
                check("", False)
        invalid_form, _ = self.advance(form, Edit("address", "predator"))
        invalid_form, _ = self.advance(invalid_form, Edit("name", " "))
        self.assertEqual(invalid_form.errors, {field: ERRORS[field] for field in ("address", "name")})
        corrected, _ = self.advance(invalid_form, Edit("address", VALID["address"]))
        self.assertEqual(corrected.errors, {"name": ERRORS["name"]})

    def test_bad_events_and_result_outside_sending_are_ignored(self):
        class HostileText(str):
            def __hash__(self):
                raise AssertionError("must ignore str subclass")

            def __eq__(self, other):
                raise AssertionError("must ignore str subclass")

        class OtherEdit(Edit):
            pass

        ready = self.filled()
        sending, _ = self.advance(ready, Submit())
        malformed = [None, object(), "Submit", {}, (), OtherEdit("name", "X"),
                     Edit("status", "idle"), Edit([], "value"), Edit(HostileText("name"), "value"),
                     Edit("name", HostileText("name")), Result(HostileText("ok")),
                     *(Edit("name", value) for value in HOSTILE_NUMBERS if type(value) is not str),
                     Result(7)]
        for state in (ready, sending):
            for event in malformed:
                updated, effects = self.advance(state, event)
                self.assertIs(updated, state)
                self.assertEqual(effects, ())
        for state in (start(), ready, self.advance(sending, Result("ok"))[0],
                      self.advance(sending, Result("unreachable"))[0]):
            updated, effects = self.advance(state, Result("ok"))
            self.assertIs(updated, state)
            self.assertEqual(effects, ())

    def test_random_sequences_emit_only_for_valid_submit(self):
        rng = random.Random(28)
        defaults = {**dict.fromkeys(VALID, ""), "port": "48117"}
        invalid = {"address": "8.8.8.8", "port": "65536", "code": "bad input", "name": " "}
        edits = [Edit(field, value) for field in VALID for value in (VALID[field], invalid[field], "")]
        events = edits + [Submit()] * 6 + [Reset(), Result("ok"), Result("unpaired")]
        pairs = 0
        for _ in range(40):
            form = start()
            fields, status = defaults.copy(), "idle"
            for index in range(120):
                event = rng.choice(events)
                expected = ()
                if type(event) is Edit and status != "sending":
                    fields[event.field] = event.text
                elif type(event) is Submit and status in ("idle", "failed") and fields == VALID:
                    expected = (Pair(VALID["address"], 48117, CODE, VALID["name"]),)
                    status = "sending"
                elif type(event) is Result and status == "sending":
                    fields["code"] = ""
                    status = "done" if event.outcome == "ok" else "failed"
                elif type(event) is Reset:
                    fields, status = defaults.copy(), "idle"
                form, effects = self.advance(form, event)
                with self.subTest(index=index):
                    self.assertEqual(effects, expected)
                    self.assertEqual(form.status, status)
                    self.assertEqual({field: getattr(form, field) for field in VALID}, fields)
                    self.assertEqual(form.can_submit, status in ("idle", "failed") and fields == VALID)
                pairs += len(effects)
        self.assertGreater(pairs, 0)

    def test_static_imports_are_exact(self):
        tree = ast.parse(Path(pair_form.__file__).read_text(encoding="utf-8"))
        imports = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        imports |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        self.assertEqual(imports, {"ipaddress", "dataclasses", "jarvis.face.port"})

    def test_a_locked_address_is_told_how_long_to_wait(self):
        sending, _ = self.advance(self.filled(), Submit())
        for minutes in (1, 5, 1440):
            failed, effects = self.advance(sending, Result(f"locked:{minutes}"))
            self.assertEqual(("failed", f"Çok fazla deneme oldu. {minutes} dakika bekle, sonra yeniden dene.", ()),
                             (failed.status, failed.message, effects))
            self.assertNotEqual(failed.message, self.advance(sending, Result("unpaired"))[0].message)

    def test_neg_an_odd_lock_answer_names_no_minutes(self):
        sending, _ = self.advance(self.filled(), Submit())
        plain = self.advance(sending, Result("no such outcome"))[0].message
        for bad in ("locked", "locked:", "locked:0", "locked:1441", "locked:-1", "locked:5 ", "locked:1.5", "locked:\u0663",
                    "locked:\u00b2", "locked:00005", "locked:" + "9" * 5000, "Locked:5", " locked:5", "locked:x"):
            with self.subTest(bad[:20]):
                self.assertEqual(plain, self.advance(sending, Result(bad))[0].message)
