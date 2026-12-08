"""JOBCARD1: the D2 job status card builder (jarvis/job_status.py)."""

import ast
import pathlib
import re
import sys
import unicodedata
import unittest
from types import SimpleNamespace

from jarvis import job_status, talk_redact
from jarvis.job_status import ELLIPSIS, FIELD_LIMIT, NOT_CLICKABLE, SECRET_LINE, Evidence, JobCard, Refused
from jarvis.job_status import build_card as _build_card
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "jarvis" / "job_status.py").read_text(encoding="utf-8")
GOOD = Evidence(test_count=12, receipt_id="0123abcd", commit="e43b032")
SECRET = "token ghp_abcdefghijklmnop1234 leaked"
ALLOWED_IMPORTS = {"re", "unicodedata", "collections.abc", "dataclasses", "typing"}
FORBIDDEN_PARTS = ("telegram", "talk_tg", "socket", "http", "urllib", "requests", "sqlite", "record", "store",
                   "os", "pathlib", "subprocess", "project_folders")


def build_card(board, evidence=None, redact=talk_redact.redact):
    """The builder with the redactor the host hands the Telegram copy."""
    return _build_card(board, evidence, redact)


def _one(value, field="next_step"):
    return build_card({field: value}).as_dict().get(field)


def _import_problems(source):
    """Imports outside the allowed set (no jarvis module: the redactor is injected) or naming a forbidden part."""
    problems = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module or ""]
        else:
            continue
        for module in modules:
            if module not in ALLOWED_IMPORTS or any(part in module.split(".") for part in FORBIDDEN_PARTS):
                problems.append(module)
    return problems


class AcceptanceTests(unittest.TestCase):
    def test_five_fields_filled(self):
        board = {"last_verified_step": "tests green", "current_blocker": "none", "next_step": "commit",
                 "latest_output": "OK (12 tests)"}
        card = build_card(board, GOOD)
        self.assertIsInstance(card, JobCard)
        self.assertEqual(card.as_dict(), {**board, "verified_what": {
            "test_count": 12, "receipt_id": "0123abcd", "commit": "e43b032"}})

    def test_empty_fields_are_absent(self):
        card = build_card({"next_step": "", "current_blocker": " \u200b\n", "latest_output": None})
        self.assertEqual(card.as_dict(), {})
        self.assertIsNone(card.verified_what)

    def test_evidence_bounds(self):
        for good in (Evidence(0, "a" * 8, "0" * 7), Evidence(3, "f" * 64, "f" * 40)):
            self.assertIs(build_card({}, good).verified_what, good)
        for bad in (Evidence(-1, "a" * 8, "0" * 7), Evidence(1, "a" * 7, "0" * 7), Evidence(1, "a" * 65, "0" * 7),
                    Evidence(1, "A" * 8, "0" * 7), Evidence(1, "g" * 8, "0" * 7), Evidence(1, "a" * 8, "0" * 6),
                    Evidence(1, "a" * 8, "0" * 41), Evidence(1, "a" * 8, "0" * 7 + "\n"),
                    Evidence(1, "a" * 8 + "\n", "0" * 7), Evidence(1.0, "a" * 8, "0" * 7)):
            with self.subTest(bad=bad):
                self.assertIsNone(build_card({}, bad).verified_what)

    def test_controls_dropped(self):
        self.assertEqual(_one("a\x00b\x1b[31m\u202ec\u200bd\r\nnext"), "ab[31mcd next")

    def test_url_and_path_marked_not_clickable(self):
        for text in ("see https://example.invalid/x", "www.example.invalid", "[x](javascript:alert(1))",
                     "C:\\dev\\x", "\\\\host\\share", "jarvis/job_status.py", "/etc/x", "~/x",
                     "tel:+905551234567", "sms:5551234", "tel\uff1a+905551234567", "..\\", "logs/"):
            with self.subTest(text=text):
                self.assertEqual(_one(text), NOT_CLICKABLE + text)
        for text in ("all green", "tests: 12 ok", "at 12:30"):
            self.assertEqual(_one(text), text)

    def test_marker_survives_truncation(self):
        text = _one("https://x.invalid/" + "a" * 400)
        self.assertTrue(text.startswith(NOT_CLICKABLE))
        self.assertEqual(len(text), FIELD_LIMIT)

    def test_secret_line_is_the_redaction_line(self):
        self.assertEqual(SECRET_LINE, talk_redact.FIXED_LINE)

    def test_secret_past_the_limit_still_caught(self):
        self.assertEqual(_one("x" * 300 + " " + SECRET), SECRET_LINE)

    def test_secret_straddling_the_cut_caught(self):
        self.assertEqual(_one("x" * 270 + " " + SECRET), SECRET_LINE)

    def test_redaction_sees_at_most_the_input_limit(self):
        seen = []

        def spy(text):
            seen.append(len(text))
            return talk_redact.redact(text)
        self.assertEqual(build_card({"next_step": "a" * 100_000}, redact=spy).as_dict()["next_step"], SECRET_LINE)
        self.assertEqual(build_card({"next_step": "\U0001f600" * 1_000_000}, redact=spy).next_step, SECRET_LINE)
        self.assertEqual(seen, [])  # over the limit: held unread
        self.assertEqual(build_card({"next_step": "a" * job_status.INPUT_LIMIT}, redact=spy).as_dict()["next_step"],
                         "a" * (FIELD_LIMIT - 1) + ELLIPSIS)
        self.assertEqual(build_card({"next_step": "a" * (job_status.INPUT_LIMIT + 1)}, redact=spy).next_step,
                         SECRET_LINE)
        self.assertEqual(max(seen), job_status.INPUT_LIMIT)

    def test_board_not_mapping_refused(self):
        each(self, ("text", ["next_step"], None, 1, object()),
             lambda board: self.assertEqual(build_card(board), Refused("board_not_mapping")))

    def test_hostile_board_refused_not_raised(self):
        class Bad(dict):
            def get(self, *args):
                raise RuntimeError("boom")
        self.assertEqual(build_card(Bad()), Refused("build_failed"))

    def test_redaction_refusal_counts_as_secret(self):
        card = build_card({"next_step": "plain"}, redact=lambda text: talk_redact.Refusal("redaction_failed"))
        self.assertEqual(card.as_dict(), {"next_step": SECRET_LINE})


class NegativeTests(unittest.TestCase):
    def test_str_instead_of_evidence(self):
        each(self, ("tests=12 receipt=0123abcd commit=e43b032", repr(GOOD), "",
                    {"test_count": 12, "receipt_id": "0123abcd", "commit": "e43b032"}, (12, "0123abcd", "e43b032")),
             lambda value: self.assertNotIn("verified_what", build_card({}, value).as_dict()))

    def test_281_chars_cut_with_ellipsis(self):
        text = _one("a" * 281)
        self.assertEqual(text, "a" * (FIELD_LIMIT - 1) + ELLIPSIS)
        self.assertEqual(len(text), FIELD_LIMIT)
        self.assertEqual(_one("a" * 280), "a" * 280)

    def test_secret_text_replaced(self):
        for field in job_status.TEXT_FIELDS:
            with self.subTest(field=field):
                self.assertEqual(_one(SECRET, field), "[gizli i\u00e7erik var; PC'de bak]")

    def test_held_text_not_shown_after_cleaning(self):
        # A break or a dropped char between secret word and value is a hold signal; cleaning must not erase it.
        for text in ("password\nhunter2", "password\r\nhunter2", "password\u2028hunter2", "password\x0chunter2",
                     "password\x0bhunter2", "password\x85hunter2", "\u015fifre\x0chunter2", "PASSWORD\nhunter2",
                     "password\ue000hunter2", "pass\ue000word: hunter2", "AKI\ue000A" + "A" * 16,
                     "\x00" * 3000 + "password\nhunter2", " " * 3000 + SECRET):
            with self.subTest(text=text):
                self.assertEqual(_one(text), SECRET_LINE)

    def test_leading_control_flood_judged_on_the_full_text(self):
        self.assertEqual(_one("\x00" * 5000 + "password\nhunter2"), SECRET_LINE)
        # Stripped pad must not hide a secret from the decision.
        for pad in (" ", "\x00", "\n", "\u200b"):
            with self.subTest(pad=pad):
                self.assertEqual(_one(pad * 4077 + "ghp_" + "Z" * 45), SECRET_LINE)

    def test_str_subclass_cannot_change_what_is_judged(self):
        class Whole(str):
            def __getitem__(self, key):
                return str.__str__(self)

            def __len__(self):
                return 0
        self.assertEqual(_one(Whole(" " * 6000 + "beyond window")), "beyond window")
        self.assertEqual(_one(Whole("x" * 5000 + SECRET)), SECRET_LINE)
        self.assertEqual(_one(Whole("a" * (job_status.INPUT_LIMIT + 1))), SECRET_LINE)

    def test_raw_capped_before_cleaning(self):
        seen = []
        original = job_status._clean
        job_status._clean = lambda text: seen.append(len(text)) or original(text)
        try:
            self.assertEqual(_one("\U0001f600" * 1_000_000), SECRET_LINE)
            self.assertEqual(len(_one("\U0001f600" * job_status.INPUT_LIMIT)), FIELD_LIMIT)
        finally:
            job_status._clean = original
        self.assertTrue(seen)
        self.assertLessEqual(max(seen), job_status.INPUT_LIMIT)

    def test_direct_card_redacted_and_marked(self):
        redact = talk_redact.redact
        self.assertEqual(JobCard(next_step=SECRET, redact=redact).as_dict()["next_step"], SECRET_LINE)
        self.assertEqual(JobCard(next_step="/etc/x", redact=redact).as_dict()["next_step"], NOT_CLICKABLE + "/etc/x")
        self.assertEqual(JobCard(verified_what=object.__new__(Evidence)).as_dict(), {})
        once = _one("see https://x.invalid")
        self.assertEqual(JobCard(next_step=once, redact=redact).as_dict()["next_step"], once)  # idempotent

    def test_link_look_alikes_marked(self):
        for text in ("tel∶+905551234567", "mailto︓a@b.example", "∖∖host∖share",
                     "﹨﹨host﹨share", "ｗｗｗ．evil．com", "evil.example.com",
                     "admin@evil.example", "1javascript:alert(1)", "_tel:+905551234567", "javascript: alert(1)",
                     "evil.example⁄login"):
            with self.subTest(text=text):
                self.assertEqual(_one(text), NOT_CLICKABLE + text)

    def test_cut_forming_a_key_shape_held(self):
        value = "x" * 258 + " AKIA" + "A" * 16 + "BC"
        self.assertEqual(_one(value), SECRET_LINE)
        self.assertEqual(build_card({"next_step": value}).next_step, SECRET_LINE)  # the builder alone holds it

    def test_join_past_the_cut_held(self):
        value = "x" * 300 + " pass\ue000word: hunter2"  # only cleaning joins it, and the cut drops it all
        self.assertEqual(build_card({"next_step": value}).next_step, SECRET_LINE)

    def test_dropped_char_splitting_a_secret_word_before_a_break_held(self):
        # CDX F1: a dropped char hides the word from redact(raw), cleaning flattens the break; the canonical
        # view (dropped chars out, breaks kept) must hold every secret word redaction knows, per splitter class.
        words = []
        for alt in talk_redact._WORD.pattern.split("|"):
            self.assertRegex(alt, r"^[a-z]+(\[_\. -\]\?[a-z]+)?$")  # a new pattern shape must extend this table
            words += [alt.replace("[_. -]?", sep) for sep in ("", " ", "_", ".", "-")]
        words = sorted(set(words)) + ["şifre", "ŞİFRE", "PASSWORD", "Api Key"]
        splitters = ("\ue000", "\U000f0000", "\ud800", "\udfff", "\u0378", "\ufffe", "\x00", "\x7f", "\x9b",
                     "\u200b", "\u2066", "\U000e0001")
        breaks = ("\n", "\r\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " ")
        for word in words:
            mid = len(word) // 2
            for s in splitters:
                for br in breaks:
                    for text in (word[:mid] + s + word[mid:] + br + "hunter2",
                                 word[0] + s + word[1:-1] + s + word[-1] + br + "hunter2",
                                 "x " + word[:mid] + s + word[mid:] + br + ": hunter2"):
                        with self.subTest(text=ascii(text)):
                            self.assertEqual(_one(text), SECRET_LINE)

    def test_tab_stays_a_same_line_separator(self):
        # Redaction treats a tab like a space; the canonical view must not make a split word stricter or looser than plain.
        self.assertEqual(_one("password\thunter2"), "password hunter2")
        # K58: a secret word split by a removed char hides the whole field, tab or not.
        self.assertEqual(_one("pass\ue000word\thunter2"), SECRET_LINE)
        self.assertEqual(_one("dep\ue000loy\tnext step"), "deploy next step")

    def test_canonical_view_drops_once_and_keeps_breaks(self):
        self.assertEqual(job_status._canon("a\ue000\x00\n\u200bb \ud800c"), "a\nb c")
        self.assertEqual(_one("a\n\x00\nb"), "a b")

    def test_non_ascii_domain_suffix_marked(self):
        # CDX F2
        for text in ("пример.рф", "see π.ελ", "x.çöm",
                     "a.中国", "a．ｒｆ"):
            with self.subTest(text=ascii(text)):
                self.assertEqual(_one(text), NOT_CLICKABLE + text)
        for text in ("v1.2", "3.14", "e.g ok", "a._b"):
            self.assertEqual(_one(text), text)

    def test_cut_creating_a_domain_marked(self):
        # CDX F3: the cut turns "example.com123" into "example.com…"; marked, within the limit, idempotent.
        for value in ("x" * 267 + " example.com123", "x" * 274 + " a.bc12345678", "x" * 275 + " wwwabc"):
            with self.subTest(value=value[-20:]):
                text = job_status._card_text(value, talk_redact.redact)  # one pass; as_dict would run a second
                self.assertTrue(text.startswith(NOT_CLICKABLE))
                self.assertEqual(len(text), FIELD_LIMIT)
                self.assertTrue(text.endswith(ELLIPSIS))
                self.assertEqual(job_status._card_text(text, talk_redact.redact), text)
                self.assertEqual(build_card({"next_step": value}).next_step, text)
        once = job_status._card_text("x" * 300, talk_redact.redact)
        self.assertEqual(job_status._card_text(once, talk_redact.redact), once)

    def test_hollow_evidence_does_not_refuse_the_card(self):
        self.assertEqual(build_card({"next_step": "ok"}, object.__new__(Evidence)).next_step, "ok")

    def test_as_dict_on_direct_card_does_not_raise(self):
        self.assertEqual(JobCard(next_step=b"x", current_blocker=1, verified_what="proof").as_dict(), {})
        self.assertEqual(JobCard(verified_what=Evidence(1, "bad", "e43b032")).as_dict(), {})


class AdversarialTests(unittest.TestCase):
    def _safe(self, text):
        if text is not None:
            self.assertLessEqual(len(text), FIELD_LIMIT)
            for ch in text:
                self.assertNotIn(unicodedata.category(ch), ("Cc", "Cf", "Cs"))

    def test_hostile_text_fields(self):
        each(self, HOSTILE_TEXT + HOSTILE_PATH_PARTS + HOSTILE_JSON, lambda value: self._safe(_one(value)))

    def test_hostile_values_in_text_fields(self):
        non_text = tuple(v for v in HOSTILE_NUMBERS if not isinstance(v, str)) + (b"bytes", ["x"], {"x": 1})
        each(self, non_text, lambda value: self.assertIsNone(_one(value)))

    def test_hostile_test_count(self):
        # Only a real non-negative int passes (10**400 is one); bool, float, str and None do not.
        def check(value):
            evidence = Evidence(value, "0123abcd", "e43b032")
            expected = evidence if type(value) is int and value >= 0 else None
            self.assertIs(build_card({}, evidence).verified_what, expected)
        each(self, HOSTILE_NUMBERS, check)

    def test_hostile_receipt_and_commit(self):
        hostile = HOSTILE_TEXT + HOSTILE_JSON + HOSTILE_PATH_PARTS + HOSTILE_NUMBERS
        each(self, hostile, lambda value: self.assertIsNone(build_card({}, Evidence(1, value, "e43b032")).verified_what))
        each(self, hostile, lambda value: self.assertIsNone(build_card({}, Evidence(1, "0123abcd", value)).verified_what))


_LINE_BREAKS = ("\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x1f", "\x85", "\u2028", "\u2029", "\n\n\r\n")


def _splits(*joins):
    """A secret word split by each join, between every letter pair of the word or once mid-word."""
    out = []
    for join in joins:
        out += ["pass" + join + "word" + join + "hunter2", "to" + join + "ken abc123", "co" + join + "okie=abc",
                join.join("secret") + " abc", "api" + join + "key=abc", "pass" + join + "word hunter2"]
    return tuple(out)


class K58Tests(unittest.TestCase):
    """K58: a secret word in the canonical view (removed chars gone, breaks as separators) hides the whole field."""

    def _hidden(self, values):
        def check(value):
            self.assertEqual(_one(value), SECRET_LINE)
            self.assertEqual(build_card({"latest_output": value}).as_dict(), {"latest_output": SECRET_LINE})
        each(self, values, check)

    def test_cdx_f1_private_use_split_hidden(self):
        self._hidden(("pass\ue000word\ue001hunter2", "pass\ue000word\ue001hunter2\nnext") + _splits("\ue000", "\U000f0000"))

    def test_line_break_split_hidden(self):
        self._hidden(_splits(*_LINE_BREAKS) + ("p\na\ns\ns\nw\no\nr\nd x", "to\r\nken\r\nabc"))

    def test_zero_width_joiner_split_hidden(self):
        self._hidden(_splits("\u200d", "\u200c", "\u200b", "\u2060", "\u200d\u200d\u200d\u200d"))

    def test_soft_hyphen_split_hidden(self):
        self._hidden(_splits("\xad", "\xad\xad"))

    def test_bidi_split_hidden(self):
        self._hidden(_splits(*(chr(c) for c in (0x200E, 0x200F, 0x061C, *range(0x202A, 0x202F), *range(0x2066, 0x206A)))))

    def test_unassigned_split_hidden(self):
        self._hidden(_splits("\u0378", "\U000e0080"))

    def test_surrogate_split_hidden(self):
        self._hidden(_splits("\ud800", "\udfff"))

    def test_combining_mark_split_hidden(self):
        self._hidden(_splits("\u20d0", "\u034f"))

    def test_separator_and_homoglyph_forms_hidden(self):
        self._hidden(("api key=abc123", "api-key=abc123", "api.key: abc123", "private_key=abc", "\uff30\uff21\uff33\uff33\uff37\uff2f\uff32\uff24=hunter2",
                      "\uff34\uff2f\uff2b\uff25\uff2e: abc"))

    def test_mixed_runs_of_removed_chars_and_breaks_hidden(self):
        self._hidden(_splits("\n\u200b\ue000\n", "\u2029\xad\u2066", "\r\n\u202e\ud800\u0378", "\x1f\ufeff\n"))

    def test_same_decision_as_the_telegram_copy_without_a_split(self):
        # Parity: no split, so the card decision is talk_redact's own decision on the same text.
        values = ("tokenizer works", "my token", "passwordhunter2", "password hunter2", "the cookie jar is full",
                  "tokenizer", "token ghp_abcdefghijklmnop1234", "password: hunter2", "deploy next step")

        def check(value):
            flagged = getattr(talk_redact.redact(value), "flagged", True) is not False
            self.assertEqual(_one(value) == SECRET_LINE, flagged)
        each(self, values, check)
        self.assertEqual(_one("tokenizer works"), "tokenizer works")

    def test_no_keyword_shows_as_before(self):
        each(self, (("a\nb", "a b"), ("deploy\nnext step", "deploy next step"), ("password\thunter2", "password hunter2"),
                    ("to\u200bmorrow\nok", "tomorrow ok")),
             lambda pair: self.assertEqual(_one(pair[0]), pair[1]))

    def test_build_card_never_raises_on_split_inputs(self):
        values = _splits(*_LINE_BREAKS, "\ue000", "\ud800", "\u200d") + HOSTILE_TEXT
        each(self, values, lambda value: self.assertIsInstance(build_card({n: value for n in job_status.TEXT_FIELDS}), JobCard))


class InjectedRedactTests(unittest.TestCase):
    """F1: the redactor is injected; an unusable one hides every non-empty text field."""

    BOARD = {"last_verified_step": "tests green", "current_blocker": "none", "next_step": "commit",
             "latest_output": "OK (12 tests)"}
    CLOSED = {**{name: SECRET_LINE for name in job_status.TEXT_FIELDS},
              "verified_what": {"test_count": 12, "receipt_id": "0123abcd", "commit": "e43b032"}}

    def test_unusable_redactor_hides_every_text_field(self):
        def boom(text):
            raise RuntimeError("redactor down")
        calls = []

        def fails_later(text):  # clean for the first field, broken for a later one: the whole card closes
            calls.append(text)
            if len(calls) > 5:
                raise ValueError("late")
            return talk_redact.redact(text)
        bad = (None, "redact", 1, object(), boom, fails_later, lambda text: None, lambda text: "text",
               lambda text: True, lambda text: False, lambda text: object(), lambda text: (text, False),
               lambda text: SimpleNamespace(flagged=0), lambda text: SimpleNamespace(flagged="no"),
               lambda text: SimpleNamespace(flagged=None), lambda text: SimpleNamespace(reason=1),
               lambda text: SimpleNamespace(text=text), lambda: None)
        for redact in bad:
            with self.subTest(redact=redact):
                calls.clear()
                card = _build_card(dict(self.BOARD), GOOD, redact)
                self.assertIsInstance(card, JobCard)
                self.assertEqual(card.as_dict(), self.CLOSED)
        self.assertEqual(_build_card(dict(self.BOARD), GOOD).as_dict(), self.CLOSED)  # redact missing

    def test_empty_fields_stay_absent_when_closed(self):
        card = _build_card({"next_step": "plain", "current_blocker": " \u200b\n", "latest_output": 7}, None, None)
        self.assertEqual(card.as_dict(), {"next_step": SECRET_LINE})

    def test_direct_card_without_redactor_closed(self):
        self.assertEqual(JobCard(next_step="plain", latest_output="ok").as_dict(),
                         {"next_step": SECRET_LINE, "latest_output": SECRET_LINE})

    def test_refusal_holds_only_its_field(self):
        def redact(text):
            return talk_redact.Refusal("redaction_failed") if "hold" in text else talk_redact.redact(text)
        card = _build_card({"next_step": "hold me", "current_blocker": "fine"}, None, redact)
        self.assertEqual(card.as_dict(), {"next_step": SECRET_LINE, "current_blocker": "fine"})

    def test_the_injected_callable_decides(self):
        # No hidden default redactor: a fake that flags only "zz" shows a real secret and hides plain text.
        def fake(text):
            return talk_redact.RedactResult(text, "zz" in text, ())
        self.assertEqual(_build_card({"next_step": SECRET}, None, fake).next_step, SECRET)
        self.assertEqual(_build_card({"next_step": "plain zz"}, None, fake).next_step, SECRET_LINE)

    def test_hold_parity_with_the_telegram_copy(self):
        # Same input, same redactor: the card holds exactly when the Telegram copy is flagged or refused.
        values = ("tokenizer works", "my token", "passwordhunter2", "password hunter2", "the cookie jar is full",
                  "token ghp_abcdefghijklmnop1234", "password: hunter2", "deploy next step", "api key=abc123",
                  "AKIA" + "A" * 16, "\u015fifre: gizli123", "secret abc", "all green", "OK (12 tests)",
                  "bearer abc.def.ghi", "see https://example.invalid/x")

        def check(value):
            telegram = talk_redact.redact(value)
            held = not isinstance(telegram, talk_redact.RedactResult) or telegram.flagged
            card = _build_card({n: value for n in job_status.TEXT_FIELDS}, None, talk_redact.redact).as_dict()
            for name in job_status.TEXT_FIELDS:
                self.assertEqual(card[name] == SECRET_LINE, held)
        each(self, values, check)


# K73: every Cc and every non-Zs whitespace, generated over the whole range (no hand list).
_REMOVED_CHARS = tuple(chr(c) for c in range(sys.maxunicode + 1) if unicodedata.category(chr(c)) == "Cc"
                       or (chr(c).isspace() and unicodedata.category(chr(c)) != "Zs"))
_REMOVED_SET = frozenset(_REMOVED_CHARS)
_KEYWORDS = talk_redact._WORDS + ("şifre",)  # the secret words main's redactor recognises


def _blind(text):
    """main's redactor, blind to any text still holding a removed char: only the card's joined view can hold."""
    if _REMOVED_SET.intersection(text):
        return talk_redact.RedactResult(text, False, ())
    return talk_redact.redact(text)


def _keyword_fake(text):
    """A redactor that flags only a whole secret word right before ':' or '='."""
    return talk_redact.RedactResult(text, re.search(r"(password|token|secret|şifre)\s*[:=]", text) is not None, ())


class K73RemovedSetTests(unittest.TestCase):
    """K73: tab, VT and every other Cc or non-Zs whitespace is removed in the canonical view."""

    F1 = tuple(form.replace("|", join) for form in ("pass|word: hunter2", "to|ken=abc123def", "sec|ret: hunter2",
                                                     "şif|re: hunter2") for join in ("\t", "\x0b"))

    def test_removed_set_is_generated(self):
        for ch in ("\t", "\x0b", "\n", "\x00", "\x7f", "\x9f", " ", " "):
            self.assertIn(ch, _REMOVED_SET)
        self.assertNotIn(" ", _REMOVED_SET)
        self.assertNotIn("　", _REMOVED_SET)

    def test_f1_tab_or_vt_inside_a_secret_word_hidden(self):
        def check(value):
            self.assertEqual(_build_card({"next_step": value}, None, _keyword_fake).as_dict(), {"next_step": SECRET_LINE})
            self.assertEqual(_build_card({"next_step": value}, None, _blind).as_dict(), {"next_step": SECRET_LINE})
            self.assertEqual(_one(value), SECRET_LINE)
        each(self, self.F1, check)

    def test_f3_parity_every_removed_char_inside_every_keyword(self):
        held, misses = 0, []
        for word in _KEYWORDS:
            for at in range(1, len(word)):
                for ch in _REMOVED_CHARS:
                    text = word[:at] + ch + word[at:] + ": hunter2"
                    telegram = talk_redact.redact(text)
                    if isinstance(telegram, talk_redact.RedactResult) and not telegram.flagged:
                        continue
                    held += 1
                    for redact in (talk_redact.redact, _blind):
                        if job_status._card_text(text, redact) != SECRET_LINE:
                            misses.append((text, redact.__name__))
        self.assertGreater(held, 1000)
        self.assertEqual(misses, [])
        for text in ("pass\tword: hunter2", "api\x1fkey: hunter2", "coo kie: hunter2", "pa\x85rola: hunter2"):
            self.assertEqual(_build_card({n: text for n in job_status.TEXT_FIELDS}, None, _blind).as_dict(),
                             {n: SECRET_LINE for n in job_status.TEXT_FIELDS})

    def test_k58_clean_turkish_text_with_tab_or_line_break_shown(self):
        pairs = (("bugün\tdeploy\nyarın test", "bugün deploy yarın test"),
                 ("Testler\tgeçti\nyarın deploy", "Testler geçti yarın deploy"),
                 ("Çalışma\tbitti\r\nöğle arası", "Çalışma bitti öğle arası"),
                 ("dep\tloy\x0bsonra", "dep loy sonra"))
        each(self, pairs, lambda pair: self.assertEqual(_one(pair[0]), pair[1]))
        each(self, pairs, lambda pair: self.assertEqual(_build_card({"next_step": pair[0]}, None, _blind).next_step, pair[1]))


class K73CutDecisionTests(unittest.TestCase):
    """F2: the final hold check runs on the cut text without the added ELLIPSIS."""

    VALUE = "x" * 269 + " tokenizer works"

    def test_f2_added_ellipsis_does_not_change_the_decision(self):
        self.assertIs(talk_redact.redact(self.VALUE).flagged, False)
        shown = "x" * 269 + " tokenizer" + ELLIPSIS
        self.assertEqual(job_status._card_text(self.VALUE, talk_redact.redact), shown)
        self.assertEqual(len(shown), FIELD_LIMIT)
        # a re-run on the shown text as input holds its ELLIPSIS form (input ELLIPSIS is text); K83: as_dict
        # does not re-run on build_card's output, so the card shows the cut text
        self.assertEqual(job_status._card_text(shown, talk_redact.redact), SECRET_LINE)
        self.assertEqual(_one(self.VALUE), shown)

    def test_input_ellipsis_is_text(self):
        for value in ("x" * 271 + "password…", "b" + "a " * 135 + "my token…", "x" * 270 + " tokenabc…"):
            with self.subTest(value=value[-12:]):
                self.assertEqual(len(value), FIELD_LIMIT)
                self.assertIsNot(talk_redact.redact(value).flagged, False)
                self.assertEqual(_one(value), SECRET_LINE)

    def test_cut_text_secret_still_held(self):
        self.assertEqual(_one("x" * 270 + " password: hunter2"), SECRET_LINE)
        self.assertEqual(_one("x" * 258 + " AKIA" + "A" * 16 + "BC"), SECRET_LINE)


_ZW = "​" * 4096


def _telegram_holds(text):
    result = talk_redact.redact(text)
    return not isinstance(result, talk_redact.RedactResult) or result.flagged is not False


class K83FullTextTests(unittest.TestCase):
    """K83 (CDX F1): the decision runs on each field's full text; a secret past 4096 chars is held."""

    def _held_like_telegram(self, value):
        self.assertLessEqual(len(value), job_status.INPUT_LIMIT)
        self.assertTrue(_telegram_holds(value))
        for name in job_status.TEXT_FIELDS:
            self.assertEqual(_one(value, name), SECRET_LINE)

    def test_cdx_f1_aws_key_split_by_zwsp_pad(self):
        self._held_like_telegram("AKIAABCDEFGHIJKLMNO" + _ZW + "P")

    def test_cdx_f1_aws_key_split_by_nul_pad(self):
        self._held_like_telegram("AKIAABCDEFGHIJKLMNO" + "\x00" * 4096 + "P")

    def test_cdx_f1_github_token_split_by_zwsp_pad(self):
        self._held_like_telegram("ghp_abcdefghijklmno" + _ZW + "pqrstuvwxyz0123456789")

    def test_cdx_f1_password_colon_past_the_pad(self):
        self._held_like_telegram("password hunter2" + _ZW + ": x")

    def test_cdx_f1_token_equals_past_the_pad(self):
        self._held_like_telegram("token hunter2" + _ZW + "=")

    def test_cdx_f1_password_equals_past_4100_chars(self):
        self._held_like_telegram("password is hunter2 " + "y" * 4100 + " =")

    def test_parity_card_hides_exactly_when_telegram_holds(self):
        from tests.test_talk_redact import (CLEAN, COUNTER_CITED, LEAK_PROBES, SHAPES, SPLIT_CLEAN, SPLIT_LEAKS,
                                            TURKISH_EMOJI_CLEAN, VIEW_C_ONLY)
        texts = ("AKIAABCDEFGHIJKLMNO" + _ZW + "P", *CLEAN, *TURKISH_EMOJI_CLEAN, *SPLIT_LEAKS, *SPLIT_CLEAN,
                 *COUNTER_CITED, *VIEW_C_ONLY, *(row[1] for row in LEAK_PROBES), *(row[1] for row in SHAPES))
        rows = [(text, _telegram_holds(text), _one(text) == SECRET_LINE) for text in texts]
        self.assertTrue(any(row[1] for row in rows) and not all(row[1] for row in rows))
        self.assertEqual([row for row in rows if row[1] != row[2]], [])

    def test_link_scan_is_bounded_on_a_full_length_field(self):
        # F2 probe: _LINK is quadratic on a long unbroken run; marking reads at most LINK_SCAN chars.
        seen, real = [], job_status._linked
        job_status._linked = lambda text: seen.append(len(text)) or real(text)
        try:
            self.assertEqual(_one("a" * job_status.INPUT_LIMIT), "a" * (FIELD_LIMIT - 1) + ELLIPSIS)
            self.assertTrue(_one("a" * 3000 + " http://x.io").startswith(NOT_CLICKABLE))  # base marked this too
        finally:
            job_status._linked = real
        self.assertLessEqual(max(seen), job_status.LINK_SCAN)


class K83AsDictTests(unittest.TestCase):
    """K83 (CDX F2, CLREV F1): as_dict shows build_card's decision; the generated ELLIPSIS is never re-checked."""

    VALUE = "x" * 269 + " tokenizer works"

    def test_attribute_and_as_dict_agree(self):
        card = build_card({name: self.VALUE for name in job_status.TEXT_FIELDS})
        shown = "x" * 269 + " tokenizer" + ELLIPSIS
        self.assertEqual(card.next_step, shown)
        self.assertEqual(card.as_dict(), {name: shown for name in job_status.TEXT_FIELDS})

    def test_replaced_field_is_checked_again(self):
        import dataclasses
        card = build_card({"next_step": self.VALUE, "latest_output": "ok"})
        changed = dataclasses.replace(card, next_step=SECRET)
        self.assertEqual(changed.as_dict(), {"next_step": SECRET_LINE, "latest_output": "ok"})
        self.assertEqual(dataclasses.replace(card, latest_output="/etc/x").as_dict()["latest_output"],
                         NOT_CLICKABLE + "/etc/x")

    def test_direct_card_with_forged_decision_is_checked(self):
        forged = JobCard(next_step=SECRET, redact=talk_redact.redact, decided=(None, None, "x", None))
        self.assertEqual(forged.as_dict(), {"next_step": SECRET_LINE})
        self.assertEqual(JobCard(next_step=SECRET, redact=talk_redact.redact, decided="odd").as_dict(),
                         {"next_step": SECRET_LINE})


class StaticTests(unittest.TestCase):
    def test_imports_only_redact_no_telegram_network_or_record(self):
        self.assertEqual(_import_problems(SOURCE), [])

    def test_redaction_module_never_named(self):
        # The running-app guard scans the module; the redactor arrives injected.
        self.assertNotIn("talk_redact", SOURCE)
        self.assertNotIn("import redact", SOURCE)

    def test_import_check_catches_offenders(self):
        for source in ("import socket", "from jarvis.talk_redact import redact, FIXED_LINE", "import jarvis.talk_tg_out",
                       "from jarvis import talk_redact", "from jarvis.telegram_client import x", "import os",
                       "from jarvis.record_writer import w", "import urllib.request",
                       "import jarvis.talk_redact as redaction", "import jarvis.talk_redact"):
            with self.subTest(source=source):
                self.assertNotEqual(_import_problems(source), [])

    def test_no_file_or_reports_access(self):
        names = {node.id for node in ast.walk(ast.parse(SOURCE)) if isinstance(node, ast.Name)}
        self.assertFalse(names & {"open", "Path", "os", "exec", "eval", "__import__"})
        for text in ("build/reports", "build\\\\reports", "def heartbeat", "project_folders"):
            self.assertNotIn(text, SOURCE)


if __name__ == "__main__":
    unittest.main()
