"""BRAINMENU1: the efforts each model family offers (brain_menu), from a catalog file in a temp folder."""
import json
import tempfile
import unittest
import weakref
from collections import OrderedDict, defaultdict
from pathlib import Path

from jarvis import brain_choice, brain_menu, brain_override, model_catalog
from jarvis.brain_override import EFFORT_LADDER, FAMILIES, Refused
from tests.adversarial import each


def row(model, efforts):
    """One model row as intent.claude_model_catalog builds it."""
    return {"id": model, "name": model.title(), "resolved": "claude-%s-5-5" % model, "description": "", "efforts": efforts}


ROWS = [row("default", list(EFFORT_LADDER)), row("fable", ["high", "low", "medium", "bogus"]),
        row("opus", list(EFFORT_LADDER)), row("sonnet", ["low", "medium", "high"]), row("haiku", []),
        row("opus-next", ["low", "high"])]
OFFERED = {"fable": ("low", "medium", "high"), "opus": EFFORT_LADDER, "sonnet": ("low", "medium", "high"), "haiku": ()}


def catalog_file(path, models):
    """path, once it holds these Claude rows as the real catalog writes them."""
    entry = {"entry": {"id": "claude", "status": "available", "models": models}, "checked_at": 1.0}
    if not model_catalog.save(path, {"claude": entry}):
        raise AssertionError("catalog not written")
    return path


class MenuTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "provider-catalog.json"

    def saved(self, models):
        """The rows after a round trip through the real catalog file, next to another provider's rows."""
        entries = {"claude": models, "codex": [row("sonnet", ["max"])]}
        self.assertTrue(model_catalog.save(self.file, {
            pid: {"entry": {"id": pid, "status": "available", "models": got}, "checked_at": 1.0}
            for pid, got in entries.items()}))
        return brain_menu.rows(self.file)

    def test_neg_effort_not_supported_by_family_refused(self):
        catalog = self.saved(ROWS)
        self.assertEqual(brain_override.choose("haiku", "max"), ("haiku", "max"))  # CDX F1: the ladder without a row
        self.assertEqual(brain_menu.choose("haiku", "max", catalog), Refused("bad_effort"))
        for family in FAMILIES:
            for effort in set(EFFORT_LADDER) - set(OFFERED[family]):
                self.assertEqual(brain_menu.choose(family, effort, catalog), Refused("bad_effort"), (family, effort))

        def bad(effort):
            self.assertEqual(brain_menu.choose("fable", effort, catalog), Refused("bad_effort"))
        each(self, ["bogus", "ultra", "", "HIGH", " high", 3, True, ["high"]], bad)

    def test_neg_unknown_family_refused(self):
        catalog = self.saved(ROWS)

        def check(family):
            self.assertEqual(brain_menu.choose(family, "high", catalog), Refused("unknown_model"))
        each(self, ["default", "opus-next", "claude-opus-4", "gpt-5", "Opus", "opus ", "opus[1m]", "", None, 5,
                    ["opus"], {"opus": 1}], check)

    def test_neg_family_missing_from_the_catalog_is_not_offered(self):
        catalog = self.saved([row("default", list(EFFORT_LADDER)), row("opus", ["low"])])
        self.assertEqual(brain_menu.menu(catalog), {"opus": ("low",)})
        for effort in EFFORT_LADDER + (None,):
            self.assertEqual(brain_menu.choose("haiku", effort, catalog), Refused("unknown_model"))

    def test_neg_unreadable_catalog_offers_nothing(self):
        def nothing(catalog):
            self.assertEqual(brain_menu.menu(catalog), {})
            for family in FAMILIES:
                for effort in ("high", None):
                    self.assertEqual(brain_menu.choose(family, effort, catalog), Refused("unknown_model"))

        def from_path(path):
            self.assertEqual(brain_menu.rows(path), [])
            nothing(brain_menu.rows(path))
        each(self, [self.file, self.file.parent, None, 5, "bad\0name"], from_path)  # missing, a folder, not a path

        def from_raw(raw):
            self.file.write_bytes(raw)
            from_path(self.file)
        entry = {"id": "claude", "status": "available", "models": 5}
        foreign = {"version": 1, "providers": {"claude": {"entry": entry, "checked_at": 1.0}}}
        each(self, [b"", b"{", b"\xff\xfe{}", b"[]", b"null", b"[" * 100000, b'{"version": 1, "providers": {}}',
                    json.dumps(foreign).encode(), json.dumps({**foreign, "version": 99}).encode()], from_raw)
        self.saved(ROWS)
        each(self, [None, 5, "opus", {"opus": 1}, model_catalog.load(self.file), [], ["opus", 5, None]], nothing)

    def test_neg_row_without_an_effort_list_is_not_offered(self):
        def check(efforts):
            self.assertEqual(brain_menu.menu([row("opus", efforts)]), {})
            self.assertEqual(brain_menu.choose("opus", None, [row("opus", efforts)]), Refused("unknown_model"))
        each(self, [None, 5, "high", {"high": 1}], check)

    def test_neg_full_id_row_without_an_effort_list_is_not_offered(self):
        def check(efforts):
            catalog = [row("claude-opus-5", efforts)]
            self.assertEqual(brain_menu.menu(catalog), {})
            self.assertEqual(brain_menu.choose("opus", None, catalog), Refused("unknown_model"))
        each(self, [None, 5, "high", {"high": 1}], check)

    def test_neg_effort_that_is_not_exactly_str_refused(self):
        class Text(str):
            pass
        self.assertEqual(brain_menu.choose("opus", "high", ROWS), ("opus", "high"))
        self.assertEqual(brain_menu.choose("opus", Text("high"), ROWS), Refused("bad_effort"))

    def test_neg_duplicate_key_makes_the_catalog_unreadable(self):
        self.assertTrue(self.saved(ROWS))
        good = self.file.read_text(encoding="utf-8")
        data = json.loads(good)
        for path in ((), ("providers",), ("providers", "claude"), ("providers", "claude", "entry"),
                     ("providers", "claude", "entry", "models", 1)):
            inner = data
            for step in path:
                inner = inner[step]
            key = next(iter(inner))
            text = json.dumps(inner)
            twice = "{%s: %s, %s" % (json.dumps(key), json.dumps(inner[key]), text[1:])
            whole = json.dumps(data).replace(text, twice, 1)
            self.assertEqual(json.loads(whole), data)  # json.loads alone hides it
            self.file.write_text(whole, encoding="utf-8")
            self.assertEqual(brain_menu.rows(self.file), [], path)

    def test_neg_catalog_over_the_size_cap_is_unreadable(self):
        got = self.saved(ROWS)
        raw = self.file.read_bytes()
        self.file.write_bytes(raw + b" " * (brain_menu.MAX_BYTES - len(raw)))
        self.assertEqual(brain_menu.rows(self.file), got)
        self.file.write_bytes(raw + b" " * (brain_menu.MAX_BYTES + 1 - len(raw)))
        self.assertEqual(brain_menu.rows(self.file), [])

    def test_neg_lookalike_or_broken_id_is_not_offered(self):
        def check(model):
            self.assertEqual(brain_menu.menu([{**row("fable", ["high"]), "id": model}]), {})
        each(self, ["claude-fablex-1", "claude-fable", "fable-5", "my-claude-fable-5", "fable[1m]", "", 5, None,
                    ["fable"]], check)

    def test_family_without_an_alias_row_offers_what_all_its_models_take(self):
        """The live list (CLAUDE_LIVE in test_model_list_newest) names Fable only by full ids."""
        catalog = self.saved([row("default", list(EFFORT_LADDER)), row("opus", list(EFFORT_LADDER)),
                              row("claude-fable-5-1", ["low", "medium", "high", "max"]),
                              row("claude-fable-5", ["medium", "high", "xhigh"])])
        self.assertEqual(brain_menu.menu(catalog), {"fable": ("medium", "high"), "opus": EFFORT_LADDER})
        self.assertEqual(brain_menu.choose(*brain_choice.DEFAULT, catalog), brain_choice.DEFAULT)
        for effort in ("low", "xhigh", "max"):
            self.assertEqual(brain_menu.choose("fable", effort, catalog), Refused("bad_effort"), effort)

    def test_alias_row_wins_over_full_ids(self):
        catalog = self.saved([row("claude-opus-4-6", ["low"]), row("opus", ["low", "high"]), row("opus", ["max"])])
        self.assertEqual(brain_menu.menu(catalog), {"opus": ("low", "high")})

    def test_alias_without_efforts_keeps_first_place(self):
        full, second = row("claude-opus-4-6", ["low"]), row("opus", ["max"])

        def check(alias):
            for catalog in ([alias, full], [full, alias], [alias, second], [alias, full, second]):
                self.assertEqual(brain_menu.menu(catalog), {})
                self.assertEqual(brain_menu.choose("opus", "low", catalog), Refused("unknown_model"))
            self.assertEqual(brain_menu.menu([second, alias]), {"opus": ("max",)})  # the first alias row decides
        each(self, [{"id": "opus"}, *(row("opus", bad) for bad in (None, 5, "low", {"low": 1}))], check)

    def test_subclass_row_keeps_first_place(self):
        class Text(str):
            __hash__ = str.__hash__

            def __eq__(self, other):
                raise RuntimeError("compared")

        class Row(dict):
            def get(self, *_):
                raise RuntimeError("read")

        def check(alias):
            self.assertEqual(brain_menu.choose("opus", "max", [alias, row("opus", ["max"])]), Refused("unknown_model"))
            alias = type(alias)(alias) if type(alias) is not defaultdict else defaultdict(list, alias)
            alias["efforts"] = ["low"]
            self.assertEqual(brain_menu.menu([alias, row("opus", ["max"])]), {"opus": ("low",)})
        each(self, [OrderedDict(id="opus"), defaultdict(list, id="opus"), Row(id="opus"), {"id": Text("opus")},
                    OrderedDict(id=Text("opus"))], check)

    def test_neg_proxy_of_a_row_or_id_is_no_row(self):
        """A weakref proxy says it is a dict or str (isinstance), but dict.get and str.__str__ refuse it."""
        class Text(str):
            pass
        alias, model = OrderedDict(row("opus", ["low"])), Text("opus")

        def check(bad):
            self.assertEqual(brain_menu.menu([bad]), {})
            self.assertEqual(brain_menu.choose("opus", "max", [bad, row("opus", ["max"])]), ("opus", "max"))
        each(self, [weakref.proxy(alias), {**row("opus", ["low"]), "id": weakref.proxy(model)}], check)

    def test_full_id_row_without_efforts_is_skipped(self):
        for bad in (None, 5, "low"):
            catalog = [row("claude-opus-5", bad), row("claude-opus-4-6", ["low"])]
            self.assertEqual(brain_menu.menu(catalog), {"opus": ("low",)})

    def test_each_family_lists_only_its_efforts(self):
        catalog = self.saved(ROWS)
        self.assertEqual(brain_menu.menu(catalog), OFFERED)
        self.assertEqual(list(brain_menu.menu(catalog)), list(FAMILIES))
        for family, efforts in OFFERED.items():
            for effort in efforts + (None,):
                self.assertEqual(brain_menu.choose(family, effort, catalog), (family, effort))


if __name__ == "__main__":
    unittest.main()
