"""KONTROLLISTE1R: the change-triggered checklist (scripts/checklist.py). Temp dirs only."""
import json
import os
import sys
import tempfile
import types
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from tests import adversarial

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import checklist  # noqa: E402

OK = {"id": "CK01", "globs": ["scripts/*.py"], "text": "check it", "source": "test"}


def item(**kw):
    return {**OK, **kw}


class TestChecklistLoad(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "triggers.json"

    def load_bytes(self, data):
        self.path.write_bytes(data)
        return checklist.load(self.path)

    def load(self, doc):
        return self.load_bytes(json.dumps(doc).encode())

    def refused(self, result):
        self.assertIsInstance(result, checklist.Refused, result)
        self.assertNotEqual(result.reason, checklist.MISSING)

    def test_valid_items_load(self):
        got = self.load([item(), item(id="CK02", globs=["a/b.py", "c\\d.py"])])
        self.assertEqual([i.id for i in got], ["CK01", "CK02"])
        self.assertEqual(got[1].globs, ("a/b.py", "c\\d.py"))

    def test_bad_ids_refused(self):  # N1
        adversarial.each(self, ["CK1", "ck01", "CK001", "CK01\n", "CK\u0661\u0662", "", 1, None],
                         lambda v: self.refused(self.load([item(id=v)])))
        self.refused(self.load([item(), item(text="other")]))  # duplicate id

    def test_bad_text_refused(self):  # N2
        bad = ["x" * 201, "a\nb", ""] + [t for t in adversarial.HOSTILE_TEXT
                                          if not checklist._clean(t) or len(t) > 200]
        self.assertIn("a\u202eb", bad)
        adversarial.each(self, bad, lambda v: self.refused(self.load([item(text=v)])))
        self.assertIsInstance(self.load([item(text="x" * 200)]), tuple)

    def test_more_than_40_items_refused(self):  # N3
        many = [item(id=f"CK{n:02d}") for n in range(41)]
        self.refused(self.load(many))
        self.assertEqual(len(self.load(many[:40])), 40)

    def test_absolute_or_parent_globs_refused(self):  # N7
        bad = ["..", "a/../b", "a\\..\\b", "C:x", "C:\\x", "/x", "\\\\?\\C:\\x", "\\\\.\\C:\\x",
               "\\\\host\\share", "\\\\localhost\\C$", "\\", "//", "x:stream", "a\nb"]
        self.assertTrue(set(bad) & set(adversarial.HOSTILE_PATH_PARTS))
        adversarial.each(self, bad, lambda g: self.refused(self.load([item(globs=[g])])))
        adversarial.each(self, [[], "scripts/*.py", [1]], lambda g: self.refused(self.load([item(globs=g)])))

    def test_unknown_or_missing_key_refused(self):
        self.refused(self.load([item(extra=1)]))
        self.refused(self.load([{k: v for k, v in OK.items() if k != "source"}]))
        adversarial.each(self, [{}, "x", 1, None], lambda d: self.refused(self.load(d)))

    def test_hostile_bytes_refused(self):
        bad = [b"\xef\xbb\xbf[]", b"\xff\xfe[\x00]\x00", b"\xff[]", b"[", b"",
               json.dumps([item()]).replace('"id"', '"id": "CK02", "id"', 1).encode(),
               adversarial.deep_json().encode()]
        bad += [t.encode() for t in adversarial.HOSTILE_JSON]
        adversarial.each(self, bad, lambda b: self.refused(self.load_bytes(b)))

    def test_size_cap(self):
        self.path.write_bytes(b"[]")
        os.truncate(self.path, checklist.MAX_BYTES + 1)
        self.assertEqual(checklist.load(self.path), checklist.Refused(f"larger than {checklist.MAX_BYTES} bytes"))

    def test_missing_directory_or_bad_path_never_raises(self):
        self.assertEqual(checklist.load(self.path), checklist.Refused(checklist.MISSING))
        self.refused(checklist.load(self.tmp.name))
        adversarial.each(self, [None, "a\x00b", b"a\x00b"], lambda p: self.assertIsInstance(checklist.load(p), checklist.Refused))

    def test_descriptor_or_other_non_path_refused_before_open(self):  # F3
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        os.write(w, b"[]")
        adversarial.each(self, [r, True, 0, 5.0, [str(self.path)], bytearray(b"x")],
                         lambda p: self.assertEqual(checklist.load(p), checklist.Refused("unreadable")))
        self.assertEqual(os.read(r, 2), b"[]")  # still open and unread
        self.path.write_bytes(b"[]")
        self.assertEqual(checklist.load(str(self.path)), ())

    def test_real_triggers_file_loads_thirteen_items(self):  # N8
        got = checklist.load(REPO / checklist.PATH)
        self.assertIsInstance(got, tuple, got)
        self.assertEqual([i.id for i in got], [f"CK{n:02d}" for n in range(1, 14)])
        self.assertEqual({i.source for i in got}, {"ÖN 0105", "ÖN 0600 K69"})


class TestChecklistMatch(unittest.TestCase):
    A = checklist.Item("CK02", ("scripts/*.py",), "two", "s")
    B = checklist.Item("CK01", ("tests/test_*.py", "*.qml"), "one", "s")

    def test_match_ordered_by_id_and_backslash_paths(self):
        self.assertEqual(checklist.match((self.A, self.B), ["scripts\\x.py", "a/b.qml"]), (self.B, self.A))
        self.assertEqual(checklist.match([self.A, self.B], ["jarvis/x.py"]), ())

    def test_match_never_raises_on_hostile_input(self):
        adversarial.each(self, [None, "scripts/x.py", 1, [None, 1]],
                         lambda f: self.assertIsInstance(checklist.match((self.A,), f), tuple))
        self.assertEqual(checklist.match(None, ["scripts/x.py"]), ())

    def test_hand_made_bad_items_never_raise(self):  # F2
        bad = [checklist.Item("CK03", None, "x", "s"), checklist.Item("CK04", (None,), "x", "s"),
               checklist.Item("CK05", "scripts/*.py", "x", "s"), checklist.Item(5, ("scripts/*.py",), "x", "s"),
               checklist.Item("CK06", ("scripts/*.py",), None, "s"), checklist.Item("CK07", ("scripts/*.py",), "a\nb", "s"),
               checklist.Item("CK08", ("/abs/*.py",), "x", "s")]
        adversarial.each(self, bad, lambda i: self.assertEqual(checklist.match((i, self.A), ["scripts/x.py"]), (self.A,)))
        adversarial.each(self, bad, lambda i: self.assertEqual(checklist.block([i]), ""))
        adversarial.each(self, [5, None, "x", b"x", {self.A: 1}, [None], [1, "x"]],
                         lambda m: self.assertEqual(checklist.block(m), ""))
        self.assertEqual(checklist.block([None, self.A]), "KONTROL (değişikliğe göre):\nCK02: two\n" + checklist.INSTRUCTION)

    def test_block_format(self):
        self.assertEqual(checklist.block(()), "")
        self.assertEqual(checklist.block((self.B, self.A)),
                         "KONTROL (değişikliğe göre):\nCK01: one\nCK02: two\n" + checklist.INSTRUCTION)

    def test_instruction_is_one_fixed_line(self):  # KONTROLLISTE2 acceptance 1
        self.assertEqual(checklist.INSTRUCTION,
                         'Report: one line "CHECKLIST: CK01 OK, CK05 NA (reason)" naming every id above (OK or NA with a reason).'
                         ' Exact form: entries "CKnn OK" or "CKnn NA (reason)" joined by ", "; text after OK or NA is allowed,'
                         ' and a comma starts a new entry only when an id and a space follow it.'
                         ' Reviewers: verify each entry; a false OK is a finding.')  # KONTROLLISTE3
        self.assertEqual(checklist.HEADER, "KONTROL (değişikliğe göre):")
        self.assertEqual(checklist.block([self.A]).splitlines()[-1], checklist.INSTRUCTION)


class TestChecklistInject(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.calls = []

    def write(self, data):
        p = self.root / checklist.PATH
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def inject(self, text, files):
        return checklist.inject(self.root, text, files, self.calls.append)

    def test_hit_appends_block(self):
        self.write(json.dumps([OK]).encode())
        self.assertEqual(self.inject("TASK\n\n", ["scripts/a.py"]),
                         "TASK\n\nKONTROL (değişikliğe göre):\nCK01: check it\n" + checklist.INSTRUCTION + "\n")
        self.assertEqual(self.calls, [])

    def test_no_hit_is_byte_identical(self):  # N4
        self.write(json.dumps([OK]).encode())
        text = "TASK\r\nbody  \n\n"
        self.assertIs(self.inject(text, ["jarvis/x.py"]), text)
        self.assertEqual(self.calls, [])

    def test_missing_file_silent(self):  # N6
        self.assertEqual(self.inject("TASK\n", ["scripts/a.py"]), "TASK\n")
        self.assertEqual(self.calls, [])

    def test_wrong_types_never_raise(self):  # F2
        self.write(json.dumps([OK]).encode())
        adversarial.each(self, [None, 5, b"x", 1.5, ["a"]],
                         lambda r: self.assertEqual(checklist.inject(r, "TASK\n", ["scripts/a.py"], self.calls.append), "TASK\n"))
        for text in (None, 5, b"TASK", ["TASK"]):
            self.assertIs(self.inject(text, ["scripts/a.py"]), text)
        self.assertEqual(self.calls, [])

    def test_reinjecting_never_appends_a_second_block(self):
        self.write(json.dumps([OK]).encode())
        once = self.inject("TASK\n\n", ["scripts/a.py"])
        self.assertIs(self.inject(once, ["scripts/a.py"]), once)

    def test_bad_refused_callback_never_raises(self):  # F2
        self.write(b"{")

        def boom(why):
            raise RuntimeError(why)
        adversarial.each(self, [None, 5, "x", boom],
                         lambda cb: self.assertEqual(checklist.inject(self.root, "TASK\n", ["scripts/a.py"], cb), "TASK\n"))

    def test_corrupt_file_one_callback_text_unchanged(self):  # N5
        self.write(b"\xef\xbb\xbf[]")
        self.assertEqual(self.inject("TASK\n", ["scripts/a.py"]), "TASK\n")
        self.assertEqual(self.calls, ["byte order mark"])


def _items(*ids):
    return [checklist.Item(i, ("scripts/*.py",), f"text {i}", "LESSONS") for i in ids]


PROMPT = "@jarvis lane=X\nTASK\n\n" + checklist.block(_items("CK01", "CK05")) + "\n"
GOOD = "STATUS: PASS\nCHECKLIST: CK01 OK, CK05 NA (no byte path here)\nÖZDENETİM:\n  GİRDİ: x\n"
CAPPED = f"report over {checklist.MAX_CHECKED} chars or a line over {checklist.MAX_LINE} chars"


class TestChecklistReport(unittest.TestCase):
    """KONTROLLISTE2: report_problem(report, prompt) - CHECKLIST and ÖZDENETİM lines."""

    def why(self, report, prompt=PROMPT):
        out = checklist.report_problem(report, prompt)
        if out is not None:  # GİRDİ: a reason is 1..200 chars on one line
            self.assertIsInstance(out, str)
            self.assertTrue(1 <= len(out) <= 200, out)
            self.assertEqual(out.splitlines(), [out])
        return out

    def test_valid_report_passes(self):
        self.assertIsNone(self.why(GOOD))
        self.assertIsNone(self.why(GOOD.replace("ÖZDENETİM", "OZDENETIM")))  # ASCII spelling
        self.assertIsNone(self.why("```\n  CHECKLIST: CK05 NA (a (b) c) , CK01 OK  \nÖZDENETİM\n```\n"))

    def test_ids_come_from_the_block_lines_not_the_instruction(self):
        prompt = "TASK\n\n" + checklist.block(_items("CK02")) + "\n"  # INSTRUCTION itself names CK01 and CK05
        self.assertIsNone(self.why("CHECKLIST: CK02 OK\nÖZDENETİM\n", prompt))
        self.assertEqual(self.why(GOOD, prompt), "unknown id CK01")

    def test_negative_missing_id(self):  # negative 1
        self.assertEqual(self.why(GOOD.replace(", CK05 NA (no byte path here)", "")), "missing id CK05")

    def test_negative_two_checklist_lines(self):  # negative 2
        self.assertEqual(self.why(GOOD + "CHECKLIST: CK01 OK, CK05 OK\n"), "two CHECKLIST lines")

    def test_negative_na_without_reason(self):  # negative 3
        for na in ("CK05 NA", "CK05 NA ()", "CK05 NA ( )", "CK05 NA (\u200b)", "CK05 NA (a\x07b)", f"CK05 NA ({'x' * 201})"):
            with self.subTest(na=na[:20]):
                self.assertEqual(self.why(f"CHECKLIST: CK01 OK, {na}\nÖZDENETİM\n"), "CK05 NA without reason")

    def test_negative_extra_id(self):  # negative 4
        self.assertEqual(self.why("CHECKLIST: CK01 OK, CK05 OK, CK09 OK\nÖZDENETİM\n"), "unknown id CK09")

    def test_duplicate_id(self):
        self.assertEqual(self.why("CHECKLIST: CK01 OK, CK01 OK, CK05 OK\nÖZDENETİM\n"), "duplicate id CK01")

    def test_negative_missing_self_check(self):  # negative 5
        self.assertEqual(self.why(GOOD.replace("ÖZDENETİM", "SELF")), "missing ÖZDENETİM line")
        c13 = "TASK\nC13: write the ÖZDENETİM block\n"  # C13 marker, no KONTROL block: only the ÖZDENETİM line
        self.assertEqual(self.why("STATUS: PASS\n", c13), "missing ÖZDENETİM line")
        self.assertIsNone(self.why("STATUS: PASS\nÖZDENETİM\n", c13))
        self.assertEqual(self.why("STATUS: PASS\n", "rules C13 apply\n"), "missing ÖZDENETİM line")

    def test_negative_self_check_word_is_not_a_header_line(self):  # CLREV-KONTROLLISTE2R F1
        for report in (
            "CHECKLIST: CK01 OK, CK05 NA (OZDENETIM not needed)\n",  # inside an NA reason
            "CHECKLIST: CK01 OK, CK05 OK\nNOTES: self-check (ÖZDENETİM) skipped\n",  # mid-line prose
            "CHECKLIST: CK01 OK, CK05 OK\nno ÖZDENETİM here\n",
            "CHECKLIST: CK01 OK, CK05 OK\nÖZDENETİMSİZ geçti\n",  # Turkish suffix: another word
            "CHECKLIST: CK01 OK, CK05 OK\nÖZDENETİMİ atladım\n",
            "CHECKLIST: CK01 OK, CK05 OK\nOZDENETIMX\n",
            "CHECKLIST: CK01 OK, CK05 OK\nözdenetim\n",  # strict case
            "CHECKLIST: CK01 OK, CK05 OK\nÖZDENETİM\n".replace("Z", "Z\u200b", 1),  # zero-width inside
            "CHECKLIST: CK01 OK, CK05 OK\n\u200bÖZDENETİM\n",  # zero-width before
            "CHECKLIST: CK01 OK, CK05 OK\nÖZDENETİM\u200bi atladım\n",  # zero-width glues a suffix on
            "CHECKLIST: CK01 OK, CK05 OK\nÖZDENETİM\u2060\n",  # word joiner after
            "CHECKLIST: CK01 OK, CK05 OK\nÖZDENETİM\u0300\n",  # combining mark after (no precomposed form)
            "CHECKLIST: CK01 OK, CK05 OK\n",
        ):
            with self.subTest(report=report[-30:]):
                self.assertEqual(self.why(report), "missing ÖZDENETİM line")
        c13 = "TASK\nC13 applies\n"
        self.assertEqual(self.why("STATUS: PASS\nskipped the ÖZDENETİM block\n", c13), "missing ÖZDENETİM line")
        for sep in ("\u2028", "\u2029", "\x1c", "\x85", "\r", "\x0b", "\x0c"):  # not a report line break
            with self.subTest(sep=repr(sep)):
                self.assertEqual(self.why(f"STATUS: PASS\nprose{sep}ÖZDENETİM\n", c13), "missing ÖZDENETİM line")
        self.assertIsNone(self.why("STATUS: PASS\r\nÖZDENETİM\r\n", c13))  # CRLF report

    def test_self_check_header_line_forms(self):  # CLREV-KONTROLLISTE2R F1: a header, after optional markdown markers
        for head in ("ÖZDENETİM", "ÖZDENETİM:", "  OZDENETIM", "## ÖZDENETİM", "**ÖZDENETİM**", "- ÖZDENETİM:",
                     "> ÖZDENETİM", "`ÖZDENETİM`", "ÖZDENETİM (C13)", "ÖZDENETİM",  # decomposed -> NFKC
                     "ＯZDENETIM"):  # fullwidth O folds to O under NFKC
            with self.subTest(head=head):
                self.assertIsNone(self.why(f"CHECKLIST: CK01 OK, CK05 OK\n{head}\n  GİRDİ: x\n"))

    def test_negative_old_prompt_not_checked(self):  # negative 6
        for prompt in ("", "TASK\nbody\n", "TASK\n\nKONTROL (değişikliğe göre):\nCK01: check it\n", "XC13 C130\n"):
            with self.subTest(prompt=prompt[:30]):
                self.assertIsNone(self.why("STATUS: PASS\n", prompt))
                self.assertIsNone(self.why("", prompt))

    def test_negative_spoofed_ids_and_lines(self):  # negative 8
        bad_entry = ("CK\uff105 OK", "CK0\u200b5 OK", "CK05\u200b OK", "\uff23K05 OK", "CK05 \uff2fK", "CK05 ok", "CK05")
        adversarial.each(self, bad_entry, lambda e: self.assertEqual(
            self.why(f"CHECKLIST: CK01 OK, {e}\nÖZDENETİM\n"), "bad CHECKLIST entry"))
        self.assertEqual(self.why("CHECKLIST:\nÖZDENETİM\n"), "bad CHECKLIST entry")
        for spoof in ("\uff23HECKLIST: CK01 OK, CK05 OK", "CHECK\u200bLIST: CK01 OK, CK05 OK", "\ufeffCHECKLIST: CK01 OK"):
            with self.subTest(spoof=spoof[:12]):
                self.assertEqual(self.why(spoof + "\nÖZDENETİM\n"), "CHECKLIST line not plain ASCII")
                self.assertEqual(self.why(GOOD + spoof + "\n"), "two CHECKLIST lines")  # cannot hide a second line
        self.assertEqual(self.why("STATUS: PASS\nÖZDENETİM\n"), "missing CHECKLIST line")

    def test_unreadable_prompt_block(self):
        bad = ["TASK\n" + checklist.INSTRUCTION + "\n",  # no HEADER
               checklist.HEADER + "\n" + checklist.INSTRUCTION + "\n",  # no ids
               checklist.HEADER + "\nCK01: a\nCK01: b\n" + checklist.INSTRUCTION + "\n",  # duplicate ids
               checklist.HEADER + "\nCK01: a\nnot an id line\n" + checklist.INSTRUCTION + "\n",
               checklist.HEADER + "\nCK\uff101: a\n" + checklist.INSTRUCTION + "\n",
               "x " + checklist.INSTRUCTION + "\n"]  # INSTRUCTION not a whole line
        adversarial.each(self, bad, lambda p: self.assertEqual(self.why(GOOD, p), "prompt KONTROL block unreadable"))

    def test_girdi_non_str_inputs(self):
        class Boom:
            def __str__(self):
                raise AssertionError("str() called")
        values = [None, 5, 1.5, b"CHECKLIST: CK01 OK", bytearray(b"x"), ["CHECKLIST: CK01 OK"], Boom()] + list(adversarial.HOSTILE_NUMBERS[:7])
        adversarial.each(self, values, lambda v: self.assertEqual(self.why(GOOD, v), "prompt not text"))
        adversarial.each(self, values, lambda v: self.assertEqual(self.why(v), "report not text"))

    def test_girdi_str_subclass_cannot_override_reads(self):
        class Lying(str):
            def splitlines(self, *a, **k):
                return ["CHECKLIST: CK01 OK, CK05 OK", "ÖZDENETİM"]

            def __contains__(self, x):
                return False

            def __len__(self):
                return 0
        self.assertEqual(self.why(Lying("STATUS: PASS\n")), "missing CHECKLIST line")
        self.assertEqual(self.why(GOOD, Lying(PROMPT)), None)
        self.assertEqual(self.why("STATUS: PASS\n", Lying(PROMPT)), "missing CHECKLIST line")
        self.assertEqual(self.why(Lying("x" * (checklist.MAX_REPORT + 1))), "report or prompt too large")

    def test_girdi_size_cap(self):
        self.assertEqual(checklist.MAX_REPORT, 1 << 20)
        big = "x" * (checklist.MAX_REPORT + 1)
        self.assertEqual(self.why(GOOD + big), "report or prompt too large")
        self.assertEqual(self.why(GOOD, PROMPT + big), "report or prompt too large")
        # KONTROLLISTE2RFIX2: a gated report under MAX_REPORT may still be over the NFKC caps
        self.assertEqual((checklist.MAX_CHECKED, checklist.MAX_LINE), (128 * 1024, 4096))
        self.assertIsNone(self.why("x" * checklist.MAX_REPORT, "TASK\nbody\n"))  # ungated: no cap, no NFKC
        line = "x" * (checklist.MAX_LINE - 1) + "\n"
        fill = GOOD + line * ((checklist.MAX_CHECKED - len(GOOD)) // len(line))
        full = fill + "x" * (checklist.MAX_CHECKED - len(fill))
        self.assertEqual(len(full), checklist.MAX_CHECKED)
        self.assertIsNone(self.why(full))
        self.assertEqual(self.why(full + "x"), CAPPED)
        self.assertIsNone(self.why(GOOD + "x" * checklist.MAX_LINE))
        self.assertEqual(self.why(GOOD + "x" * (checklist.MAX_LINE + 1)), CAPPED)

    def test_negative_nfkc_cost_is_bounded(self):  # CDX-KONTROLLISTE2RFIX F1, no wall clock: count what NFKC sees
        seen = []

        def normalize(form, s):
            seen.append(len(s))
            return unicodedata.normalize(form, s)
        fake = types.SimpleNamespace(normalize=normalize, category=unicodedata.category)
        c13 = "TASK\nC13 applies\n"
        hostile = {
            "one long line": "ﷺ" * 100000,
            "long checklist line": "CHECKLIST: CK01 OK, CK05 NA (" + "ﷺ" * checklist.MAX_LINE + ")\nÖZDENETİM\n",
            "long line behind \\r U+2028 \\x1c \\x85": GOOD + "\r \x1c\x85".join(["ﷺ" * 1100] * 4),
            "many short lines": GOOD + ("ﷺ" * 99 + "\n") * (checklist.MAX_CHECKED // 100 + 1),
            "combining run": GOOD + "a" + "̖̀" * checklist.MAX_LINE,
            "fullwidth and zero-width run": GOOD + "Ａ​" * checklist.MAX_LINE,
        }
        with mock.patch.object(checklist, "unicodedata", fake):
            for name, report in hostile.items():
                for prompt in (PROMPT, c13):
                    with self.subTest(name=name, c13=prompt is c13):
                        seen.clear()
                        self.assertEqual(self.why(report, prompt), CAPPED)
                        self.assertEqual(seen, [])  # refused before any NFKC
            seen.clear()
            line = "ﷺ" * (checklist.MAX_LINE - 1) + "\n"
            self.assertIsNone(self.why(GOOD + line * (checklist.MAX_CHECKED // len(line) - 1)))  # largest accepted
        self.assertTrue(seen)
        self.assertLessEqual(max(seen), checklist.MAX_LINE)
        self.assertLessEqual(sum(seen), 2 * checklist.MAX_CHECKED)  # both passes, each line once

    def test_girdi_hostile_text_never_raises(self):
        def check(t):
            self.why(t)
            self.why(GOOD, t)
            self.why(GOOD + t)
            self.why(GOOD, PROMPT + t)
            self.why(f"CHECKLIST: CK01 OK, CK05 NA ({t})\nÖZDENETİM\n")
            self.why(t + "\n" + GOOD)
        adversarial.each(self, adversarial.HOSTILE_TEXT, check)

    def test_reasons_carry_no_report_text(self):  # a hostile NA reason is never echoed into the refusal
        for bad in ("\x1b[31mred", "a\u202eb", "<script>alert(1)</script>\x07"):
            with self.subTest(bad=bad[:10]):
                out = self.why(f"CHECKLIST: CK01 OK, CK05 NA ({bad})\nÖZDENETİM\n")
                self.assertEqual(out, "CK05 NA without reason")


# KONTROLLISTE3: two CHECKLIST lines real lanes wrote, with their prompts' ids
FACE = ("CK01 OK owned files only, CK02 OK no new imports in local_service/net_client (test_face_shell green),"
        " CK05 OK typed refusals, no public raise, CK07 OK tests use tests.adversarial, temp dirs and fakes only,"
        " CK08 OK no disk/log in fetch paths (static test), CK09 OK no network/live call (scripted opener),"
        " CK10 OK race test FetchRaceTests, CK11 OK duration record added, scripts/test_durations.json untouched,"
        " CK12 OK callers listed above")
FACE_IDS = ("CK01", "CK02", "CK05", "CK07", "CK08", "CK09", "CK10", "CK11", "CK12")
SPEC = ("CK05 OK (scripts/test_durations.d/SPECGUARDPOL1.json added, test_durations.json untouched),"
        " CK09 OK (MAX_LS cap kept, read capped at MAX_LS+1, utf-8 decode fails closed; no files from other processes"
        " are read), CK11 OK (no data/, jarvis.db, uv.lock or .env* touched; tests use temp dirs and fakes),"
        " CK12 OK (deadline patched through sg.LS_TIMEOUT; no elapsed-time assert)")
SPEC_IDS = ("CK05", "CK09", "CK11", "CK12")


class TestChecklistRealWording(unittest.TestCase):
    """KONTROLLISTE3: text after OK/NA is allowed; each injected id is still answered exactly once."""
    why = TestChecklistReport.why

    def line(self, entries, prompt=PROMPT):
        return self.why(f"STATUS: PASS\nCHECKLIST: {entries}\nÖZDENETİM:\n  GİRDİ: x\n", prompt)

    def test_real_lane_lines_pass(self):  # acceptance 4
        for text, ids in ((FACE, FACE_IDS), (SPEC, SPEC_IDS)):
            with self.subTest(text=text[:20]):
                prompt = "TASK\n\n" + checklist.block(_items(*ids)) + "\n"
                self.assertIsNone(self.line(text, prompt))
                self.assertEqual(self.line(text.replace("CK05 OK", "CK05 maybe"), prompt), "bad CHECKLIST entry")
                self.assertEqual(self.line(text + ", CK05 OK", prompt), "duplicate id CK05")

    def test_text_after_ok_and_na_passes(self):  # acceptance 1
        adversarial.each(self, [
            "CK01 OK owned files, only (a, b; c), CK05 OK",
            "CK01 OK., CK05 OK,",
            "CK01 OK,CK05 OK",
            "CK01 OK (see CK05), CK05 OK",
            "CK01 OK (x, CK05), CK05 OK",  # KONTROLLISTE3FIX: an id cross-reference after a comma is free text
            "CK01 OK (see CK09, CK11), CK05 OK",
            "CK01 OK (CK05,CK09), CK05 OK",
            "CK01 OK (a, CK05-related; b, CK05.), CK05 OK",
            "CK05 NA (see CK09, CK11), CK01 OK",
            # KONTROLLISTE3FIX2: a cross-reference closed by ")" "." ";" "," then ok/na free text passes
            "CK01 OK (see CK09, CK11). OK otherwise, CK05 OK",
            "CK05 NA (covered by CK09, CK11); NA for docs, CK01 OK",
            "CK01 OK (see CK09, CK11), ok for both, CK05 OK",
            "CK01 OK (see CK09, CK11) - NA parts noted, CK05 OK",
            "CK01 OK (a, CK05. Ok then), CK05 OK",
            "CK01 OK (a, CK05; na here), CK05 OK",
            "CK01 OK (a, CK05,ok), CK05 OK",
            "CK01 OK (a, CK05-okay), CK05 OK",
            "CK01 OK (see CK09, CK11)́ OK, CK05 OK",
            "CK01 OK (see CK09, CK11]: OK, CK05 OK",
            "CK01 OK (CK09, CK11’s scope; CK09, CK11'de OK), CK05 OK",
            "CK01 OK, CK05 NA (no byte path, no file, nothing)",
            "CK01 OK, CK05 NA no byte path, no file",
            "CK01 OK, CK05 NA: no byte path",
            "CK05 NA (" + "x" * 200 + "), CK01 OK",
            "CK05 NA " + "x" * 200 + ", CK01 OK",
        ], lambda e: self.assertIsNone(self.line(e)))

    def test_still_refused(self):  # acceptance 2 and negatives 1-4
        one = "TASK\n\n" + checklist.block(_items("CK01")) + "\n"
        self.assertEqual(self.line("CK01 OK, CK01 OK", one), "duplicate id CK01")  # negative 1
        self.assertEqual(self.line("CK01 OK, CK09 OK", one), "unknown id CK09")  # negative 2
        self.assertEqual(self.line("CK01 OK", PROMPT), "missing id CK05")
        cases = {
            "CK01 OK, CK05 NA": "CK05 NA without reason",  # negative 3
            "CK01 OK, CK05 NA ,": "CK05 NA without reason",
            "CK01 OK, CK05 NA (-)": "CK05 NA without reason",
            "CK01 OK, CK05 NA (\u200b)": "CK05 NA without reason",
            "CK01 OK, CK05 NA " + "x" * 201: "CK05 NA without reason",
            "CK01 OK, CK05 maybe": "bad CHECKLIST entry",  # negative 4
            "CK01 OK, CK05 OKAY": "bad CHECKLIST entry",
            "CK01 OK, CK05 NAH no": "bad CHECKLIST entry",
            "CK01 OK, CK05": "bad CHECKLIST entry",
            "CK01 OK, CK\uff105 OK, CK05 OK": "bad CHECKLIST entry",
            # KONTROLLISTE3FIX: an id after a comma that did not split, then a space, the end or an answer, is refused
            "CK01 OK, CK05\u00a0OK, CK05 OK": "bad CHECKLIST entry",
            "CK01 OK, CK05\tOK, CK05 OK": "bad CHECKLIST entry",
            "CK01 OK, CK05\u2003NA (x), CK05 OK": "bad CHECKLIST entry",
            "CK01 OK, CK05\u200bOK, CK05 OK": "bad CHECKLIST entry",
            "CK01 OK, CK05\u200bNA (x), CK05 OK": "bad CHECKLIST entry",
            "CK01 OK\uff0c CK05 OK, CK05 OK": "bad CHECKLIST entry",
            "CK01 OK (x), CK05": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK05: NA (x)": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK05=NA (x)": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK05/NA (x)": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01⁠: NA": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, ck01 NA (x)": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01_na": "bad CHECKLIST entry",
            # KONTROLLISTE3FIX2: combining marks fold away; dashes read as an answer separator
            "CK01 OK, CK05́ OK, CK05 OK": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01́: NA": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01ःNA (x)": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01⃝OK": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01-NA (x)": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01–ok": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01：NA (x)": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01 − OK": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01∶NA (x)": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01꞉NA (x)": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01∕NA (x)": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK01·NA (x)": "bad CHECKLIST entry",
            "CK01 OK (x), CK05́": "bad CHECKLIST entry",
            # marks that NFKC would compose into the letter ("NÁ", "Ḱ") are split off and dropped too
            "CK01 OK, CK05 OK, CK05: NÁ": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK05: ÓK": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CḰ05 NA": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, ĆK05 NA": "bad CHECKLIST entry",
            # quotes, "?" and "!" read as answer separators, only ) ] } . , ; close a cross-reference
            "CK01 OK, CK05 OK, CK05:\"NA\"": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK05: 'OK'": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK05’ NA": "bad CHECKLIST entry",
            "CK01 OK, CK05 OK, CK05?: NA": "bad CHECKLIST entry",
            "CK01 OK " + "x" * checklist.MAX_LINE + ", CK05 OK": CAPPED,
        }
        adversarial.each(self, list(cases), lambda e: self.assertEqual(self.line(e), cases[e]))
        self.assertEqual(self.why(GOOD + "CHECKLIST: CK01 OK, CK05 OK\n"), "two CHECKLIST lines")

    def test_u2028_inside_the_line_is_not_a_second_line(self):  # negative 5, CDX-KONTROLLISTE2RFIX2 F1
        self.assertEqual(self.line("CK01 OK\u2028CHECKLIST: CK05 OK"), "missing id CK05")
        self.assertIsNone(self.line("CK01 OK note\u2028more, CK05 OK"))
        self.assertEqual(self.line("CK01 OK, CK05 NA (a\u2028b)"), "CK05 NA without reason")

    def test_prompt_with_the_old_instruction_is_still_gated(self):  # restart with an in-flight prompt
        old = ("TASK\n\n" + checklist.HEADER + "\nCK01: a\nCK05: b\n" + checklist._LEGACY_INSTRUCTION + "\n")
        self.assertEqual(self.why("STATUS: PASS\nÖZDENETİM\n", old), "missing CHECKLIST line")
        self.assertIsNone(self.why(GOOD, old))
        self.assertEqual(self.line("CK01 OK, CK05 NA", old), "CK05 NA without reason")

    def test_hostile_free_text_never_raises(self):
        def check(t):
            for e in (f"CK01 OK {t}, CK05 OK", f"CK01 OK, CK05 NA {t}", f"CK01 OK, CK05 NA ({t})", f"CK01 OK, {t}"):
                self.line(e)  # why() asserts a refusal is one line of 1..200 chars
        adversarial.each(self, adversarial.HOSTILE_TEXT, check)


SEPARATORS = (" ", " ", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e")  # str.splitlines() breaks on these
ZERO_WIDTH = ("​", "﻿", "‎", "⁠", "­")  # category Cf


class TestChecklistLineSplit(unittest.TestCase):
    """KONTROLLISTE4: a report line ends only at "\\n" (one trailing "\\r" dropped); Cf chars fold away before the strip."""

    why = TestChecklistReport.why

    def test_negative_separator_does_not_start_a_checklist_line(self):  # negative 1, acceptance 1
        self.assertEqual({unicodedata.category(z) for z in ZERO_WIDTH}, {"Cf"})
        self.assertTrue(all(len(f"a{s}b".splitlines()) == 2 for s in SEPARATORS))
        adversarial.each(self, SEPARATORS, lambda s: self.assertEqual(
            self.why(f"STATUS: PASS\nprose{s}CHECKLIST: CK01 OK, CK05 OK\nÖZDENETİM\n"), "missing CHECKLIST line"))
        # nor a hidden second one: the line after the separator is prose, the real line stands alone
        adversarial.each(self, SEPARATORS, lambda s: self.assertIsNone(self.why(f"{GOOD}prose{s}CHECKLIST: CK01 OK\n")))

    def test_negative_zero_width_prefixed_second_line(self):  # negative 2, acceptance 2 (CDX-KONTROLLISTE2RFIX2 F2)
        prefixes = [z + w for z in ZERO_WIDTH for w in (" ", "\t", " ", "  ")] + [" " + z + " " for z in ZERO_WIDTH]
        adversarial.each(self, prefixes, lambda p: self.assertEqual(
            self.why(f"{GOOD}{p}CHECKLIST: CK01 OK\n"), "two CHECKLIST lines"))
        adversarial.each(self, prefixes, lambda p: self.assertEqual(
            self.why(f"{p}CHECKLIST: CK01 OK, CK05 OK\nÖZDENETİM\n"), "CHECKLIST line not plain ASCII"))

    def test_negative_crlf_report_same_as_lf(self):  # negative 4
        reports = [GOOD, GOOD.replace("ÖZDENETİM", "OZDENETIM"), GOOD + "CHECKLIST: CK01 OK\n",
                   GOOD.replace(", CK05 NA (no byte path here)", ""), "STATUS: PASS\nÖZDENETİM\n",
                   GOOD.replace("ÖZDENETİM", "SELF"), GOOD + "​ CHECKLIST: CK01 OK\n",
                   "CHECKLIST: CK01 OK, CK05 NA (x)\nÖZDENETİM: ...\n", GOOD + "x" * checklist.MAX_LINE + "\n"]
        adversarial.each(self, reports, lambda r: self.assertEqual(self.why(r.replace("\n", "\r\n")), self.why(r)))
        self.assertIsNone(self.why((GOOD + "x" * checklist.MAX_LINE + "\n").replace("\n", "\r\n")))  # "\r" not counted
        self.assertEqual(self.why(GOOD + "x" * checklist.MAX_LINE + "\r\r\n"), CAPPED)  # only one "\r" goes


class TestChecklistPure(unittest.TestCase):
    """A4: checklist.py is pure - stdlib only, no network, no process, no model, file read only."""

    # Allowlist, not a denylist: any new import (tempfile, sqlite3, logging, imaplib, runpy...) must be reviewed here.
    ALLOWED_IMPORTS = {"fnmatch", "json", "re", "unicodedata", "dataclasses", "pathlib"}
    BANNED_BUILTINS = {"__import__", "eval", "exec", "compile", "breakpoint"}
    BANNED_METHODS = {"system", "popen", "spawnv", "startfile", "write_text", "write_bytes", "unlink", "mkdir", "rename", "touch", "rmdir", "chmod", "symlink_to",
                      "hardlink_to", "link_to", "lchmod", "write", "eval", "exec", "__import__"}

    def setUp(self):
        import ast
        self.tree = ast.parse((REPO / "scripts" / "checklist.py").read_text(encoding="utf-8"))
        self.ast = ast

    def test_imports_are_stdlib_and_offline(self):
        ast, names = self.ast, []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                names += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "relative import")
                names.append(node.module)
        self.assertTrue(names)
        for name in names:
            top = name.split(".")[0]
            self.assertIn(top, sys.stdlib_module_names, name)
            self.assertIn(top, self.ALLOWED_IMPORTS, name)

    def test_no_dynamic_import_process_or_write_call(self):
        ast = self.ast
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            banned = self.BANNED_BUILTINS if isinstance(f, ast.Name) else self.BANNED_METHODS  # re.compile is fine
            self.assertNotIn(name, banned, ast.unparse(node)[:80])
            if name == "replace":  # str.replace(old, new) is fine; Path.replace(target) moves a file
                self.assertGreaterEqual(len(node.args), 2, ast.unparse(node)[:80])
            if name == "open":
                pos = 1 if isinstance(f, ast.Name) else 0  # open(path, mode) vs Path.open(mode)
                modes = node.args[pos:pos + 1] + [k.value for k in node.keywords if k.arg == "mode"]
                self.assertEqual(len(modes), 1, ast.unparse(node)[:80])
                self.assertIsInstance(modes[0], ast.Constant)
                self.assertFalse(set(modes[0].value) & set("wax+"), ast.unparse(node)[:80])

    def test_inject_runs_with_network_process_and_writes_blocked(self):
        import builtins
        import socket
        import subprocess
        from unittest import mock

        def boom(*a, **k):
            raise AssertionError(f"checklist touched {a[:1]!r}"[:80])

        real_open = builtins.open

        def read_only_open(file, mode="r", *a, **k):
            if set(mode) & set("wax+"):
                boom(file)
            return real_open(file, mode, *a, **k)

        with tempfile.TemporaryDirectory() as root:
            p = Path(root) / checklist.PATH
            p.parent.mkdir(parents=True)
            p.write_text(json.dumps([OK]), encoding="utf-8")
            before = sorted(Path(root).rglob("*"))
            with mock.patch.object(socket, "socket", boom), mock.patch.object(subprocess, "Popen", boom), \
                    mock.patch.object(builtins, "open", read_only_open), mock.patch.object(os, "system", boom):
                out = checklist.inject(root, "goal", ["scripts/x.py"], boom)
            self.assertIn("CK01: check it", out)
            self.assertEqual(sorted(Path(root).rglob("*")), before)


if __name__ == "__main__":
    unittest.main()
