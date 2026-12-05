"""Visual-check sample states: names, contract shapes, canvas texts and guards."""

import ast
import re
import unittest
from pathlib import Path

from jarvis.face import board_view, composer, pair_form, pair_show, remaining, shot_samples, status_word
from tests.adversarial import HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "jarvis" / "face" / "shot_samples.py"
NAMES = {"card_plan_local", "card_security_remote", "card_decided", "notice_error", "notice_secret",
         "pair_start", "pair_failed", "pair_done", "pair_code", "pane_kalanlar", "pane_konveyor",
         "rail_four_topics", "status_each_tone"}
LEAKS = re.compile(r"[A-Za-z]:[\\/]|[\\/]{2}[\w.?]|100\.|\d{8,}")   # Windows/UNC path, tailnet address, long digit run


def fixture(stem, name, path=None):
    """Read a literal fixture from a QML test file (or path) without importing it (no Qt, no audit hook)."""
    tree = ast.parse((path or ROOT / "tests" / f"test_face_{stem}_qml.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{stem}: no fixture {name}")


def canvas_shapes(plan, rail, item, board):
    """FACECILA12 canvas samples -> exact face shape, from view.py's row roles and composer's view."""
    view_py = ROOT / "jarvis" / "face" / "view.py"
    block = dict(fixture("view", "_EMPTY_BLOCK", view_py), spans=[{"s": "", "b": False, "i": False, "c": False, "href": ""}])
    row = {"kind": "", "who": "", "sourceLabel": "", "time": "", "voiceSeconds": -1, "readMinutes": 0,
           "blocks": [block], "cardId": "", "chips": [], "system": False}
    assert set(row) | {"entryId"} == set(fixture("view", "ROLES", view_py))   # entryId is the rows-map key
    c = composer.Composer()
    v = composer.view(c)
    comp = {"state": c.state, "text": c.text, "canSend": v.can_send, "sendReason": v.send_reason,
            "talkLabel": v.talk_label, "elapsed": -1, "mode": c.mode, "corrections": [[""]], "splitNote": ""}
    header = {"status": status_word.word("", "ok", "idle"), "ring": "", "link": ""}
    ring, talk = {"composer": comp, "ring": ""}, {"composer": comp, "talkAvailable": True}
    return {
        "f1_header_full": header, "f1_header_reader": header,
        "f1_turn_blocks": {"rows": {"j2": row}}, "f1_salih_long": {"rows": {"s1": row}},
        "f1_salih_short": {"rows": {"s2": row}}, "f1_reply_actions": {"rows": {"j1": row}},
        "f1_turns_collapsed": {"rows": {"e1": row, "s1": row}}, "f1_turn_read_minutes": {"rows": {"j1": row}},
        "f2_card_basis": {"cards": {"c4": dict(plan, basisAvailable=True)}},
        "f2_notice_info": {"notices": {"n3": fixture("notice_bar", "ERROR")}},
        "f3_ring_idle": ring, "f3_ring_listening": ring, "f3_ring_needs_you": ring,
        "f4_rail_recap": {"topics": dict(rail, items=[item]), "recapAvailable": True},
        "f5_composer_idle": {"composer": comp}, "f5_composer_typing": {"composer": comp},
        "f5_composer_listening": talk, "f5_composer_understood": {"composer": comp}, "f5_talk_available": talk,
        "f6_konveyor_quota": {"pane": {"tab": ""}, "board": board},
        "f7_dock_open": dict(ring, talkAvailable=True), "f7_dock_closed": dict(ring, talkAvailable=True),
    }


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


def contract_shapes():
    """name -> the exact face shape of that sample, built from the fixtures the QML tests on main use."""
    plan, start = fixture("approval_card", "PLAN"), fixture("pair_screen", "START")
    rail = fixture("topic_rail", "SAMPLE")
    item = {key: value for topic in rail["items"] for key, value in topic.items()}   # items carry current or needsYou
    # board FULL notes "contract 12: text; numbers also accepted"; board_view.to_face emits text, so text is the shape.
    board = dict(fixture("board_tab", "FULL"), lanesMax="", todayCount="")
    return {
        "card_plan_local": {"cards": {"c1": plan}}, "card_security_remote": {"cards": {"c2": plan}},
        "card_decided": {"cards": {"c3": plan}},
        "notice_error": {"notices": {"n1": fixture("notice_bar", "ERROR")}},
        "notice_secret": {"notices": {"n2": fixture("notice_bar", "SECRET")}},
        "pair_start": {"pair": start}, "pair_failed": {"pair": start}, "pair_done": {"pair": start},
        "pair_code": {"pairCode": fixture("pair_code_card", "SHOWN")},
        "pane_kalanlar": {"pane": {"tab": ""},
                          "remaining": dict(remaining.empty(), rows=[{key: "" for key in remaining.ROW_KEYS}])},
        "pane_konveyor": {"pane": {"tab": ""}, "board": board},
        "rail_four_topics": {"topics": dict(rail, items=[item])},
        "status_each_tone": {"statuses": [status_word.word("", "ok", "idle")]},
        **canvas_shapes(plan, rail, item, board),
    }


class ShapeTests(unittest.TestCase):
    def setUp(self):
        self.s = shot_samples.samples()

    def same_types(self, expected, value, path="sample"):
        """Exact shape: the same type at every node, the same key set in every dict, each list item like the first."""
        self.assertIs(type(value), type(expected), path)
        if isinstance(expected, dict):
            self.assertEqual(set(value), set(expected), path)
            for key, item in expected.items():
                self.same_types(item, value[key], f"{path}.{key}")
        elif isinstance(expected, list) and expected:
            for index, item in enumerate(value):
                self.same_types(expected[0], item, f"{path}[{index}]")

    def check_waiting(self, s):
        for name, card_id in (("card_plan_local", "c1"), ("card_security_remote", "c2")):
            card = s[name]["cards"][card_id]
            self.assertIs(card["waiting"], True, card_id)
            self.assertRegex(card["leftLabel"], r"^\d+ dk kaldı$", card_id)   # K10

    def check_kinds(self, s):   # K9: one error, one secret, no connection warning
        self.assertEqual({key: n["kind"] for key, n in s["notice_error"]["notices"].items()}, {"n1": "error"})
        self.assertEqual({key: n["kind"] for key, n in s["notice_secret"]["notices"].items()}, {"n2": "secret"})

    def test_names(self):
        canvas = {n for n in self.s if re.fullmatch(r"f[1-7]_[a-z_]+", n)}  # FACECILA12 canvas samples
        self.assertEqual(len(canvas), 22)
        self.assertEqual(set(self.s), NAMES | canvas)
        each(self, sorted(self.s), lambda name: self.assertIs(type(self.s[name]), dict))

    def test_every_sample_has_the_contract_shape(self):
        shapes = contract_shapes()
        self.assertEqual(set(shapes), set(self.s))   # all 35: the 13 old and the 22 canvas samples
        each(self, sorted(shapes), lambda name: self.same_types(shapes[name], self.s[name], name))

    def test_rows_hold_only_what_the_view_sends(self):
        def check(name):
            for key, row in self.s[name].get("rows", {}).items():
                self.assertEqual(row["voiceSeconds"], -1, (name, key))   # view.row_dict never sends a duration
                if row["kind"] == "earlier":
                    self.assertEqual(row["who"], "jarvis", (name, key))   # view.fold's earlier row
        each(self, sorted(self.s), check)
        self.assertEqual(sum(len(v.get("rows", {})) for v in self.s.values()), 7)

    def test_shape_check_catches_each_drift(self):
        shapes = contract_shapes()

        def drift(case):
            name, change = case
            value = shot_samples.samples()[name]
            change(value)
            with self.assertRaises(AssertionError):
                self.same_types(shapes[name], value, name)
        each(self, [
            ("pair_start", lambda v: v["pair"].update(canSubmit=0)),
            ("pair_code", lambda v: v["pairCode"].update(visible=1)),
            ("card_plan_local", lambda v: v.update(extra="")),
            ("card_decided", lambda v: v["cards"]["c3"].update(waiting=0)),
            ("card_security_remote", lambda v: v["cards"].update(c9=v["cards"].pop("c2"))),
            ("notice_error", lambda v: v["notices"]["n1"].pop("actionId")),
            ("pane_kalanlar", lambda v: v["remaining"].update(title=1)),
            ("pane_kalanlar", lambda v: v["remaining"]["rows"][3].update(extra="")),
            ("pane_kalanlar", lambda v: v["pane"].update(tab=None)),
            ("pane_konveyor", lambda v: v["board"]["lanes"][1].update(age=4)),
            ("pane_konveyor", lambda v: v["board"].update(usagePct="42")),
            ("rail_four_topics", lambda v: v["topics"].pop("groupLabel")),
            ("rail_four_topics", lambda v: v["topics"]["items"][2].update(title=1)),
            ("rail_four_topics", lambda v: v["topics"]["items"][0].update(ageLabel=None)),
            ("status_each_tone", lambda v: v["statuses"][3].update(tone=None)),
            ("f5_talk_available", lambda v: v.update(extra="")),
            ("f6_konveyor_quota", lambda v: v["board"].update(extra="")),
            ("f6_konveyor_quota", lambda v: v["board"]["plan"][0].pop("current")),
            ("f1_salih_long", lambda v: v["rows"]["s1"].update(voiceSeconds="48")),
            ("f1_turn_blocks", lambda v: v["rows"]["j2"]["blocks"][0].update(extra="")),
            ("f7_dock_open", lambda v: v["composer"].pop("splitNote")),
            ("f7_dock_closed", lambda v: v.pop("talkAvailable")),
            ("f1_header_full", lambda v: v["status"].update(word=1)),
            ("f2_card_basis", lambda v: v["cards"]["c4"].update(basisAvailable=1)),
            ("f4_rail_recap", lambda v: v.update(recapAvailable="yes")),
        ], drift)

    def test_waiting_and_kind_checks_catch_flips(self):
        def flip(case):
            name, group, key, field, value, check = case
            s = shot_samples.samples()
            s[name][group][key][field] = value
            with self.assertRaises(AssertionError):
                check(s)
        each(self, [("card_plan_local", "cards", "c1", "waiting", False, self.check_waiting),
                    ("card_security_remote", "cards", "c2", "waiting", False, self.check_waiting),
                    ("notice_error", "notices", "n1", "kind", "connection", self.check_kinds),
                    ("notice_secret", "notices", "n2", "kind", "connection", self.check_kinds)], flip)

    def test_statuses_key_is_a_named_placeholder(self):
        lines = SOURCE.read_text(encoding="utf-8").splitlines()
        at = next(i for i, line in enumerate(lines) if '{"statuses":' in line)
        self.assertIn('"statuses" is a placeholder key', lines[at - 1])

    def test_cards_match_fixture_and_decisions(self):
        plan = fixture("approval_card", "PLAN")
        for name in ("card_plan_local", "card_security_remote", "card_decided"):
            cards = self.s[name]["cards"]
            self.assertEqual(len(cards), 1)
            for card_id, card in cards.items():
                self.same_types(plan, card)
                self.assertEqual(card_id, card["cardId"])            # K5
                self.assertIs(card["basisAvailable"], False)         # K7
        self.check_waiting(self.s)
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
        self.check_kinds(self.s)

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
        each(self, ["C:\\x", "d:\\data", "C:/x", "c:/Users", "\\\\host\\share", "//host/share", "100.64.0.7",
                    "12345678", "kod 123456789", "\\\\.\\pipe\\x", "\\\\?\\UNC\\host\\share"],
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
