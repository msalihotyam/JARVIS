"""TALKREDACT2: whole-message replace when any secret marker is present."""

import ast
import functools
import pathlib
import re
import tempfile
import time
import unicodedata
import unittest
from unittest import mock

from jarvis import contracts, talk_redact
from jarvis.talk_redact import FIXED_LINE, RedactResult, Refusal, redact
from tests import adversarial

ROOT = pathlib.Path(__file__).resolve().parents[1]
TG = "7123456789:AAEfAkE0tOkEnForTestsOnly1234567890ab"

# Every probe that leaked through TALKREDACT1 masking (CDX-/CLREV-TALKREDACT1FIX*),
# with the secret fragment that must never reach Telegram.
LEAK_PROBES = (
    ("CDX1-F1a", r'{\"password\": \"hunter2 moresecret\"}', "hunter2"),
    ("CDX1-F1b", r'{\"token\":\"tok en\"}', "tok en"),
    ("CDX1-F2", "12345678:AAAAAA AAAAAA AAAAAA AAAAAA AAAAAA AAAAA", "AAAAAA"),
    ("CDX1-F3a", '{"password!": "hunter2"}', "hunter2"),
    ("CDX1-F3b", '{"password?": "hunter2"}', "hunter2"),
    ("CDX2-F1a", '{"secret": {"token": "hunter2"}}', "hunter2"),
    ("CDX2-F1b", '{"secrets": {"password": "hunter2 more"}}', "hunter2"),
    ("CDX2-F2", '{"password": "hunter2 moresecret', "hunter2"),
    ("CDX2-F3", "7123456789:" + " ".join("AAEfAkE0tOkEnForTestsOnly1234567890ab"), "A A E f"),
    ("CDX2-F4", "7123456789%3AAAEfAkE0tOkEnForTest sOnly1234567890", "sOnly"),
    ("CDX2-F5", '{"password!!!!!!!!!!!!!!!!!!": "hunter2"}', "hunter2"),
    ("CDX3-F1a", 'PASSWORD="first\nhunter2"', "hunter2"),
    ("CDX3-F1b", "PASSWORD='first\nhunter2'", "hunter2"),
    ("CDX3-F1c", 'export DB_PASSWORD="line1\nhunter2 more"\nUSER=bob', "hunter2"),
    ("CDX3-F2", '{"secret": {"a": "\\\\"}",\n"b": "hunter2"}}', "hunter2"),
    ("CDX4-F1a", 'PASSWORD = ( # :-)\n"hunter2"\n)', "hunter2"),
    ("CDX4-F1b", "token: [ # a]\nhunter2\n]", "hunter2"),
    ("CDX4-F1c", 'password: { # }\n"x": "hunter2"\n}', "hunter2"),
    ("CDX4-F2", "password = \"\"\"a\"'''b'\nhunter2\n\"\"\"", "hunter2"),
    ("CLREV3-F1a", 'SECRET="line1\nline2leak"\nnext=1', "line2leak"),
    ("CLREV3-F1b", 'API_KEY="a b\nleak3 c"', "leak3"),
    ("CLREV3-F1c", "export SECRET='l1\nleak2'\nX=1", "leak2"),
    ("CLREV4-F1a", 'password: {"a": "}\n",\n"b": "hunter2"}', "hunter2"),
    ("CLREV4-F1b", 'password: {\n"a": "x}\ny",\n"b": "hunter2"\n}', "hunter2"),
    # Check items from the same reports.
    ("CHK-list", '["password", "a b"]', "a b"),
    ("CHK-nextline", '{"password"\n: hunter2}', "hunter2"),
    ("CHK-pct3d", "password%3Dhunter2", "hunter2"),
    ("CHK-ratio", "token\u2236hunter2", "hunter2"),
    ("CHK-multi", 'password: "x"\n"y\nhunter2"\nok', "hunter2"),
    ("CHK-cookie", '{"Cookie": "sid=hunter2"}', "hunter2"),
    ("CHK-basic", '{"Authorization": "Basic aHVudGVyMg=="}', "aHVudGVyMg"),
    ("CHK-yaml", "db:\n  password: |\n    hunter2\n", "hunter2"),
    ("CHK-fwcolon", "password\uff1ahunter2", "hunter2"),
)

SHAPES = (
    ("telegram_bot_token", "bot " + TG),
    ("openai_key", "key sk-abcdefghijklmnop1234"),
    ("github_token", "ghp_abcdefghijklmnop1234 and github_pat_abcdefghijklmnopqrstuv"),
    ("jwt", "eyJhbGciOiJI.eyJzdWIiOiIx.c2ln"),
    ("pem", "-----BEGIN OPENSSH PRIVATE KEY-----"),
    ("bearer", "send Bearer abcdefghijklmnop1234"),
    ("aws_key", "id AKIAABCDEFGHIJKLMNOP"),
    ("google_api_key", "AIza" + "B" * 35),
    ("secret_word", "my sifre => hunter2"),
)

CLEAN = (
    "token budget is low",
    "the password policy changed",
    "We met in Asia last year; the cookie jar was empty.",
    "def add(a, b):\n    return a + b\n",
    "for i in range(10):\n    print(i)\n",
    "Merhaba, toplant\u0131 saat 15:30'da. Parola politikas\u0131 de\u011fi\u015fti",
    "\u015fifre nedir",
    "Passw\u00f6rter sind sicher",
)

# Turkish letters in both cases (incl. dotless i, dotted I) and emoji not right after a
# secret word must pass the mixed-script and Unicode-separator markers.
TURKISH_EMOJI_CLEAN = (
    "Привет мир, время 15:30",
    "\u00c7ok g\u00fczel bir g\u00fcn, \u015fehirde \u0131\u015f\u0131k var \U0001f600",
    "\u0130stanbul'da \u00f6\u011fle yeme\u011fi, \u00c7AR\u015eAMBA \u011e\u00d6\u015e\u00dc",
    "Parolan\u0131z\u0131 kimseyle payla\u015fmay\u0131n \U0001f44d",
    "\u015eifrenizi g\u00fcncellediniz mi? \U0001f512 Evet.",
    "Token s\u00fcresi doldu, yeniden giri\u015f yap\u0131n \u2705",
    "The password policy changed \U0001f389 \u2014 see the wiki",
    "Toplant\u0131 \u00e7ar\u015famba \u2615\ufe0f saat 10'da",
    "\u0130\u015f \u0131\u015f\u0131k \u00e7\u00f6p \u015f\u00fc\u011f\u00fc \u00d6\u00dc\u00c7\u015e\u011e\u0130 \U0001f44b\U0001f3fd",
)


class AcceptanceTests(unittest.TestCase):
    def test_clean_text_is_same_object_not_flagged(self):
        for text in CLEAN:
            with self.subTest(text=text):
                result = redact(text)
                self.assertIs(result.text, text)
                self.assertEqual((result.flagged, result.kinds), (False, ()))

    def test_turkish_prose_and_emoji_stay_clean(self):
        for text in TURKISH_EMOJI_CLEAN:
            with self.subTest(text=ascii(text)):
                result = redact(text)
                self.assertIs(result.text, text)
                self.assertIs(result.flagged, False)

    def test_every_old_leak_probe_gives_only_the_fixed_line(self):
        for name, probe, secret in LEAK_PROBES:
            with self.subTest(probe=name):
                result = redact(probe)
                self.assertIsInstance(result, RedactResult)
                self.assertTrue(result.flagged)
                self.assertEqual(result.text, FIXED_LINE)
                self.assertNotIn(secret, result.text)

    def test_each_shape_names_its_kind(self):
        for kind, text in SHAPES:
            with self.subTest(kind=kind):
                result = redact(text)
                self.assertEqual(result.text, FIXED_LINE)
                self.assertIn(kind, result.kinds)

    def test_kinds_are_sorted_and_listed_once(self):
        text = f"{TG}\n{TG.replace(':', '%3A')}\npassword=a\ntoken: b\n{TG}"
        kinds = redact(text).kinds
        self.assertEqual(kinds, tuple(sorted(set(kinds))))
        self.assertIn("telegram_bot_token", kinds)
        self.assertIn("secret_word", kinds)

    def test_contracts_detector_counts_as_marker(self):
        with mock.patch.object(talk_redact, "redact_credentials", return_value=("x", 1)):
            result = redact("plain words")
        self.assertEqual((result.text, result.kinds), (FIXED_LINE, ("credential",)))

    def test_fixed_line_itself_is_not_flagged(self):
        result = redact(FIXED_LINE)
        self.assertFalse(result.flagged)
        self.assertIs(result.text, FIXED_LINE)


class NegativeTests(unittest.TestCase):
    def test_non_str_is_refused(self):
        for value in (None, b"password=x", 12, ["token: x"]):
            with self.subTest(value=value):
                self.assertEqual(redact(value), Refusal("input_not_text"))

    def test_detector_failures_refuse_never_return_text(self):
        cases = ((RecursionError, "input_too_deep"), (ValueError, "redaction_failed"),
                 (MemoryError, "redaction_failed"))
        for error, reason in cases:
            with self.subTest(error=error.__name__):
                with mock.patch.object(talk_redact, "redact_credentials", side_effect=error):
                    result = redact("hello there")
                self.assertEqual(result, Refusal(reason))
                self.assertFalse(hasattr(result, "text"))

    def test_secret_word_without_separator_is_not_flagged(self):
        for text in ("token budget is low", "reset your password today", "secret plans\nnone",
                     "the token", "password\tpolicy"):
            with self.subTest(text=text):
                self.assertFalse(redact(text).flagged)

    def test_complement_rule_over_holds_by_design(self):
        # TALKREDACT2FIX4: after a secret word only "spaces/tabs + ASCII letter" or the
        # end is clean, so these (clean before FIX4) are now held; over-holding is accepted.
        for text in ("Token “budget” is a misleading name.",
                     "Şifre — yeni kural, token–tabanlı giriş",
                     "token.", "şifre.", "the cookie, she said"):
            with self.subTest(text=ascii(text)):
                result = redact(text)
                self.assertEqual(result.text, FIXED_LINE)
                self.assertIn("unicode_separator", result.kinds)

    def test_hidden_or_look_alike_markers_are_flagged(self):
        hidden = (
            "pass\u200bword=hunter2",
            "pass\u202eword=hunter2",
            "to\u2060ken: hunter2",
            "\uff50\uff41\uff53\uff53\uff57\uff4f\uff52\uff44=hunter2",
            "p\u0430ssw\u043erd=hunter2",
            "\u0422\u041e\u041a\u0415N: hunter2",
            "\u015e\u0130FRE: hunter2",
            "p\u0336assword=hunter2",
            "7123456789\u200b:" + TG.split(":")[1],
            "sk\u2010abcdefghijklmnop1234",
        )
        for text in hidden:
            with self.subTest(text=ascii(text)):
                self.assertEqual(redact(text).text, FIXED_LINE)

    def test_case_variants_of_look_alikes_are_flagged(self):
        # CDX-TALKREDACT2FIX F1: only one case of each look-alike was listed.
        for text in ("PASSԜORD=hunter2", "ԀՕ ТОКЕN: x",
                     "passԝord=hunter2", "հօ cօօkie: x",
                     "PASSWՕRD=x", "βearer abcdefghijklmnop1234",
                     "χ seсret=hunter2", "tοkεn=hunter2",
                     "paςςword=hunter2"):
            with self.subTest(text=ascii(text)):
                self.assertEqual(redact(text).text, FIXED_LINE)

    def test_marks_and_format_chars_of_any_script_are_dropped(self):
        # CDX-TALKREDACT2FIX F2: Mn/Mc/Me/Cf outside the old hand-picked blocks.
        for mark in ("ְ", "֑", "َ", "ٰ", "ँ", "ा", "ั",
                     "⃝", "؀", "۝", "\U000110bd", "᪰", "〪",
                     "\x00", "\x1b", "\x7f", "\x9f"):
            with self.subTest(mark=ascii(mark)):
                self.assertEqual(redact(f"pass{mark}word=hunter2").text, FIXED_LINE)

    def test_long_split_telegram_ids_are_flagged(self):
        # CDX-TALKREDACT2FIX F3: split ids longer than 16 digits.
        token = " ".join("A" * 35)
        for digits in ("1" * 17, "1" * 30, "12 34567890123456789", "1" * 16):
            with self.subTest(digits=len(digits)):
                self.assertIn("telegram_bot_token", redact(digits + ":" + token).kinds)

    def test_cdx_fix2_probes_are_flagged(self):
        # CDX-TALKREDACT2FIX2 F1 (palochka) and F2 (U+2254, U+2E2C): the exact probes.
        cases = (("credentiaӏ=x", "mixed_script"), ("CREDENTIAӀ=x", "mixed_script"),
                 ("password≔hunter2", "unicode_separator"),
                 ("pwd≔x", "unicode_separator"), ("token≔x", "unicode_separator"),
                 ("password⸬x", "unicode_separator"))
        for text, kind in cases:
            with self.subTest(text=ascii(text)):
                result = redact(text)
                self.assertEqual(result.text, FIXED_LINE)
                self.assertIn(kind, result.kinds)

    def test_mixed_script_words_are_flagged(self):
        # Class rule, not a map entry: Latin plus another script in one word holds.
        for text in ("creΔential=x", "tokeռ=x", "Ꮪecret=x", "ꓑassword=x",
                     "Ꮪecret plans", "passσword", "aж"):
            with self.subTest(text=ascii(text)):
                result = redact(text)
                self.assertEqual(result.text, FIXED_LINE)
                self.assertIn("mixed_script", result.kinds)

    def test_single_script_lookalike_word_before_separator_is_flagged(self):
        # Whole word in Lisu/Cherokee look-alikes: one script, so not mixed_script.
        lisu = "ꓑꓮꓢꓢꓪꓳꓣꓓ"
        for text in (lisu + "=hunter2", lisu + " = hunter2", lisu + " %3Dx",
                     lisu + "≔x", "ᏚᎬᏟᎡᎬᎢ: x"):
            with self.subTest(text=ascii(text)):
                result = redact(text)
                self.assertEqual(result.text, FIXED_LINE)
                self.assertIn("unicode_separator", result.kinds)

    def test_unicode_separator_after_secret_word_is_flagged(self):
        # Any non-ASCII char that is not a Latin letter right after a secret word,
        # past its identifier tail, whitespace and ASCII quotes/punctuation.
        for text in ("password≕x", "token⦂x", "secret܃x", "pwd⹀x",
                     "password \U0001f511 hunter2", "password ≔ x", "DB_PASSWORD_1≔x",
                     "passwords≔x", '"password"≔"x"', "token budget; password≔x",
                     "password ꓽ x", "password ः hunter2", "passwordःhunter2",
                     "password ⃝ x", "password ̈ x", "password؀x",
                     "şifre≔x", "PASSWORD ≔ x"):
            with self.subTest(text=ascii(text)):
                result = redact(text)
                self.assertEqual(result.text, FIXED_LINE)
                self.assertIn("unicode_separator", result.kinds)

    def test_fix3_f1_latin_tail_letter_then_separator_is_flagged(self):
        # CLREV-TALKREDACT2FIX3 F1: a non-ASCII Latin letter in the tail hid the U+2254.
        for text in ("passwordæ≔hunter2", "passwordł≔hunter2",
                     "tokenø≔x", "secretə≔x"):
            with self.subTest(text=ascii(text)):
                self.assertEqual(redact(text).text, FIXED_LINE)

    def test_review_probes_of_the_series_are_flagged(self):
        # Every CLREV/CDX probe of TALKREDACT2..FIX3 not pinned above, plus the
        # complement rule's own class: any follower but "spaces + ASCII letter" holds.
        probes = (
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl",  # CLREV-TALKREDACT2
            "password＝x", "password﹕x", "password：x",
            "passwordˑx", "passwordꓽx", "passwordःx", "password᛬x",
            "password→x", "secret܃x", "token፥x",
            "соокіе≔x", "password ≔x",
            "password　≔x", "“password”≔x", "token\U0001f511x",
            "password»x", "password«x", "password›x", "password„x",
            "passwordǃx", "password٠x", "password\nx", "passwørd≔x",
            "password؀x", "password 1", "password 'x'", "password (x)",
            "password is≔x", "token ist꞉ x",
        )
        for text in probes:
            with self.subTest(text=ascii(text)):
                self.assertEqual(redact(text).text, FIXED_LINE)

    def test_shadowed_and_far_words_are_flagged(self):
        # F2 (FIX4): "pwd" shadowed "private key"/"api key", "secret" shadowed "sifre",
        # and a 16-char skip-ahead jumped past a word stretched by marks.
        probes = (
            "pɍɨvate key:hunter2", "p\xf8\xf8vate key:hunter2",
            "pɍɨvate key\xb7hunter2", "p\xf8" + "̶" * 20 + "\xf8i key\xb7hunter2",
            "s\xf8\xf8re\xf8 hunter2", "api  key\xb7hunter2", "api\tkey\xb7hunter2",
        )
        for text in probes:
            with self.subTest(text=ascii(text)):
                self.assertEqual(redact(text).text, FIXED_LINE)

    def test_ten_megabytes_stays_linear(self):
        for text in ("a b\n" * 2_500_000, "a b\n" * 2_499_999 + "password=x"):
            with self.subTest(flagged=text.endswith("x")):
                start = time.perf_counter()
                result = redact(text)
                self.assertLess(time.perf_counter() - start, 30.0)
                self.assertIsInstance(result, RedactResult)


def _best(fn, text, runs=3):
    best = float("inf")
    for _ in range(runs):
        start = time.perf_counter()
        fn(text)
        best = min(best, time.perf_counter() - start)
    return best


def _baseline(n):
    # Same-length plain ASCII on the same machine, so the budget follows the runner's speed.
    return _best(redact, ("a b " * (n // 4 + 1))[:n])


def _slow_bounds(seconds, baseline):
    broken = []
    if seconds >= 10 * baseline + 0.05:
        broken.append("relative")
    if seconds >= 2.0:
        broken.append("absolute")
    return broken


def _quadratic(text):
    # Deliberately O(n^2): rescans every 8th prefix; the relative bound must catch it.
    return sum(text.count("a b", 0, i) for i in range(0, len(text), 8))


class PerformanceTests(unittest.TestCase):
    def test_pathological_inputs_are_fast(self):
        n = 200_000
        baseline = _baseline(n)
        units = ("token ", "1 ", "1", "12345678:" + " " * 7, "a", "eyJa.", "-", "\n",
                 "sk-", "bearer ", "\\", '"', "%3a", "password ", "1  ", "ghp_", "AKIA",
                 "\u200b", "\uff10", "{\"a\":", "password\n", "-----", "1:",
                 "eyJa", "eyj_", "xeyJa", "EYJA", "ж", "token≔", "tokentoken",
                 "tokeń", "≔ ", "password_ç", "á")
        units += ("pwd", "pwd a ", "p" + "̶" * 50)  # FIX4 per-word scan
        for unit in units:
            text = (unit * (n // len(unit) + 1))[:n]
            with self.subTest(unit=ascii(unit)):
                best = _best(redact, text)
                self.assertEqual(_slow_bounds(best, baseline), [], f"{best:.3f}s vs {baseline:.3f}s")
        for tail in ("12345678:" + " " * n, "eyJaa." + "eyJa" * (n // 4)):
            with self.subTest(tail=ascii(tail[:12])):
                best = _best(redact, tail)
                self.assertEqual(_slow_bounds(best, baseline), [], f"{best:.3f}s vs {baseline:.3f}s")

    def test_relative_bound_catches_a_quadratic_scan(self):
        n = 200_000
        baseline = _baseline(n)
        seconds = _best(_quadratic, ("a b " * (n // 4 + 1))[:n], runs=1)
        self.assertIn("relative", _slow_bounds(seconds, baseline), f"{seconds:.3f}s vs {baseline:.3f}s")

    def test_distinct_non_latin_inputs_are_fast(self):
        # CLREV-TALKREDACT2FIX4 F1: per-char unicodedata lookups made these 0.3-0.6 s.
        n = 200_000
        baseline = _baseline(n)

        def cjk(i):
            return chr(0x4E00 + i % 20992)

        texts = {
            "cjk_spaced": "".join(cjk(i) + " " for i in range(n // 2)),
            "cjk_unspaced": "".join(cjk(i) for i in range(n)),
            "cjk_500_repeated": "".join(cjk(i) for i in range(500)) * (n // 500),
            "cyrillic": "".join(chr(0x400 + i % 256) + ("" if i % 6 else " ")
                                for i in range(n))[:n],
            "mixed": "".join(("a", chr(0x430 + i % 32), cjk(i), "ж1 ", chr(0x3B1 + i % 24))[i % 5]
                             for i in range(n))[:n],
        }
        for name, text in texts.items():
            with self.subTest(input=name):
                best = _best(redact, text)
                self.assertEqual(_slow_bounds(best, baseline), [], f"{best:.3f}s vs {baseline:.3f}s")
                self.assertIsInstance(redact(text), RedactResult)
        self.assertEqual(redact(texts["cjk_spaced"]).text, texts["cjk_spaced"])

    def test_foreign_word_before_unicode_separator_still_flagged(self):
        # The _SEP_WORD prefilter must keep every word the exact check would flag.
        for text in ("密码 ≔ x", "密码：x", "пароль » = x", "ᏢᎪᏚᏚ: x", "a 密码→x",
                     "ꓑꓮꓢꓢ %3A x"):
            with self.subTest(text=ascii(text)):
                self.assertEqual(redact(text).text, FIXED_LINE)

    def test_jwt_inside_a_token_run_is_still_flagged(self):
        # The anchored start must not lose an "eyJ" that follows other token chars.
        for text in ("xeyJhbGciOi.eyJzdWIiOi.sig", "ab_-eyeyJhbGciOi.eyJzdWIiOi.sig",
                     "EYJHBGCIOI.EYJZDWIIOI.SIG", "eyjeyJhbGciOi.eyJzdWIiOi.sig"):
            with self.subTest(text=text):
                result = redact(text)
                self.assertIs(result.flagged, True)
                self.assertIn("jwt", result.kinds)
        for text in ("xeyJa.eyJzdWIiOi", "eyJ.eyJzdWIiOi.sig", "eyJhbGciOi.eyJ.sig"):
            with self.subTest(text=text):
                self.assertNotIn("jwt", redact(text).kinds)


def _talk_redact_candidates(root):
    for path in sorted((root / "jarvis").rglob("*.py")):
        relative_path = path.relative_to(root).as_posix()
        if path.name != "talk_redact.py" and relative_path not in ("jarvis/talk_tg_wire.py", "jarvis/egress_one.py"):
            yield path, relative_path


def _check_no_talk_redact_references(case, root):
    # Read inside the subTest: one unreadable file must not hide the other offenders.
    for path, relative_path in _talk_redact_candidates(root):
        with case.subTest(path=relative_path):
            case.assertNotIn("talk_redact", path.read_text(encoding="utf-8"))


def _guard_outcomes(check, root):
    """(failed paths, errored paths) of one guard run over root, as unittest records them."""
    result = unittest.TestResult()
    case = unittest.FunctionTestCase(lambda: check(case, root))
    case.run(result)
    # An error outside any subTest has no params: key it by test id so its text is not lost.
    return tuple(sorted(getattr(test, "params", {}).get("path", test.id()) for test, _ in found)
                 for found in (result.failures, result.errors))


# TALKREDACT3 canonical-view table: every chars that shows as nothing, one per class.
HIDDEN = {
    "Cf": ("​", "­", "⁠", "﻿", "‎", "؜", "᠎", "⁦",
           "￹", "\U000110bd", "\U0001d173", "\U000e0001"),
    "Cc": ("\x00", "\x01", "\x07", "\x1b", "\x1f", "\x7f", "\x9b", "\x9f"),
    "filler": ("ᅟ", "ㅤ", "ﾠ"),  # non-Zs blank letters
    "mark": ("̶", "⃝", "ः", "︀", "͏"),  # Mn / Me / Mc, non-composing
    "Co": ("", "\U000f0000"),
    "Cs": ("\ud800", "\udc80"),
    "Cn": ("͸", "￿", "\U000e0080", "\U0010fffe"),
}
# Plus every hidden middle char of the shared hostile "a?b" rows (line breaks excluded).
HIDDEN["hostile"] = tuple(sorted({t[1] for t in adversarial.HOSTILE_TEXT if len(t) == 3
                                  and t[0] == "a" and t[2] == "b" and t[1] not in "\r\x85"}))
SPLITTERS = tuple(c for chars in HIDDEN.values() for c in chars)
BREAKS = ("\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " ")
TABLE_WORDS = talk_redact._WORDS + ("şifre", "ŞİFRE", "api_key", "apikey", "PASSWORD")


def _held(text):
    result = redact(text)
    if isinstance(result, Refusal):  # callers send nothing on a refusal
        return True
    return result.flagged and result.text == FIXED_LINE and "unter2" not in result.text


# Base rule oracle: _skeleton_char and _complement as they were before TALKREDACT3
# (3a60d9f), pinned verbatim so "nothing held before is shown now" is testable.
@functools.lru_cache(maxsize=None)
def _base_skeleton_char(c):
    tr = talk_redact
    if tr._category(c) in tr._DROP:
        return "\x01"
    if not c.isalpha():
        return c
    base = "".join(x for x in unicodedata.normalize("NFKD", c)
                   if tr._category(x) not in tr._DROP).translate(tr._LOOKALIKE)
    if base.isascii() and base.isalpha():
        return base.lower()
    return "\x00" if tr._latin(c) else "\x02"


def _base_complement(text):
    tr = talk_redact
    s = tr._IGNORABLE.sub("", text).replace("İ", "i")
    s = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", s).casefold())
    if not s.isascii():
        s = s.translate({ord(c): _base_skeleton_char(c) for c in set(s) if not c.isascii()})
    size = len(s)
    for word in tr._SKELETON_WORDS:
        pos, scanned, tail = 0, -1, -1
        while match := word.search(s, pos):
            if not scanned <= match.end() <= tail:
                scanned = match.end()
                stop = tr._TAIL_STOP.search(s, scanned)
                tail = stop.start() if stop else size
            if tail < size and not tr._CLEAN_FOLLOW.match(s, tail):
                return True
            pos = match.start() + 1
    return False


def _strengthening_corpus():
    """One block per defect-class variant; yields (variant, text)."""
    visible = (":", "=", "%3a", " ", "\t", "_", "-", ".", "")
    odd = ("", "\U000f0000", "\ud800", "͸", "￿")  # Co/Cs/Cn: skeleton change
    words = TABLE_WORDS + ("şifreniz", "Parola", "pаssword", "tоken",
                           "ｐａｓｓｗｏｒｄ")
    for word in words:
        mid = len(word) // 2
        for x in SPLITTERS + odd:
            yield "split", word[:mid] + x + word[mid:] + "hunter2"
            yield "split_spaced", word[:mid] + x + word[mid:] + " hunter2"
            yield "tail", word + x + "hunter2"
            yield "tail_prose", "the " + word + x + " Hunter2 ok"
            yield "ordering", "hunter2" + x + word
            yield "truncation", word[:mid] + x
            yield "raw", x
        for sep in visible + BREAKS:
            for cased in (word, word.upper(), word.title()):
                yield "separator_case", cased + sep + "hunter2"
            yield "ordering_twice", word + sep + word + sep + "hunter2"
            yield "truncation_end", "my " + word + sep
    yield "empty", ""


class CanonicalViewTableTests(unittest.TestCase):
    """TALKREDACT3: a keyword split or glued by hidden chars is held whole."""

    def test_strengthening_only_base_holds_still_hold(self):
        # Acceptance 3: every text the base rule held is still held (old held => new held).
        corpus = list(_strengthening_corpus())
        with mock.patch.object(talk_redact, "_complement", _base_complement):
            base_held = {text for _, text in corpus if _held(text)}
        new_held = {text for _, text in corpus if _held(text)}
        shown = sorted({(variant, ascii(text)[:80]) for variant, text in corpus
                        if text in base_held and text not in new_held})
        self.assertEqual(shown, [])
        variants = {variant for variant, text in corpus if text in base_held}
        self.assertGreaterEqual(len(variants), 8, variants)  # the oracle holds in each block
        self.assertGreater(len(new_held), len(base_held))  # oracle is not the new rule

    def _leaks(self, texts):
        return [ascii(t) for t in texts if not _held(t)]

    def test_split_keyword_hidden_separator_every_pair(self):
        def check(word):
            mid = len(word) // 2
            self.assertEqual(self._leaks(
                word[:mid] + x + word[mid:] + y + "hunter2" for x in SPLITTERS for y in SPLITTERS), [])
        adversarial.each(self, TABLE_WORDS, check)

    def test_jobcard1r_example_rows(self):
        for text in ("pa​ssword­hunter2", "password\nhunter2", "şi​fre­hunter2",
                     "api⁠ key​hunter2", "to​ken­hunter2", "passwordhunter2",
                     "pass\x1fword\x9bhunter2", "pass؀word​hunter2"):
            with self.subTest(text=ascii(text)):
                self.assertTrue(_held(text))

    def test_glued_split_and_prose_shapes_hold(self):
        def check(word):
            mid = len(word) // 2
            split = [word[:mid] + x + word[mid:] for x in SPLITTERS]
            self.assertEqual(self._leaks(word + x + "hunter2" for x in SPLITTERS), [])
            self.assertEqual(self._leaks(s + " hunter2" for s in split), [])
            self.assertEqual(self._leaks("the " + s + "­hunter2 ok" for s in split), [])
            self.assertEqual(self._leaks(s + "​Hunter2 more" for s in split), [])
        adversarial.each(self, TABLE_WORDS, check)

    def test_line_breaks_are_separators(self):
        def check(word):
            mid = len(word) // 2
            self.assertEqual(self._leaks(word + b + "hunter2" for b in BREAKS), [])
            self.assertEqual(self._leaks(
                word[:mid] + x + word[mid:] + b + "hunter2" for x in SPLITTERS for b in BREAKS), [])
        adversarial.each(self, TABLE_WORDS, check)

    def test_hostile_text_around_keyword_never_raises(self):
        def check(value):
            for text in (value, "password" + value + "hunter2", value + "​token=" + value):
                self.assertIsInstance(redact(text), (RedactResult, Refusal))
        adversarial.each(self, adversarial.HOSTILE_TEXT, check)

    def test_visible_prose_without_hidden_chars_stays_clean(self):
        for text in ("the password policy changed", "token budget is low", "password\tpolicy",
                     "Şifrenizi güncellediniz mi? \U0001f512 Evet.",
                     "Toplantı çarşamba ☕️ saat 10'da"):
            with self.subTest(text=ascii(text)):
                result = redact(text)
                self.assertFalse(result.flagged)
                self.assertIs(result.text, text)


class StaticTests(unittest.TestCase):
    def test_imports_are_pure(self):
        tree = ast.parse((ROOT / "jarvis" / "talk_redact.py").read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module)
        self.assertLessEqual(names, {"dataclasses", "functools", "re", "unicodedata", "jarvis.contracts"})

    def test_refusal_reasons_are_ascii(self):
        for reason in ("input_not_text", "input_too_deep", "redaction_failed"):
            self.assertTrue(reason.isascii())
        source = (ROOT / "jarvis" / "talk_redact.py").read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Refusal":
                self.assertTrue(node.args[0].value.isascii())

    def test_running_app_does_not_import_module(self):
        _check_no_talk_redact_references(self, ROOT)

    def test_speech_modules_stay_under_the_guard(self):
        # SPEAKNORM1: the speech path is scanned, not exempted; the exemption list stays three names
        # (EGRESSONE1: jarvis/egress_one.py is the K201 shared egress filter).
        scanned = {relative for _, relative in _talk_redact_candidates(ROOT)}
        self.assertLessEqual({"jarvis/talk_tts.py", "jarvis/talk_tts_norm.py"}, scanned)
        every = {p.relative_to(ROOT).as_posix() for p in (ROOT / "jarvis").rglob("*.py")}
        self.assertEqual(every - scanned, {"jarvis/talk_redact.py", "jarvis/talk_tg_wire.py", "jarvis/egress_one.py"})

    def test_talk_tg_wire_exemption_matches_exact_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            nested_path = "jarvis/sub/talk_tg_wire.py"
            for relative_path in ("jarvis/talk_tg_wire.py", nested_path):
                path = root / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("from jarvis import talk_redact\n", encoding="utf-8")
            self.assertEqual(_guard_outcomes(_check_no_talk_redact_references, root), ([nested_path], []))

    def test_unreadable_file_does_not_hide_other_offenders(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            offenders = ["jarvis/a_uses.py", "jarvis/z_uses.py"]
            for relative_path in offenders:
                path = root / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("from jarvis import talk_redact\n", encoding="utf-8")
            (root / "jarvis" / "m_bytes.py").write_bytes(b"\xff\xfe talk_redact")  # not UTF-8
            (root / "jarvis" / "n_folder.py").mkdir()  # rglob matches it, read_text raises
            self.assertEqual(_guard_outcomes(_check_no_talk_redact_references, root),
                             (offenders, ["jarvis/m_bytes.py", "jarvis/n_folder.py"]))


# TALKREDACT5: keywords split by Cc/Cf/Zl/Zp chars (K73 list, PS/FIX/FIX2/FIX3 reports).
SPLIT_LEAKS = (
    "pass\tword: hunter2", "to\tken=abc123def", "sec\tret: hunter2", "\u015fif\tre: hunter2",
    "\u015fif\tre: x", "pass\x0bword: hunter2", "pass\x0cword: x", "pass\rword: x",
    "pass\x85word: hunter2", "pass\u2028word: hunter2", "pass\u2029word: x",
    "pass\nword: hunter2", "ap\ni  key: hunter2", "ap\n\u200bi key: hunter2",
    "api\u2013\nkey: hunter2", "api\u2011k\ney: hunter2", "private\u2013\nkey: hunter2",
    "access\u2010\nkey: hunter2", "p\u0345ass\tword: hunter2",
    "ap\u0345key\u200bhunter2 text\nmore", "cook\u0345e\u200bhunter2 text\nmore",
    "pr\u0345vate key\u200bhunter2 text\nmore", "s\u0345fre\u200bhunter2 text\nmore",
    "author\u0345zation\u200bhunter2 text\nmore", "credent\u0345al\u200bhunter2 text\nmore",
    "api\n \u200b key: hunter2", "api\n-\u200b.key: hunter2", "private\n \u200b key: hunter2",
    "access\n \u200b key: hunter2", "\u03c2\tecret: hunter2", "\u1fb3\tpi key: hunter2",
    "ap\u0345\nkey: hunter2", "AP\u0345\nKEY: hunter2", "ap\u0345 \nkey: hunter2",
    "ap\u0345\x0bkey: hunter2", "cook\u0345\ne: hunter2", "cook\n\u0345e: hunter2",
    "s\u0345\nfre: hunter2", "s\u0345f\nre: hunter2", "pr\u0345\nvate key: hunter2",
    "credent\u0345\x85al: hunter2", "credent\u0345\nal: hunter2", "author\u0345\nzation: x",
    # CDX-TALKREDACT4FIX3 F1.
    "ap\ni \u200b key: hunter2", "pri\nvate \u200b key: hunter2", "api \u200b ke\ny: hunter2",
    "ap\ni \xad key: hunter2",
)

SPLIT_CLEAN = (
    "Yeni \u015fifre belirleyin.\nDevam edin.",
    "\u015fifre nedir\nTamam",
    "s\xe9cret santa\nplans",
    "Merhaba\tD\xfcnya\n\xa0\U0001f600 nas\u0131ls\u0131n?",
    "api \u200b key",
)

# >= 40 keyword-free lines: tabs, newlines, NBSP, emoji, Turkish letters.
KEYWORD_FREE = "\n".join((
    "Merhaba\tD\xfcnya", "G\xfcnayd\u0131n \U0001f600", "\u00c7ar\u015famba\xa0g\xfcn\xfc toplant\u0131 var",
    "\u0130stanbul\tAnkara\t\u0130zmir", "\u015eeker\xa0\u00e7ay \u2615", "\u00d6\u011fle yeme\u011fi saat 12:30",
    "Hava bug\xfcn g\xfczel \u2600\ufe0f", "Kitap okudum.\tSonra uyudum.", "\u0131\u015f\u0131k \u00e7\xf6p \u015f\xfc\u011f\xfc",
    "Market listesi:\tsu, ekmek, peynir", "Toplant\u0131\xa0ertelendi \U0001f44d", "Yar\u0131n g\xf6r\xfc\u015f\xfcr\xfcz",
    "The weather is nice today", "Lunch at noon\twith the team", "See you tomorrow \U0001f44b",
    "Plans for the weekend:\thiking", "Coffee\xa0break at three", "The meeting moved to Friday",
    "Bah\xe7ede \xe7i\xe7ekler a\xe7t\u0131 \U0001f33c", "Ak\u015fam yeme\u011fi haz\u0131r", "Otob\xfcs ge\xe7 kald\u0131",
    "\u00dc\xe7 elma, iki armut", "Saat\xa010:45\tbulu\u015fal\u0131m", "K\u0131\u015f geldi \u2744\ufe0f",
    "Numbers: 1\t2\t3\t4", "Tabs\tand\tmore\ttabs", "NBSP\xa0between\xa0words",
    "Emoji row \U0001f389\U0001f388\U0001f381", "Pazartesi i\u015f ba\u015f\u0131", "Cuma g\xfcn\xfc izin",
    "Okul\tservis\tsaat 7", "Spor salonu kapal\u0131", "Yolda trafik var \U0001f697",
    "Read the report later", "Call mom on Sunday", "Water the plants\t\U0001f331",
    "\u015eehir merkezi kalabal\u0131k", "Deniz kenar\u0131nda y\xfcr\xfcy\xfc\u015f", "Ya\u011fmur ya\u011f\u0131yor \u2614",
    "Final line ✅", "",
))


class TwoViewsTests(unittest.TestCase):
    def test_split_keyword_leaks_are_held(self):
        def check(text):
            result = redact(text)
            self.assertIsInstance(result, RedactResult)
            self.assertTrue(result.flagged)
            self.assertEqual(result.text, FIXED_LINE)
            self.assertNotIn("hunter2", result.text)
        adversarial.each(self, SPLIT_LEAKS, check)

    def test_cdx_fix_f4_cc_and_zwsp_split(self):
        # View B fuses "key" with "hunter2" at text end; view C (Cc only deleted) holds it.
        self.assertTrue(redact("api \x03 key\u200bhunter2").flagged)

    def test_clean_texts_are_the_same_object(self):
        def check(text):
            self.assertEqual(talk_redact._kinds(text), ())  # main is clean on it too
            result = redact(text)
            self.assertFalse(result.flagged)
            self.assertIs(result.text, text)
        adversarial.each(self, SPLIT_CLEAN, check)

    def test_keyword_free_corpus_is_byte_identical(self):
        self.assertGreaterEqual(KEYWORD_FREE.count("\n"), 40)
        for text in (KEYWORD_FREE, *KEYWORD_FREE.split("\n")):
            with self.subTest(text=ascii(text)[:60]):
                self.assertEqual(talk_redact._kinds(text), ())
                result = redact(text)
                self.assertEqual(result, RedactResult(text, False, ()))
                self.assertIs(result.text, text)

    def test_known_cost_pass_newline_word_is_held(self):
        # K76 b: a line ending in "pass" followed by one starting with "word" is held.
        text = "Result: pass\nword count: 3"
        self.assertEqual(talk_redact._kinds(text), ())
        self.assertTrue(redact(text).flagged)
        # TALKREDACT5-PSFIX: view A now reads "pass\nword" as the keyword itself.
        self.assertTrue(talk_redact._kinds("pass\nword."))
        self.assertTrue(redact("pass\nword.").flagged)

    def test_verdict_is_monotonic_over_generated_set(self):
        import random
        rng = random.Random(5)
        pieces = ("pass", "word", "api", "key", "token", "\u015fif", "re", "sec", "ret", ": ", "=",
                  "hunter2", " ", "\t", "\n", "\x0b", "\x85", "\u2028", "\u200b", "\xad", "\xa0",
                  "\u0345", "-", "{", "\"", "a", "\u0131", "\U0001f600", "Bearer ", "sk-", "0123456789")
        for _ in range(3000):
            text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 12)))
            main_kinds = talk_redact._kinds(text)
            result = redact(text)
            with self.subTest(text=ascii(text)):
                self.assertIsInstance(result, RedactResult)
                if main_kinds:
                    self.assertEqual(result, RedactResult(FIXED_LINE, True, main_kinds))
                elif not result.flagged:
                    self.assertIs(result.text, text)


class ViewBNeverOutTests(unittest.TestCase):
    def test_view_b_is_never_the_output(self):
        seen = []

        def spy(text):
            joined = real(text)
            seen.append(joined)
            return joined
        real = talk_redact._joined
        with mock.patch.object(talk_redact, "_joined", spy):
            for text in SPLIT_LEAKS + SPLIT_CLEAN + ("pass\nword", "plain text"):
                with self.subTest(text=ascii(text)):
                    seen.clear()
                    result = redact(text)
                    self.assertIn(result.text, (FIXED_LINE, text))
                    if not result.flagged:
                        self.assertIs(result.text, text)
                    for joined in seen:
                        if joined != text:
                            self.assertNotEqual(result.text, joined)

    def test_view_b_runs_only_when_view_a_is_clean(self):
        with mock.patch.object(talk_redact, "_joined", side_effect=AssertionError) as joined:
            self.assertTrue(redact("password: hunter2").flagged)
        joined.assert_not_called()

    def test_any_unicode_str_returns_result_or_refusal(self):
        def check(value):
            result = redact(value)
            self.assertIsInstance(result, (RedactResult, Refusal))
            if isinstance(result, RedactResult):
                self.assertIn(result.text, (FIXED_LINE, value))
        adversarial.each(self, adversarial.HOSTILE_TEXT + tuple(chr(c) for c in range(0, 0x3000, 97)), check)
        self.assertEqual(redact(b"pass\tword: x"), Refusal("input_not_text"))

    def test_concurrent_callers_get_the_serial_verdicts(self):
        # CK10: the shared category cache is reached from many threads at once.
        from concurrent.futures import ThreadPoolExecutor
        texts = (SPLIT_LEAKS + SPLIT_CLEAN) * 8
        serial = [redact(text) for text in texts]
        talk_redact._category.cache_clear()
        with ThreadPoolExecutor(max_workers=8) as pool:
            parallel = list(pool.map(redact, texts))
        self.assertEqual(parallel, serial)

    def test_importers_guard_unchanged(self):
        _check_no_talk_redact_references(self, ROOT)

    def test_telegram_nowhere_guard_unchanged(self):
        from tests.test_telegram_client import _check_no_telegram_client_references
        _check_no_telegram_client_references(self, ROOT)


# TALKREDACT5-PSFIX: a keyword split by a whitespace control, Zl or Zp with the same kind
# of char before the value; views B/C fuse "password1234". Each split form beside its twin.
SPLIT_TWINS = (
    ("pass\tword\t1234", "password\t1234"),
    ("pass\tword\t1234 is the pin", "password\t1234 is the pin"),
    ("pass\nword\n1234\nnext line", "password\n1234\nnext line"),
    ("pass word 1234", "password 1234"),
    ("to\tken\t123abc", "token\t123abc"),
    ("api k\ney\n9f8e7d6c", "api key\n9f8e7d6c"),
    ("pass\r\nword\r\n1234", "password\r\n1234"),
    ("PASS\x0bWORD\x0b1234", "PASSWORD\x0b1234"),
    ("pass\x0cword\x0c1234", "password\x0c1234"),
    ("pass\rword\r1234", "password\r1234"),
    ("pass\x1fword\x1f1234", "password\x1f1234"),
    ("pass\x85word\x851234", "password\x851234"),
    ("pass word 1234", "password 1234"),
    ("pass\tword\n1234", "password\n1234"),
    ("şif\tre\t1234", "şifre\t1234"),
    ("pa\nrola\n1234", "parola\n1234"),
    ("private\nkey\n1234", "private key\n1234"),
    ("acc\x1eess key\x1e1234", "access key\x1e1234"),
    ("api \n key\n1234", "api key\n1234"),
    ("private \t\n key\t1234", "private key\t1234"),
    ("bea\trer\tabcdefghijklmnop1234", "bearer\tabcdefghijklmnop1234"),
    ("Bea\trer\tabcdefgh12", "Bearer\tabcdefgh12"),
)


class SplitTwinTests(unittest.TestCase):
    def test_split_forms_and_their_twins_are_held(self):
        def check(text):
            result = redact(text)
            self.assertTrue(result.flagged)
            self.assertEqual(result.text, FIXED_LINE)
        adversarial.each(self, tuple(text for pair in SPLIT_TWINS for text in pair), check)

    def test_split_form_is_held_whenever_its_twin_is(self):
        seps = ("\t", "\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x1f", "\x85",
                " ", " ", "\r\n", "\t\n")
        words = ("password", "token", "secret", "api key", "parola", "şifre", "private key")
        values = ("1234", "9f8e7d6c", "hunter2", "123abc", "1234 is the pin", "1234\nnext")
        for word in words:
            for i in range(1, len(word)):
                for sep in seps:
                    for value in values:
                        twin = word + sep + value
                        split = word[:i] + sep + word[i:] + sep + value
                        if redact(twin).flagged:
                            with self.subTest(split=ascii(split)):
                                self.assertTrue(redact(split).flagged)

    def test_letter_value_after_tab_stays_clean_like_its_twin(self):
        # By design (_CLEAN_FOLLOW): "password\thunter2" reads as prose; its split form is
        # held by the split counter (TALKREDACT5D: no value check, ORCH F1 "--pass\tword\thunter2").
        self.assertEqual(redact("pass\tword\thunter2"), RedactResult(FIXED_LINE, True, ("split_keyword",)))
        text = "password\thunter2"
        result = redact(text)
        self.assertFalse(result.flagged)
        self.assertIs(result.text, text)


# TALKREDACT5C: a Cc/Zl/Zp split plus a Cf char that view B fuses with the secret.
VIEW_C_ONLY = ("api \x03 key​hunter2", "ap\ni key​hunter2", "ap\x85i key\xadhunter2",
               "to ken​hunter2", "pass word⁠hunter2")


class ThreeViewsTests(unittest.TestCase):
    def _views(self, text):
        return (talk_redact._kinds(text), talk_redact._kinds(talk_redact._joined(text)),
                talk_redact._kinds(talk_redact._cc_only(text)))

    def test_view_a_only_case(self):
        text = "password\nhunter2"
        a, b, c = self._views(text)
        self.assertTrue(a)
        self.assertEqual((b, c), ((), ()))
        self.assertEqual(redact(text), RedactResult(FIXED_LINE, True, a))

    def test_view_b_only_case(self):
        text = "-​\xadBearer ͅ"
        a, b, c = self._views(text)
        self.assertTrue(b)
        self.assertEqual((a, c), ((), ()))
        self.assertEqual(redact(text), RedactResult(FIXED_LINE, True, b))

    def test_view_c_only_cases(self):
        def check(text):
            a, b, c = self._views(text)
            self.assertTrue(c)
            self.assertEqual((a, b), ((), ()))
            self.assertEqual(redact(text), RedactResult(FIXED_LINE, True, c))
        adversarial.each(self, VIEW_C_ONLY[:1], check)

    def test_view_c_cases_with_a_whitespace_split_are_now_held_by_view_a(self):
        # TALKREDACT5-PSFIX: view A reads a keyword split by \n, NEL, Zl or Zp.
        def check(text):
            a, b, _ = self._views(text)
            self.assertTrue(a)
            self.assertEqual(b, ())
            self.assertEqual(redact(text), RedactResult(FIXED_LINE, True, a))
        adversarial.each(self, VIEW_C_ONLY[1:], check)

    def test_view_c_is_never_the_output(self):
        seen = []

        def spy(text):
            cc_only = real(text)
            seen.append(cc_only)
            return cc_only
        real = talk_redact._cc_only
        with mock.patch.object(talk_redact, "_cc_only", spy):
            for text in VIEW_C_ONLY + SPLIT_LEAKS + SPLIT_CLEAN + ("pass\nword", "plain text"):
                with self.subTest(text=ascii(text)):
                    seen.clear()
                    result = redact(text)
                    self.assertIn(result.text, (FIXED_LINE, text))
                    if not result.flagged:
                        self.assertIs(result.text, text)
                    for cc_only in seen:
                        if cc_only != text:
                            self.assertNotEqual(result.text, cc_only)

    def test_view_c_runs_only_when_views_a_and_b_are_clean(self):
        with mock.patch.object(talk_redact, "_cc_only", side_effect=AssertionError) as cc_only:
            for text in ("password: hunter2", "pass\tword: hunter2", "plain text"):
                with self.subTest(text=ascii(text)):
                    self.assertIsInstance(redact(text), RedactResult)
        cc_only.assert_not_called()

    def test_keyword_free_corpus_stays_byte_identical_through_view_c(self):
        # ORCH-TALKREDACT5C-PS F1: view C runs only with a Cc/Zl/Zp and a Cf char, so add a ZWSP after each space.
        calls = []
        real = talk_redact._cc_only

        def spy(text):
            calls.append(text)
            return real(text)
        lines = KEYWORD_FREE.split("\n")
        texts = (KEYWORD_FREE, KEYWORD_FREE.replace(" ", " ​"),
                 *lines, *(line.replace(" ", " ​") for line in lines))
        with mock.patch.object(talk_redact, "_cc_only", spy):
            for text in texts:
                with self.subTest(text=ascii(text)[:60]):
                    calls.clear()
                    result = redact(text)
                    self.assertEqual(result, RedactResult(text, False, ()))
                    self.assertIs(result.text, text)
                    if "​" in text and any(c in text for c in "\t\n"):
                        self.assertEqual(calls, [text])  # view C really ran and stayed clean

    def test_verdict_is_monotonic_across_the_three_views(self):
        # ORCH-TALKREDACT5C-PS F1: view C only adds holds; A and B verdicts are never changed or undone.
        import random
        rng = random.Random(7)
        pieces = ("pass", "word", "api", "key", "to", "ken", "şif", "re", "private", "access", ": ",
                  "hunter2", " ", "\t", "\n", "\x03", "\x85", " ", "​", "\xad", "⁠",
                  "﻿", "\xa0", "ͅ", "-", "_", "a", "ı", "\U0001f600")
        for _ in range(3000):
            text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 12)))
            a, b, c = self._views(text)
            result = redact(text)
            with self.subTest(text=ascii(text)):
                if a or b:
                    self.assertEqual(result, RedactResult(FIXED_LINE, True, a or b))
                elif c:
                    self.assertEqual(result, RedactResult(FIXED_LINE, True, c))
                elif talk_redact._split_counter(text, talk_redact._joined(text)):  # TALKREDACT5D
                    self.assertEqual(result, RedactResult(FIXED_LINE, True, ("split_keyword",)))
                else:
                    self.assertEqual(result, RedactResult(text, False, ()))
                    self.assertIs(result.text, text)


# TALKREDACT5D: the split counter. CLREV-TALKREDACT5-PS F1 and CDX-TALKREDACT5-PSFIX F1/F2.
COUNTER_CITED = (
    "pass\tword\t1234", "pass\nword\n1234\nnext line", "to\tken\t123abc", "api k\ney\n9f8e7d6c",
    "--pass\tword\thunter2", "--to\tken\tabcdef", "curl --api-k\tey\tdeadbeef", "--b\nearer\n1234",
    "client-\tsecret\thunter2", "access-\ttoken\thunter2", "auth-\ttoken\thunter2",
    "refresh-\ttoken\thunter2", "session-\tcookie\thunter2", "api-\tsecret\thunter2",
    "--client-\tsecret\thunter2", "--access-\ttoken\thunter2", "--auth-\ttoken\thunter2",
    "--refresh-\ttoken\thunter2", "--session-\tcookie\thunter2", "--api-\tsecret\thunter2",
)
COUNTER_SEPS = ("\t", "\n", "\x0b", "\x85", " ", "​")
# TALKREDACT5DFIX2: CDX-TALKREDACT5DFIX F1 (access key id) and F2 (secret key).
COUNTER_ACCESS_KEY_ID = ("--access_key_i\td\thunter2", "--accesskeyi\td\thunter2",
                         "--access_key_\tid\thunter2", "--secret_access_key_i\td\thunter2")
COUNTER_SECRET_KEY = ("--secret_k\tey\thunter2",)


def _flat_scan_keywords(pattern):
    # Expands one flat-scan alternation into its keywords, a space for each separator slot;
    # anything else in the pattern (a new regex feature) is yielded raw and fails the caller.
    for alt in pattern.split("|"):
        alt = re.sub(r"\[_[^\]]*\]\?", " ", alt)
        opt = re.fullmatch(r"(.*)\(\?:([^()]*)\)\?", alt)
        yield from ((opt[1], opt[1] + opt[2]) if opt else (alt,))


# (source pattern, the separator-slot forms it allows, the prefix it needs)
FLAT_SCAN_SOURCES = (
    (contracts._CREDENTIAL_LABEL, ("_", "-", " ", ""), ""),
    (contracts._CLI_CREDENTIAL_FLAG, ("_", "-", ""), "--"),
    (talk_redact._WORD.pattern, ("_", ".", " ", "-", ""), ""),
)


def _counter_keywords():
    # Every plain-scan keyword; a two-word one in each form its [_. -]? slot allows.
    for word in talk_redact._WORDS:
        if " " in word:
            head, tail = word.split(" ")
            yield from (head + slot + tail for slot in ("_", ".", " ", "-", ""))
        else:
            yield word


class SplitCounterTests(unittest.TestCase):
    def test_cited_review_inputs_are_held(self):
        def check(text):
            result = redact(text)
            self.assertIsInstance(result, RedactResult)
            self.assertTrue(result.flagged)
            self.assertEqual(result.text, FIXED_LINE)
        adversarial.each(self, COUNTER_CITED, check)

    def test_generated_table_every_keyword_position_and_separator_is_held(self):
        for word in _counter_keywords():
            for i in range(1, len(word)):
                for sep in COUNTER_SEPS:
                    for gap in ("", sep, sep + " "):
                        text = word[:i] + sep + word[i:] + gap + "1234"
                        with self.subTest(text=ascii(text)):
                            result = redact(text)
                            self.assertTrue(result.flagged)
                            self.assertEqual(result.text, FIXED_LINE)

    def test_clean_turkish_examples_keep_main_verdict(self):
        for text in ("Yeni şifre belirleyin.\nDevam edin.", "şifre nedir\nTamam"):
            with self.subTest(text=ascii(text)):
                self.assertEqual(talk_redact._kinds(text), ())
                result = redact(text)
                self.assertEqual(result, RedactResult(text, False, ()))
                self.assertIs(result.text, text)

    def test_counter_does_not_fire_on_clean_texts(self):
        texts = ("Yeni şifre belirleyin.\nDevam edin.", "şifre nedir\nTamam",
                 *SPLIT_CLEAN, KEYWORD_FREE, *KEYWORD_FREE.split("\n"))
        for text in texts:
            with self.subTest(text=ascii(text)[:60]):
                self.assertFalse(talk_redact._split_counter(text, talk_redact._joined(text)))

    def test_keyword_free_corpus_stays_byte_identical(self):
        for text in (KEYWORD_FREE, *KEYWORD_FREE.split("\n")):
            with self.subTest(text=ascii(text)[:60]):
                result = redact(text)
                self.assertEqual(result, RedactResult(text, False, ()))
                self.assertIs(result.text, text)

    def test_known_cost_pass_newline_word_is_held(self):
        # K76 b: "pass" ending a line and "word" starting the next is held.
        for text in ("Result: pass\nword count: 3", "the test will pass\nword of the day"):
            with self.subTest(text=ascii(text)):
                self.assertTrue(redact(text).flagged)
        self.assertTrue(talk_redact._split_counter("the test will pass\nword of the day",
                                                   "the test will password of the day"))

    def test_counter_counts_occurrences_not_presence(self):
        # A keyword already in view A does not mask a second one fused in view B.
        text = "password ok\tpass\tword\thunter2"
        self.assertTrue(talk_redact._split_counter(text, talk_redact._joined(text)))
        self.assertEqual(redact(text), RedactResult(FIXED_LINE, True, ("split_keyword",)))

    def test_split_access_key_id_is_held(self):
        for text in COUNTER_ACCESS_KEY_ID:
            with self.subTest(text=ascii(text)):
                self.assertEqual(redact(text), RedactResult(FIXED_LINE, True, ("split_keyword",)))
        self.assertTrue(redact("--access_key_id\thunter2").flagged)

    def test_split_secret_key_is_held(self):
        for text in COUNTER_SECRET_KEY:
            with self.subTest(text=ascii(text)):
                self.assertEqual(redact(text), RedactResult(FIXED_LINE, True, ("split_keyword",)))

    def test_flat_scan_parity_every_keyword_split_at_every_position_is_held(self):
        # ORCH-TALKREDACT5DFIX2 F3: every keyword and compound the flat scan holds, in each
        # separator form its pattern allows (and upper case), TAB-split at every inner position.
        seen = set()
        for pattern, slots, prefix in FLAT_SCAN_SOURCES:
            for keyword in _flat_scan_keywords(pattern):
                self.assertRegex(keyword, r"\A[a-z]+(?: [a-z]+)*\Z")
                seen.add(keyword)
                for slot in slots:
                    for word in {keyword.replace(" ", slot), keyword.replace(" ", slot).upper()}:
                        for i in range(1, len(word)):
                            text = prefix + word[:i] + "\t" + word[i:] + "\thunter2"
                            with self.subTest(text=ascii(text)):
                                result = redact(text)
                                self.assertTrue(result.flagged)
                                self.assertEqual(result.text, FIXED_LINE)
        # The expansion really reached the compounds (a parse slip would empty the table).
        self.assertLessEqual({"secret access key id", "access key id", "session cookie",
                              "bearer", "sifre", "credential"}, seen)

    def test_counter_failure_fails_closed(self):
        with mock.patch.object(talk_redact, "_split_counter", side_effect=ValueError):
            self.assertEqual(redact("pass\tword\thunter2"), Refusal("redaction_failed"))

    # TALKREDACT5DFIX (CLREV-TALKREDACT5D F1): the counter folds like the plain scan;
    # each group pins one folding step (plain .lower() releases every one of them).
    FOLDED_SPLITS = {
        "nfkd": ("ｐａｓｓ\tｗｏｒｄ\thunter2",
                 "\U0001d429\U0001d41a\U0001d42c\U0001d42c\t\U0001d430\U0001d428\U0001d42b\U0001d41d\thunter2",
                 "ⓟⓐⓢⓢ\tⓦⓞⓡⓓ\thunter2",
                 "ſe\tcret\thunter2"),
        "mark_drop": ("páss\tword\thunter2", "páss\tword\thunter2",
                      "şif\tre\thunter2", "ŞİF\tRE\thunter2", "credent\tİal\thunter2"),
        "lookalike": ("ᴘass\tword\thunter2", "credent\tıal\thunter2"),
        "casefold": ("paß\tword\thunter2", "PAẞ\tWORD\thunter2"),
        "extra_keywords": ("to\tkｅn\thunter2", "ｂear\ter\thunter2", "api\tｓecret\thunter2"),
    }

    def _assert_folded_held(self, group):
        for text in self.FOLDED_SPLITS[group]:
            with self.subTest(text=ascii(text)):
                self.assertTrue(talk_redact._split_counter(text, talk_redact._joined(text)))
                self.assertEqual(redact(text), RedactResult(FIXED_LINE, True, ("split_keyword",)))

    def test_fullwidth_and_compatibility_split_keywords_are_held(self):
        self._assert_folded_held("nfkd")

    def test_combining_mark_split_keywords_are_held(self):
        self._assert_folded_held("mark_drop")

    def test_latin_lookalike_split_keywords_are_held(self):
        self._assert_folded_held("lookalike")

    def test_casefold_only_split_keywords_are_held(self):
        self._assert_folded_held("casefold")

    def test_folded_bearer_and_compound_split_keywords_are_held(self):
        self._assert_folded_held("extra_keywords")

    def test_counter_maps_lookalikes_before_and_after_casefold(self):
        # Greek capital sigma maps only before casefold, U+1C82 (casefolds to Cyrillic o) only
        # after; redact holds both as mixed_script, so ask the counter.
        for text in ("passw\tᲂrd\thunter2", "ᲄo\tken\thunter2", "paΣΣ\tword\thunter2",
                     "ᲀear\ter\thunter2"):
            with self.subTest(text=ascii(text)):
                self.assertTrue(talk_redact._split_counter(text, talk_redact._joined(text)))

    def test_counter_drops_every_mark_class_and_ignorable(self):
        # Mc (U+0903, U+1D165), Me (U+20DD) and Hangul fillers (U+3164, U+FFA0); unicode_separator
        # holds these in redact, so ask the counter.
        for mark in ("ः", "\U0001d165", "⃝", "ㅤ", "ﾠ"):
            text = "pa" + mark + "ss\tword\thunter2"
            with self.subTest(text=ascii(text)):
                self.assertTrue(talk_redact._split_counter(text, talk_redact._joined(text)))

    def test_folded_keyword_free_splits_stay_clean(self):
        for text in ("ｈｅｌｌｏ\tｗｏｒｌｄ",
                     "Café\tcrème\tbrûlée", "Şu\tan\tTamam"):
            with self.subTest(text=ascii(text)):
                self.assertFalse(talk_redact._split_counter(text, talk_redact._joined(text)))
                result = redact(text)
                self.assertEqual(result, RedactResult(text, False, ()))
                self.assertIs(result.text, text)


if __name__ == "__main__":
    unittest.main()
