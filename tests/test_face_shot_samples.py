"""Visual-check sample states: names, contract shapes, canvas texts and guards."""

import ast
import re
import unittest
from pathlib import Path

from jarvis.face import board_view, pair_form, pair_show, remaining, shot_samples, status_word
from tests.adversarial import HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "jarvis" / "face" / "shot_samples.py"
NAMES = {"card_plan_local", "card_security_remote", "card_decided", "notice_error", "notice_secret",
         "pair_start", "pair_failed", "pair_done", "pair_code", "pane_kalanlar", "pane_konveyor",
         "rail_four_topics", "status_each_tone"}
LEAKS = re.compile(r"[A-Za-z]:\\|100\.|\d{8,}")   # Windows path, tailnet address, long digit run


def fixture(stem, name):
    """Read a literal fixture from a QML test file without importing it (no Qt, no audit hook)."""
    tree = ast.parse((ROOT / "tests" / f"test_face_{stem}_qml.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{stem}: no fixture {name}")


def strings(value):
    """Every key and string leaf, recursively."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, str):
        yield value


def pair_values(form):
    return {"address": form.address, "port": form.port, "code": form.code, "name": form.name,
            "status": form.status, "message": form.message, "errors": form.errors, "canSubmit": form.can_submit}


class ShapeTests(unittest.TestCase):
    def setUp(self):
        self.s = shot_samples.samples()

    def same_types(self, expected, value):
        self.assertEqual(set(expected), set(value))
        for key, item in expected.items():
            self.assertIs(type(value[key]), type(item), key)

    def test_names(self):
        self.assertEqual(set(self.s), NAMES)
        each(self, sorted(NAMES), lambda name: self.assertIs(type(self.s[name]), dict))

    def test_cards_match_fixture_and_decisions(self):
        plan = fixture("approval_card", "PLAN")
        for name in ("card_plan_local", "card_security_remote", "card_decided"):
            cards = self.s[name]["cards"]
            self.assertEqual(len(cards), 1)
            for card_id, card in cards.items():
                self.same_types(plan, card)
                self.assertEqual(card_id, card["cardId"])            # K5
                self.assertIs(card["basisAvailable"], False)         # K7
                if card["waiting"]:
                    self.assertRegex(card["leftLabel"], r"^\d+ dk kaldı$")   # K10
        plan_card = self.s["card_plan_local"]["cards"]["c1"]
        self.assertEqual(plan_card["title"], "Sırayı değiştir: önce yüz ve beyin, N6 yanında sürsün")
        self.assertEqual(plan_card["body"], "Dayanak: 00:51 ve 00:55'teki sözlerin. Onaylarsan karar kaydına "
                                            "işlenir; süre dolarsa ret sayılır.")
        self.assertIs(plan_card["canDecide"], True)
        remote = self.s["card_security_remote"]["cards"]["c2"]
        self.assertEqual(remote["title"], "Korumalı dosya değişikliği için anahtar")
        self.assertEqual(remote["lockNote"], "Bu onay yalnız Predator'daki pencereden verilir.")   # K6
        self.assertIs(remote["canDecide"], False)
        decided = self.s["card_decided"]["cards"]["c3"]
        self.assertIs(decided["waiting"], False)
        self.assertTrue(decided["resultLabel"])

    def test_notices(self):
        error = self.s["notice_error"]["notices"]["n1"]
        self.same_types(fixture("notice_bar", "ERROR"), error)
        self.assertEqual((error["strong"], error["text"]), ("Cevap üretilemedi.", "Sözün kayıtta duruyor, kaybolmadı."))
        self.assertEqual((error["actionLabel"], error["actionId"]), ("", ""))   # K8: no retry command on main
        secret = self.s["notice_secret"]["notices"]["n2"]
        self.same_types(fixture("notice_bar", "SECRET"), secret)
        self.assertEqual((secret["text"], secret["mono"], secret["tail"]),
                         ("Telefona giden kopya: ", "[gizli içerik var; PC'de bak]", " · asıl metin yalnız burada."))
        self.assertEqual(len(self.s["notice_error"]["notices"]) + len(self.s["notice_secret"]["notices"]), 2)  # K9

    def test_pair_states_follow_the_form(self):
        start = fixture("pair_screen", "START")
        self.assertEqual(self.s["pair_start"]["pair"], start)
        self.assertEqual(self.s["pair_start"]["pair"], pair_values(pair_form.start()))
        form = pair_form.start()
        for key, text in (("address", "127.0.0.1"), ("code", "1234 5678"), ("name", "Nitro")):
            form, _ = pair_form.step(form, pair_form.Edit(key, text))
        form, sent = pair_form.step(form, pair_form.Submit())
        self.assertEqual(len(sent), 1)
        for name, outcome in (("pair_done", "ok"), ("pair_failed", "unpaired")):
            value = self.s[name]["pair"]
            self.same_types(start, value)
            self.assertEqual(value, pair_values(pair_form.step(form, pair_form.Result(outcome))[0]))

    def test_pair_code(self):
        value = self.s["pair_code"]["pairCode"]
        self.same_types(fixture("pair_code_card", "SHOWN"), value)
        self.assertEqual(value["codeText"], "1234 5678")
        self.assertEqual(value, pair_show.view(pair_show.show("1234" "5678", 300, 1000), 1001))

    def test_panes(self):
        kalanlar = self.s["pane_kalanlar"]
        self.assertEqual(kalanlar["pane"], {"tab": "kalanlar"})
        doc = kalanlar["remaining"]
        self.assertEqual(set(doc), set(remaining.empty()))
        self.assertTrue(3 <= len(doc["rows"]) <= 5)
        for row in doc["rows"]:
            self.assertEqual(set(row), remaining.ROW_KEYS)
            self.assertTrue(all(type(v) is str for v in row.values()))
        self.assertEqual({row["tone"] for row in doc["rows"]}, set(remaining.TONES))
        konveyor = self.s["pane_konveyor"]
        self.assertEqual(konveyor["pane"], {"tab": "konveyor"})
        self.assertEqual(set(konveyor["board"]), set(fixture("board_tab", "FULL")))
        now = 1_800_000_000
        raw = {"updated": now - 120, "lanes_running": 2, "lanes_max": 4, "ready_count": 3, "waiting_for_salih": 1,
               "usage_pct": 42, "plan_pct": 55, "projected_pct": 70, "reset_at": now + 3 * 86400,
               "today_passed": 5, "queue_head": ["FACEDEMO3"],
               "lanes": [{"id": "FACEDEMO1", "doing": "test koşuyor", "since": now - 240},
                         {"id": "TALKDEMO2", "doing": "rapor yazıyor", "since": now - 720}]}
        self.assertEqual(konveyor["board"], board_view.to_face(raw, now))

    def test_rail(self):
        topics = self.s["rail_four_topics"]["topics"]
        keys = set().union(*fixture("topic_rail", "SAMPLE")["items"])
        self.assertEqual(len(topics["items"]), 4)
        for item in topics["items"]:
            self.assertEqual(set(item), keys)
            self.assertIs(type(item["current"]), bool)
            self.assertIs(type(item["needsYou"]), bool)
        self.assertEqual(sum(item["current"] for item in topics["items"]), 1)
        self.assertEqual(sum(item["needsYou"] for item in topics["items"]), 1)

    def test_status_each_tone(self):
        expected = [status_word.word("", link, ring) for link, ring in
                    (("ok", "idle"), ("ok", "thinking"), ("ok", "needs_you"), ("unreachable", "idle"))]
        self.assertEqual(self.s["status_each_tone"]["statuses"], expected)
        self.assertEqual({s["tone"] for s in expected}, {"ok", "busy", "needs_you", "down"})


class NegativeTests(unittest.TestCase):
    def test_module_imports_and_calls_nothing_outside(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        self.assertEqual([n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))], [])
        banned = {"open", "socket", "time", "os", "datetime", "subprocess", "environ", "__import__", "eval",
                  "exec", "compile", "getattr", "globals", "heartbeat"}
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        used |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertEqual(used & banned, set())

    def test_no_path_address_or_long_digits(self):
        each(self, ["C:\\x", "d:\\data", "100.64.0.7", "12345678", "kod 123456789"],
             lambda bad: self.assertRegex(bad, LEAKS))                # the scan can fail
        each(self, sorted(set(strings(shot_samples.samples()))), lambda text: self.assertNotRegex(text, LEAKS))

    def test_each_call_is_fresh(self):
        def poison(text):
            first = shot_samples.samples()
            first["pair_start"]["pair"]["name"] = text
            first["pane_konveyor"]["board"]["lanes"].append({"id": text})
            first["card_plan_local"]["cards"]["c1"]["title"] = text
            self.assertNotIn(text, set(strings(shot_samples.samples())))
        each(self, HOSTILE_TEXT, poison)


if __name__ == "__main__":
    unittest.main()
