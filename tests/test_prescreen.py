"""PRESCREEN1: the Haiku pre-review module (scripts/prescreen.py). No live call: send is a fake."""

import ast
import contextlib
import importlib.util
import io
import json
import threading
import unittest
from pathlib import Path

from tests import adversarial

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "scripts" / "prescreen.py"
_SPEC = importlib.util.spec_from_file_location("prescreen_under_test", _SRC)
ps = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ps)

SECRET = "SENTINEL-spec-text-7f3a"
PASS = '{"status": "pass", "items": []}'
FIX = '{"status": "fix", "items": [{"check": "owned_files", "detail": "tests/x.py not owned"}]}'


def _user(req):
    return req.messages[0]["content"]


def _section(req, name):
    text = _user(req)
    return text.split(f"<{name}>\n", 1)[1].split(f"\n</{name}>", 1)[0]


class FakeLedger:
    def __init__(self, allow=True, charge_error=None):
        self.allow, self.charge_error, self.asked, self.charged = allow, charge_error, [], []

    def allows(self, envelope, usd):
        self.asked.append((envelope, usd))
        if isinstance(self.allow, BaseException):
            raise self.allow
        return self.allow

    def charge(self, envelope, tokens_in, tokens_out, usd):
        self.charged.append((envelope, tokens_in, tokens_out, usd))
        if self.charge_error:
            raise self.charge_error


class FakeSend:
    def __init__(self, reply=PASS, error=None):
        self.reply, self.error, self.calls = reply, error, []

    def __call__(self, req):
        self.calls.append(req)
        if self.error:
            raise self.error
        return self.reply


class BuildTest(unittest.TestCase):
    def test_request_fixed_model_temperature_tokens(self):
        req = ps.build("spec", "report", "diff", "pre")
        self.assertIsInstance(req, ps.Request)
        self.assertEqual((req.model, req.temperature, req.max_tokens), ("claude-haiku-5-5", 0, 1200))
        self.assertIs(req.system, ps.SYSTEM)

    def test_system_prompt_lists_checks_json_only_no_style(self):
        s = ps.SYSTEM
        for needle in ("acceptance item", "named test", "negative test", "owned_files", "durations file",
                       "numbers, not words", "JSON only", "no code fences", "Do not judge design, style",
                       '"items": []', "at most 12 items", "at most 40", "at most 300"):
            self.assertIn(needle, s)

    def test_only_the_four_texts_in_one_user_message(self):
        req = ps.build("S1", "R2", "D3", "P4")
        self.assertEqual(len(req.messages), 1)
        self.assertEqual(req.messages[0]["role"], "user")
        self.assertEqual(set(req.messages[0]), {"role", "content"})
        rest = _user(req)
        for s in ("S1", "R2", "D3", "P4"):
            rest = rest.replace(s, "", 1)
        self.assertEqual(rest, ps._TEMPLATE.format(spec="", report="", diff_stat="", precheck=""))

    def test_ten_megabyte_inputs_stay_within_caps(self):
        big = "x" * 10_000_000
        req = ps.build(big, big, big, big)
        for name, cap in (("spec", 24_000), ("report", 16_000), ("diff_stat", 8_000), ("precheck", 8_000)):
            part = _section(req, name)
            self.assertLessEqual(len(part), cap, name)
            self.assertTrue(part.endswith("[kırpıldı]"), name)
        self.assertLess(len(_user(req)), 24_000 + 16_000 + 8_000 + 8_000 + 200)

    def test_cap_boundary_marker_counts_inside_cap(self):
        exact = ps.build("a" * 24_000, "", "", "")
        self.assertEqual(_section(exact, "spec"), "a" * 24_000)
        over = _section(ps.build("a" * 24_001, "", "", ""), "spec")
        self.assertEqual(len(over), 24_000)
        self.assertTrue(over.endswith("[kırpıldı]"))

    def test_non_text_inputs_refused_not_raised(self):
        non_text = tuple(v for v in adversarial.HOSTILE_NUMBERS if type(v) is not str)
        for bad in non_text + (None, b"x", ["x"], {"a": 1}):
            self.assertEqual(ps.build(bad, "", "", ""), ps.Refused("bad_input"))
            self.assertEqual(ps.build("", "", "", bad), ps.Refused("bad_input"))

    def test_hostile_text_does_not_raise(self):
        adversarial.each(self, adversarial.HOSTILE_TEXT,
                         lambda t: self.assertIsInstance(ps.build(t, t, t, t), ps.Request))


class ParseTest(unittest.TestCase):
    def test_pass_and_fix(self):
        self.assertEqual(ps.parse(PASS), ps.Verdict("pass", ()))
        self.assertEqual(ps.parse(FIX), ps.Verdict("fix", (("owned_files", "tests/x.py not owned"),)))

    def test_reply_matrix_refused(self):
        item = {"check": "c", "detail": "d"}
        cases = {
            "prose_around": "Here you go: " + PASS + " thanks",
            "code_fence": "```json\n" + PASS + "\n```",
            "two_objects": PASS + PASS,
            "fix_no_items": '{"status": "fix", "items": []}',
            "pass_with_items": json.dumps({"status": "pass", "items": [item]}),
            "thirteen_items": json.dumps({"status": "fix", "items": [item] * 13}),
            "megabyte_item": json.dumps({"status": "fix", "items": [{"check": "c", "detail": "d" * 1_000_000}]}),
            "unknown_status": '{"status": "ok", "items": []}',
            "extra_key": '{"status": "pass", "items": [], "note": "x"}',
            "item_extra_key": json.dumps({"status": "fix", "items": [dict(item, x=1)]}),
            "missing_items": '{"status": "pass"}',
            "dup_key": '{"status": "pass", "status": "fix", "items": []}',
            "dup_item_key": '{"status": "fix", "items": [{"check": "a", "check": "b", "detail": "d"}]}',
            "nan": '{"status": "fix", "items": [{"check": "a", "detail": NaN}]}',
            "check_41": json.dumps({"status": "fix", "items": [{"check": "c" * 41, "detail": "d"}]}),
            "check_empty": json.dumps({"status": "fix", "items": [{"check": "", "detail": "d"}]}),
            "detail_301": json.dumps({"status": "fix", "items": [{"check": "c", "detail": "d" * 301}]}),
            "check_not_str": json.dumps({"status": "fix", "items": [{"check": 1, "detail": "d"}]}),
            "status_not_str": json.dumps({"status": ["pass"], "items": []}),
            "items_not_list": json.dumps({"status": "pass", "items": {}}),
            "array": "[]",
            "empty": "",
        }
        for name, text in cases.items():
            with self.subTest(name=name):
                self.assertEqual(ps.parse(text), ps.Refused("bad_reply"))

    def test_limits_inclusive(self):
        items = [{"check": "c" * 40, "detail": "d" * 300}] * 12
        v = ps.parse(json.dumps({"status": "fix", "items": items}))
        self.assertIsInstance(v, ps.Verdict)
        self.assertEqual(len(v.items), 12)

    def test_hostile_json_and_non_text_never_raise(self):
        values = adversarial.HOSTILE_JSON + (adversarial.deep_json(),) + adversarial.HOSTILE_NUMBERS
        adversarial.each(self, values + (None, b"{}"),
                         lambda t: self.assertEqual(ps.parse(t), ps.Refused("bad_reply")))


class RunTest(unittest.TestCase):
    def setUp(self):
        ps.COUNTERS.clear()
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def _run(self, send, ledger, **kw):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = ps.run(SECRET, SECRET, SECRET, SECRET, send=send, ledger=ledger, **kw)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))  # nothing logged
        return result

    def test_timeout_constant(self):
        self.assertEqual(ps.TIMEOUT_S, 30)

    def test_pass_and_fix_verdicts_charged_to_prescreen(self):
        for reply, status in ((PASS, "pass"), (FIX, "fix")):
            ledger, send = FakeLedger(), FakeSend(reply)
            self.assertEqual(self._run(send, ledger).status, status)
            self.assertEqual(len(send.calls), 1)
            self.assertIsInstance(send.calls[0], ps.Request)
            self.assertEqual(ledger.asked[0][0], "prescreen")
            env, t_in, t_out, usd = ledger.charged[0]
            self.assertEqual((env, t_out), ("prescreen", len(reply)))
            self.assertAlmostEqual(usd, (t_in * 0.10 + t_out * 0.50) / 1e6)
            self.assertLessEqual(usd, ledger.asked[0][1])

    def test_envelope_at_limit_no_send(self):
        for allow in (False, None, 1, "yes", RuntimeError("limit")):
            ledger, send = FakeLedger(allow=allow), FakeSend()
            self.assertEqual(self._run(send, ledger), ps.Skipped("envelope"))
            self.assertEqual((send.calls, ledger.charged), ([], []))

    def test_send_raises_skipped_and_charged_worst_case(self):
        for error in (RuntimeError("boom " + SECRET), TimeoutError(), KeyboardInterrupt(), SystemExit(1)):
            ledger = FakeLedger()
            self.assertEqual(self._run(FakeSend(error=error), ledger), ps.Skipped("send"))
            self.assertEqual(ledger.charged[0][2], 1200)

    def test_send_returns_non_text_skipped(self):
        for reply in (None, b"{}", {"status": "pass", "items": []}, 1, ["x"]):
            self.assertEqual(self._run(FakeSend(reply), FakeLedger()), ps.Skipped("send"))

    def test_send_hangs_skipped_timeout(self):
        calls = []

        def hang(req):
            calls.append(req)
            self.release.wait()
            return PASS

        ledger = FakeLedger()
        self.assertEqual(self._run(hang, ledger, timeout=0.05), ps.Skipped("timeout"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(ledger.charged[0][2], 1200)

    def test_bad_timeout_skipped_input_no_send_no_charge(self):
        # PRESCREEN1FIX F1: an unusable timeout is refused before the ledger, so no send goes uncharged
        bad = ("x", None, b"1", [1], True, False, 1j, float("nan"), float("inf"), float("-inf"),
               0, 0.0, -1, 30.0001, 31, 10 ** 400)
        for timeout in bad:
            with self.subTest(timeout=repr(timeout)[:40]):
                ps.COUNTERS.clear()
                send, ledger = FakeSend(), FakeLedger()
                self.assertEqual(self._run(send, ledger, timeout=timeout), ps.Skipped("input"))
                self.assertEqual((send.calls, ledger.asked, ledger.charged), ([], [], []))
                self.assertEqual(ps.COUNTERS["calls"], 0)
        for timeout in (30, 30.0, 0.5, 1):
            self.assertEqual(self._run(FakeSend(), FakeLedger(), timeout=timeout).status, "pass")

    def test_send_machinery_error_skipped_and_charged_worst_case(self):
        # PRESCREEN1FIX F1: a fault inside _send after calls++ still charges the worst case
        class NoThread:
            def __init__(self, *a, **k):
                raise RuntimeError("can't start new thread")

        real = ps.threading.Thread
        ps.threading.Thread = NoThread
        try:
            ledger = FakeLedger()
            self.assertEqual(self._run(FakeSend(), ledger), ps.Skipped("send"))
        finally:
            ps.threading.Thread = real
        self.assertEqual(ledger.charged[0][2], 1200)
        self.assertEqual(ps.COUNTERS["calls"], 1)

    def test_non_ascii_reply_charged_by_utf8_bytes(self):
        # PRESCREEN1FIX F2: a token is never less than a byte, a character can be several tokens
        for detail in ("\U0001F600" * 300, "漢" * 300, "ışğüöç" * 50, "é" * 150, "\ud800" * 100):
            with self.subTest(detail=detail[:4]):
                reply = json.dumps({"status": "fix", "items": [{"check": "c", "detail": detail}]},
                                   ensure_ascii=False)
                ledger = FakeLedger()
                self._run(FakeSend(reply), ledger)
                want = min(len(reply.encode("utf-8", "surrogatepass")), 1200)
                self.assertGreater(want, len(reply) if len(reply) < 1200 else 0)
                self.assertEqual(ledger.charged[0][2], want)
        ledger = FakeLedger()
        self._run(FakeSend(PASS), ledger)
        self.assertEqual(ledger.charged[0][2], len(PASS))  # ASCII unchanged

    def test_bad_reply_skipped(self):
        for reply in ("Sure! " + PASS, PASS + PASS, '{"status": "fix", "items": []}'):
            self.assertEqual(self._run(FakeSend(reply), FakeLedger()), ps.Skipped("bad_reply"))

    def test_ledger_charge_failure_skipped(self):
        ledger = FakeLedger(charge_error=OSError("disk"))
        self.assertEqual(self._run(FakeSend(), ledger), ps.Skipped("ledger"))

    def test_bad_input_skipped_no_send(self):
        send, ledger = FakeSend(), FakeLedger()
        self.assertEqual(ps.run(None, "", "", "", send=send, ledger=ledger), ps.Skipped("input"))
        self.assertEqual((send.calls, ledger.asked), ([], []))

    def test_counters_only_numbers_no_text(self):
        self._run(FakeSend(), FakeLedger())
        self._run(FakeSend(error=RuntimeError(SECRET)), FakeLedger())
        self._run(FakeSend(), FakeLedger(allow=False))
        c = ps.COUNTERS
        self.assertEqual((c["calls"], c["skipped:send"], c["skipped:envelope"]), (2, 1, 1))
        self.assertEqual(c["tokens_out"], len(PASS) + 1200)
        self.assertGreater(c["tokens_in"], 0)
        self.assertGreater(c["usd"], 0)
        self.assertTrue(all(type(v) in (int, float) for v in c.values()))
        self.assertNotIn(SECRET, repr(c))
        self.assertTrue(set(c) <= {"calls", "tokens_in", "tokens_out", "usd"}
                        | {"skipped:" + r for r in ("input", "envelope", "send", "timeout", "bad_reply", "ledger")})


OWNED_SPEC = ("GOAL: x\nOwned files:\n  scripts/a.py\n  tests/test_a.py\n  tests/test_b.py (impact)\n"
              "  build/reports/X1.md (new)\nREPORT: build/reports/X1.md\n")
OWNED_LINE = "Owned files: scripts/a.py, tests/test_a.py (new), build/reports/X1.md (new). Anything else -> STOP (C2).\n"
LANE_NOTE = "build/reports/X1.md (lane report; gitignored, so git cannot list it)"  # the conveyor's stat line


class OwnedCheckTest(unittest.TestCase):
    """PRESCREENIMPACT1: check 3 lets (impact) owned files and the lane report stay unchanged; never loosens."""

    def _run(self, spec, stat, report="rep", reply=PASS):
        return ps.run(spec, report, stat, "chain_verify: ok", send=FakeSend(reply), ledger=FakeLedger())

    def test_neg_changed_file_outside_owned_still_fails(self):
        for spec in (OWNED_SPEC, OWNED_LINE):
            got = self._run(spec, "scripts/a.py\ntests/test_a.py\nscripts/other.py\n" + LANE_NOTE)
            self.assertEqual(got.status, "fix")
            self.assertEqual(got.items, (("3. owned_files (deterministic)", "changed, not owned: scripts/other.py"),))

    def test_neg_unchanged_noncode_owned_without_reason_fails(self):
        spec = OWNED_SPEC.replace("  scripts/a.py\n", "  scripts/a.py\n  docs/notes.md\n")
        got = self._run(spec, "scripts/a.py\n" + LANE_NOTE)
        self.assertEqual(got.status, "fix")
        self.assertEqual(got.items[-1][1], "owned, unchanged, no UNTOUCHED OWNED line: docs/notes.md; "
                                           "owned, unchanged, no UNTOUCHED OWNED line: tests/test_a.py")
        reason = "UNTOUCHED OWNED: docs/notes.md - nothing to say\nUNTOUCHED OWNED: tests\\test_a.py - covered"
        self.assertEqual(self._run(spec, "scripts/a.py", report=reason), ps.Verdict("pass", ()))
        # a reason line for another path does not clear it
        self.assertEqual(self._run(spec, "scripts/a.py\ntests/test_a.py", report="UNTOUCHED OWNED: x.md").status, "fix")

    def test_impact_owned_unchanged_passes(self):
        self.assertEqual(self._run(OWNED_SPEC, "scripts/a.py\ntests/test_a.py\n" + LANE_NOTE), ps.Verdict("pass", ()))
        self.assertEqual(self._run(OWNED_SPEC, "scripts\\a.py | 3 ++-\ntests\\test_a.py | 1 +\n 2 files changed"),
                         ps.Verdict("pass", ()))
        self.assertEqual(ps.owned_check(OWNED_SPEC, "", "scripts/a.py\ntests/test_a.py\ntests/test_b.py"), [])

    def test_own_report_path_unchanged_passes(self):
        for spec in (OWNED_SPEC, OWNED_LINE):
            self.assertEqual(ps.owned_check(spec, "", "scripts/a.py\ntests/test_a.py"), [])
            self.assertEqual(ps.owned_check(spec, "", "scripts/a.py\ntests/test_a.py\n" + LANE_NOTE), [])

    def test_neg_only_an_untouched_owned_line_is_a_reason(self):  # CLREV-PS F1a
        for line in ("FILES: scripts/a.py, tests/test_a.py", "tests/test_a.py - no change needed", "UNTOUCHED: tests/test_a.py",
                     "OWNED: tests/test_a.py"):
            with self.subTest(line):
                self.assertEqual(ps.owned_check(OWNED_SPEC, line, "scripts/a.py"),
                                 ["owned, unchanged, no UNTOUCHED OWNED line: tests/test_a.py"])

    def test_neg_other_report_needs_the_conveyor_note(self):  # CLREV-PS F1b
        for note in ("", " | 3 +++", " (new)", " (lane report)"):
            with self.subTest(note):
                self.assertEqual(ps.owned_check(OWNED_LINE, "", "scripts/a.py\ntests/test_a.py\nbuild/reports/OTHER.md" + note),
                                 ["changed, not owned: build/reports/OTHER.md"])

    def test_neg_reason_must_name_the_whole_path(self):  # CLREV-PS F2
        spec = "Owned files: scripts/a.py, tests/a.py, CLAUDE.md.\n"
        missing = [f"owned, unchanged, no UNTOUCHED OWNED line: {p}" for p in ("tests/a.py", "claude.md")]
        for named in ("jarvis/tests/a.py", "jarvis\\tests\\a.py", "tests/a.pyi", "tests/a.py.json", "xtests/a.py", "docs/CLAUDE.md",
                      "MYCLAUDE.md", "/tests/a.py", "tests/", "none", ""):
            with self.subTest(named):
                self.assertEqual(ps.owned_check(spec, f"UNTOUCHED OWNED: {named} - x", "scripts/a.py"), missing)

    def test_neg_path_in_the_why_is_no_reason(self):
        for why in (" - same as tests/b.py", " (see tests/b.py)", ": tests/b.py covers it", " \u2014 tests/b.py", "\u2014tests/b.py",
                    " not created, tests/b.py has it", " (see (x) tests/b.py)", " (tests/b.py covers it", " -- tests/b.py"):
            with self.subTest(ascii(why)):
                self.assertEqual(ps.owned_check("Owned files: tests/a.py, tests/b.py\n", "UNTOUCHED OWNED: tests/a.py" + why, ""),
                                 ["owned, unchanged, no UNTOUCHED OWNED line: tests/b.py"])

    def test_reason_line_forms(self):
        spec = "Owned files: tests/a.py, dev/pack/, tests/x*.py\n"
        for named in ("tests/a.py, dev/pack/, tests/x*.py - why", "tests/a.py (why), dev/pack/* (why), tests/x*.py",
                      "`tests\\A.py`; ./dev/pack/ and tests/x*.py: why", "tests/a.py,dev/pack/,tests/x*.py\u2014why",
                      "** tests/a.py dev/pack/ ve tests/x*.py not created (why)", " - tests/a.py, dev/pack/, tests/x*.py."):
            with self.subTest(ascii(named)):
                self.assertEqual(ps.owned_check(spec, "- UNTOUCHED OWNED:" + named, ""), [])

    def test_unknown_owned_list_changes_nothing(self):
        for spec in ("spec", "Owned files: none.", "Owned files:\nscripts/a.py", SECRET):
            self.assertIsNone(ps.owned_check(spec, "", "scripts/z.py"))
            self.assertEqual(self._run(spec, "scripts/z.py", reply=FIX), ps.parse(FIX))

    def test_model_items_kept_and_capped(self):
        one = {"check": "c", "detail": "d"}
        full = json.dumps({"status": "fix", "items": [one] * ps.MAX_ITEMS})
        got = self._run(OWNED_SPEC, "scripts/a.py\ntests/test_a.py\nz.py", reply=full)
        self.assertEqual(len(got.items), ps.MAX_ITEMS)
        self.assertEqual(got.items[:-1], (("c", "d"),) * (ps.MAX_ITEMS - 1))
        self.assertEqual(got.items[-1][0], "3. owned_files (deterministic)")
        self.assertEqual(self._run(OWNED_SPEC, "scripts/a.py\ntests/test_a.py\nz.py", reply=FIX).items[0],
                         ("owned_files", "tests/x.py not owned"))
        long = "scripts/a.py\ntests/test_a.py\n" + "\n".join(f"scripts/extra_{i:03}.py" for i in range(40))
        detail = self._run(OWNED_SPEC, long).items[-1][1]
        self.assertTrue(len(detail) <= ps.DETAIL_MAX and detail.endswith(ps.CUT))


# PRESCREENIMPACT1FIX: the Owned-files lines of two real fix prompts (CLREV-PRESCREENIMPACT1 F1)
BROKER_FIX = ("Owned files: scripts/conveyor_api.py, tests/test_conveyor_api_envelopes.py (new), "
              "scripts/test_durations.d/APIBROKER2.json (new) - they exist in your stack base 5d206f8; "
              "build/reports/APIBROKER2FIX.md (new). Anything else -> STOP (C2). Do NOT edit scripts/test_durations.json.\n")
REPLAY_FIX = ("Owned files: tests/test_n6_replay.py (new), build/reports/N6-REPLAY1FIX3.md (new). Stack-only grant "
              "(do not edit): scripts/n6_replay.py (new), scripts/test_durations.json. Anything else -> STOP (C2).\n")


class OwnedParseTest(unittest.TestCase):
    """PRESCREENIMPACT1FIX: every path of an owned entry counts; prose and text after "Anything else" never do."""

    def test_broker_fix_shape_passes(self):  # the report after a dash note is owned, not "changed, not owned"
        stat = ("scripts/conveyor_api.py\ntests/test_conveyor_api_envelopes.py\nscripts/test_durations.d/APIBROKER2.json\n"
                "build/reports/APIBROKER2FIX.md (lane report; gitignored, so git cannot list it)")
        self.assertEqual(ps.owned_check(BROKER_FIX, "", stat), [])
        self.assertEqual(ps.owned_check(BROKER_FIX, "", stat.replace("(lane report;", "|")), [])

    def test_replay_fix_shape_passes(self):  # stack-grant paths may change and are never required
        stat = "tests/test_n6_replay.py\nscripts/n6_replay.py\nscripts/test_durations.json\n"
        self.assertEqual(ps.owned_check(REPLAY_FIX, "", stat), [])
        self.assertEqual(ps.owned_check(REPLAY_FIX, "", "tests/test_n6_replay.py"), [])

    def test_neg_text_after_anything_else_not_owned(self):
        got = ps.owned_check(BROKER_FIX, "", "scripts/conveyor_api.py\ntests/test_conveyor_api_envelopes.py\n"
                             "scripts/test_durations.d/APIBROKER2.json\nscripts/test_durations.json")
        self.assertEqual(got, ["changed, not owned: scripts/test_durations.json"])
        got = ps.owned_check(REPLAY_FIX, "", "tests/test_n6_replay.py\nscripts/other.py")
        self.assertEqual(got, ["changed, not owned: scripts/other.py"])

    def test_neg_prose_tokens_not_owned(self):
        spec = "Owned files: scripts/a.py (e.g. jarvis.memory and/or tests.test_x, see C1/C2; sha 5d206f8).\n"
        self.assertEqual(ps._owned(spec), ({"scripts/a.py": False}, set()))
        self.assertEqual(ps.owned_check(spec, "", "scripts/a.py"), [])
        self.assertIsNone(ps._owned("Owned files: none - e.g. and/or (C2).\n"))

    def test_neg_absolute_path_not_owned(self):  # an absolute token is never an owned (repo-relative) path
        for tok in ("/etc/passwd.py", "//srv/share/x.py", "\\abs\\x.py", "(`/scripts/b.py`)", ".//etc/x.py", "/tests/*.py"):
            with self.subTest(tok):
                spec = f"Owned files: scripts/a.py, {tok}.\n"
                self.assertEqual(ps._owned(spec), ({"scripts/a.py": False}, set()))
                self.assertEqual(ps.owned_check(spec, "", "scripts/a.py"), [])
                self.assertIsNone(ps._owned(f"Owned files: {tok}\n"))
        # it does not own the relative path of the same name either
        self.assertEqual(ps.owned_check("Owned files: scripts/a.py, /scripts/b.py.\n", "", "scripts/a.py\nscripts/b.py"),
                         ["changed, not owned: scripts/b.py"])

    def test_neg_bare_slash_and_dot_names_not_owned(self):  # "a / b", ".py files" and "x/.hidden" name no file
        spec = "Owned files: scripts/a.py / tests/b.py (.py and .md only, jarvis/.hidden).\n"
        self.assertEqual(ps._owned(spec), ({"scripts/a.py": False, "tests/b.py": False}, set()))

    def test_neg_whitespace_only_line_ends_the_list(self):
        self.assertEqual(ps._owned("Owned files:\n  scripts/a.py\n  \n  scripts/b.py\n"), ({"scripts/a.py": False}, set()))

    def test_neg_impact_before_any_path_marks_nothing(self):
        spec = "Owned files: (impact) scripts/a.py\n"
        self.assertEqual(ps._owned(spec), ({"scripts/a.py": False}, set()))
        self.assertEqual(ps.owned_check(spec, "", ""), ["owned, unchanged, no UNTOUCHED OWNED line: scripts/a.py"])

    def test_neg_non_md_file_under_reports_still_required(self):  # only a *.md there is the lane report
        self.assertEqual(ps.owned_check("Owned files: scripts/a.py, build/reports/x.json\n", "", "scripts/a.py"),
                         ["owned, unchanged, no UNTOUCHED OWNED line: build/reports/x.json"])

    def test_glob_directory_segment(self):  # 'tests/*/*' is a glob, not the literal directory 'tests/*/'
        spec = "Owned files: tests/*/*\n"
        self.assertEqual(ps.owned_check(spec, "", "tests/x/y.py"), [])
        self.assertEqual(ps.owned_check(spec, "", "tests/x/y.py\ntests/x/z/y.py"), ["changed, not owned: tests/x/z/y.py"])

    def test_impact_marks_its_own_path(self):
        spec = "Owned files: scripts/a.py, tests/test_a.py (impact) - see docs/b.md (impact); CLAUDE.md.\n"
        self.assertEqual(ps._owned(spec)[0], {"scripts/a.py": False, "tests/test_a.py": True,
                                              "docs/b.md": True, "claude.md": False})
        self.assertEqual(ps.owned_check(spec, "", "scripts\\A.py\nCLAUDE.md"), [])  # backslash and case

    def test_impact_mark_inside_a_longer_bracket(self):  # CLREV-PS F3
        for note in ("(impact)", "(impact, new)", "(new, impact)", "(impact; conveyor)", "( Impact )", "(new)(impact)",
                     "(new) (impact)", "(new; impact, conveyor)"):
            for gap in (" ", ""):
                with self.subTest(note + gap):
                    spec = f"Owned files: scripts/a.py, tests/b.py{gap}{note}, tests/c.py.\n"
                    self.assertEqual(ps._owned(spec)[0], {"scripts/a.py": False, "tests/b.py": True, "tests/c.py": False})

    def test_neg_bracket_without_an_impact_item_marks_nothing(self):
        for note in ("(new)", "(no impact)", "(no-impact)", "(impactful)", "(impact unknown)", "(not an impact, new)",
                     "impact", "(new), impact", "(impact"):  # an unclosed bracket is no mark
            with self.subTest(note):
                self.assertEqual(ps._owned(f"Owned files: scripts/a.py, tests/b.py {note}\n")[0],
                                 {"scripts/a.py": False, "tests/b.py": False})

    def test_neg_bracket_inside_a_path_never_splits_it(self):  # a split "dev/(x)/y.py" would own all of dev/
        for path in ("dev/(x)/y.py", "dev/(impact)/y.py", "docs/foo(1).md", "docs/foo(impact).md", "dev/x(impact)/y.py",
                     "dev\\(impact)\\y.py", "dev/(impact)y.py"):
            with self.subTest(path):
                spec = f"Owned files: scripts/a.py, {path}\n"
                self.assertEqual(ps._owned(spec)[0], {"scripts/a.py": False, path.replace("\\", "/"): False})
                self.assertEqual(ps.owned_check(spec, "", f"scripts/a.py\n{path}\ndev/evil.py"), ["changed, not owned: dev/evil.py"])

    def test_neg_bracket_right_after_a_slash_is_no_mark(self):  # "dev/" + a mark would own all of dev/
        spec = "Owned files: scripts/a.py, dev/(impact)\n"
        self.assertNotIn("dev/*", ps._owned(spec)[0])
        self.assertIn("changed, not owned: dev/evil.py", ps.owned_check(spec, "", "scripts/a.py\ndev/evil.py"))

    def test_neg_bracket_naming_a_path_marks_nothing(self):
        self.assertEqual(ps._owned("Owned files: scripts/a.py (tests/b.py, impact)\n")[0],
                         {"scripts/a.py": False, "tests/b.py": False})

    def test_path_inside_a_bracket_is_owned(self):
        self.assertEqual(ps._owned("Owned files: scripts/a.py (with tests/b.py, new), tests/c.py\n")[0],
                         {"scripts/a.py": False, "tests/b.py": False, "tests/c.py": False})

    def test_directory_and_glob_entries(self):
        spec = "Owned files: dev/face_pack/, tests/test_x*.py, `./scripts/a.py`, .claude/settings.json.\n"
        self.assertEqual(ps.owned_check(spec, "", "dev/face_pack/build.py\ntests/test_x_y.py\nscripts/a.py\n"
                                        ".claude/settings.json"), [])
        # neg: a glob never crosses '/', a lane-report note is no pass for a non-report path, «» quotes are stripped
        self.assertEqual(ps.owned_check(spec, "", "dev/face_pack/build.py\ntests/test_x/evil.py\nscripts/a.py\n"
                                        ".claude/settings.json\nscripts/evil.py (lane report; x)"),
                         ["changed, not owned: scripts/evil.py", "changed, not owned: tests/test_x/evil.py",
                          "owned, unchanged, no UNTOUCHED OWNED line: tests/test_x*.py"])
        self.assertEqual(ps.owned_check("Owned files: «scripts/a.py», “tests/b.py”", "", "scripts/a.py\ntests/b.py"), [])
        self.assertEqual(ps.owned_check(spec, "", "dev/face_qa/x.py\ntests/test_x_y.py\nscripts/a.py\n.claude/settings.json"),
                         ["changed, not owned: dev/face_qa/x.py", "owned, unchanged, no UNTOUCHED OWNED line: dev/face_pack/*"])

    def test_neg_unchanged_second_path_still_required(self):  # the fix also tightens: a dropped path was never checked
        got = ps.owned_check(BROKER_FIX, "", "scripts/conveyor_api.py\ntests/test_conveyor_api_envelopes.py")
        self.assertEqual(got, ["owned, unchanged, no UNTOUCHED OWNED line: scripts/test_durations.d/apibroker2.json"])
        reason = "UNTOUCHED OWNED: scripts/test_durations.d/APIBROKER2.json - in the stack base"
        self.assertEqual(ps.owned_check(BROKER_FIX, reason, "scripts/conveyor_api.py\ntests/test_conveyor_api_envelopes.py"), [])

    def test_run_gate_verdict_on_real_shapes(self):
        run = OwnedCheckTest._run
        stat = "scripts/conveyor_api.py\ntests/test_conveyor_api_envelopes.py\nscripts/test_durations.d/APIBROKER2.json"
        self.assertEqual(run(self, BROKER_FIX, stat), ps.Verdict("pass", ()))
        self.assertEqual(run(self, REPLAY_FIX, "tests/test_n6_replay.py\nscripts/n6_replay.py"), ps.Verdict("pass", ()))


class StaticTest(unittest.TestCase):
    def test_no_network_subprocess_or_environment(self):
        tree = ast.parse(_SRC.read_text(encoding="utf-8"))
        banned = {"socket", "ssl", "http", "urllib", "requests", "httpx", "asyncio", "subprocess", "os"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertFalse({a.name.split(".")[0] for a in node.names} & banned)
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn((node.module or "").split(".")[0], banned)
                self.assertNotEqual(node.level, 1)  # no relative import of a sibling broker
            elif isinstance(node, ast.Name | ast.Attribute):
                self.assertNotIn(getattr(node, "id", None) or node.attr, {"environ", "getenv", "putenv"})


class BrokerCompatTest(unittest.TestCase):
    """The request fits APIBROKER2's broker: same envelope name, price row and text-argument shape."""

    def test_matches_conveyor_api(self):
        src = _ROOT / "scripts" / "conveyor_api.py"
        spec = importlib.util.spec_from_file_location("conveyor_api_prescreen_compat", src)
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
        self.assertIn(ps.ENVELOPE, api.ENVELOPE_LIMITS)
        self.assertEqual(api.PRICES[ps.MODEL], (ps.PRICE_IN, ps.PRICE_OUT))
        req = ps.build("s", "r", "d", "p")
        api._text_args(req.system, list(req.messages), req.max_tokens)  # raises ApiRefused on misfit


# PRESCREENSONNET1: T2 pre-screens on Sonnet, one Haiku retry on a broker (budget) refusal
from unittest import mock  # noqa: E402

from tests import test_conveyor as _tc  # noqa: E402 - the gate fixture (temp dirs, faked credential/network/clock)
from tests import test_conveyor_api_credits as _cred  # noqa: E402 - the broker fixture (temp root, fake post)

HAIKU, SONNET, FABLE = "claude-haiku-5-5", "claude-sonnet-5-5", "claude-fable-5-2"
NOT_T2 = ("T1", "T0", None, {}.get("tier"), "t2", " T2", "T2 ", "T2\n", "T2\x00", "Ｔ2", "", 2, 2.0, True,
          b"T2", ["T2"], ("T2",), {"T2": 1}, *adversarial.HOSTILE_TEXT, *adversarial.HOSTILE_NUMBERS)


class Budget(Exception):
    pass


class TierSend(FakeSend):
    """FakeSend whose Sonnet calls raise `sonnet_error` (the broker's refusal); Haiku calls reply as usual."""

    def __init__(self, sonnet_error, reply=PASS):
        super().__init__(reply)
        self.sonnet_error = sonnet_error

    def __call__(self, req):
        self.calls.append(req)
        if req.model == SONNET:
            raise self.sonnet_error
        return self.reply


def _only_new_tests(cls, base):  # the reused fixture's own tests run in their own module, not again here
    for name in dir(base):
        if name.startswith("test") and callable(getattr(base, name)) and name not in vars(cls):
            setattr(cls, name, None)
    return cls


class TierTest(unittest.TestCase):
    def test_t2_selects_sonnet(self):  # acceptance: T2 -> Sonnet; input contract: exactly "T2"
        self.assertEqual(ps.model_for("T2"), SONNET)
        self.assertEqual(ps.MODEL_T2, SONNET)

    def test_anything_else_selects_haiku(self):  # input contract: T1, missing, "t2", non-str -> Haiku
        adversarial.each(self, NOT_T2, lambda v: self.assertEqual(ps.model_for(v), HAIKU))

    def test_no_fable_and_prices_match_broker(self):  # protection: no Fable over the API; credit rules unchanged
        self.assertNotIn("fable", ps.MODEL_T2.lower())
        self.assertFalse([m for m in ps.PRICES if "fable" in m.lower()])
        src = _ROOT / "scripts" / "conveyor_api.py"
        spec = importlib.util.spec_from_file_location("conveyor_api_prescreen_tier", src)
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
        self.assertEqual({m: api.PRICES[m] for m in ps.PRICES}, ps.PRICES)
        req = ps.build("s", "r", "d", "p", ps.MODEL_T2)
        self.assertEqual(req.model, SONNET)
        api._text_args(req.system, list(req.messages), req.max_tokens)  # the broker's shape, unchanged

    def test_build_refuses_unknown_model(self):  # negative: Fable / unknown / non-str model never reaches send
        bad = (FABLE, "claude-opus-5-5", "CLAUDE-HAIKU-5-5", "", None, 1, b"claude-haiku-5-5", [HAIKU],
               *adversarial.HOSTILE_TEXT)

        def check(m):
            self.assertEqual(ps.build("s", "r", "d", "p", m), ps.Refused("bad_input"))
            send = FakeSend()
            self.assertEqual(ps.run("s", "r", "d", "p", send=send, ledger=FakeLedger(), model=m), ps.Skipped("input"))
            self.assertEqual(send.calls, [])
        adversarial.each(self, bad, check)

    def test_default_request_byte_identical(self):  # acceptance: a default call (no tier) is today's request
        import dataclasses
        import hashlib
        req = ps.build("spec", "rep", "stat", "pre")
        digest = hashlib.sha256(json.dumps(dataclasses.asdict(req)).encode()).hexdigest()
        # PRESCREENIMPACT1: SYSTEM check 3 reworded (base 01ce898 was 5e35b2cf...97e72e)
        self.assertEqual(digest, "e25e95c22c6c0ca82f93bb6786e058a6d6f8f48521ddef3446139fa4f13cc436")
        self.assertEqual(req, ps.build("spec", "rep", "stat", "pre", ps.MODEL))
        send = FakeSend()
        ps.run("spec", "rep", "stat", "pre", send=send, ledger=FakeLedger())
        self.assertEqual(send.calls, [req])
        send = FakeSend()
        ps.run_tier("spec", "rep", "stat", "pre", tier="T1", send=send, ledger=FakeLedger(), budget_error=Budget)
        self.assertEqual(send.calls, [req])


class RunTierTest(unittest.TestCase):
    def tier(self, tier, send, ledger=None, **kw):
        self.ledger = FakeLedger() if ledger is None else ledger
        return ps.run_tier("s", "r", "d", "p", tier=tier, send=send, ledger=self.ledger, **kw)

    def test_t2_sends_sonnet_at_sonnet_price(self):  # acceptance: T2 -> Sonnet request
        send = FakeSend()
        self.assertEqual(self.tier("T2", send, budget_error=Budget), (ps.Verdict("pass", ()), None))
        [req] = send.calls
        self.assertEqual(req, ps.build("s", "r", "d", "p", SONNET))
        n = len(json.dumps([req.system, list(req.messages)]).encode("utf-8"))
        self.assertEqual(self.ledger.asked, [("prescreen", ps._usd(n, ps.MAX_TOKENS, SONNET))])
        self.assertEqual(self.ledger.charged, [("prescreen", n, len(PASS), ps._usd(n, len(PASS), SONNET))])

    def test_other_tiers_send_haiku(self):  # acceptance: T1, missing, "t2", non-str -> Haiku
        def check(v):
            send = FakeSend()
            self.assertEqual(self.tier(v, send, budget_error=Budget), (ps.Verdict("pass", ()), None))
            self.assertEqual([r.model for r in send.calls], [HAIKU])
        adversarial.each(self, NOT_T2, check)

    def test_budget_refusal_retries_once_on_haiku(self):  # acceptance: Sonnet budget refusal -> one Haiku retry
        send = TierSend(Budget("budget: daily stop reached"))
        self.assertEqual(self.tier("T2", send, budget_error=Budget),
                         (ps.Verdict("pass", ()), "budget: daily stop reached"))
        self.assertEqual([r.model for r in send.calls], [SONNET, HAIKU])
        self.assertEqual(len(self.ledger.charged), 2)  # every attempt is booked, as today

    def test_haiku_refusal_after_fallback_is_final(self):  # negative: exactly ONE retry
        send = FakeSend(error=Budget("cut switch"))
        self.assertEqual(self.tier("T2", send, budget_error=Budget), (ps.Skipped("send"), "cut switch"))
        self.assertEqual([r.model for r in send.calls], [SONNET, HAIKU])

    def test_non_budget_failure_no_retry(self):  # acceptance: a non-budget failure gives no retry
        for err in (RuntimeError("http 500"), OSError("net"), ValueError("x"), KeyboardInterrupt(), Exception()):
            with self.subTest(err=repr(err)):
                send = TierSend(err)
                self.assertEqual(self.tier("T2", send, budget_error=Budget), (ps.Skipped("send"), None))
                self.assertEqual([r.model for r in send.calls], [SONNET])

    def test_other_outcomes_no_retry(self):  # negative: bad reply, non-str reply, envelope, no budget class
        for label, send, ledger, kw, want, calls in (
                ("bad reply", FakeSend("nope"), None, {"budget_error": Budget}, ps.Skipped("bad_reply"), 1),
                ("non-str reply", FakeSend(b"{}"), None, {"budget_error": Budget}, ps.Skipped("send"), 1),
                ("envelope", FakeSend(), FakeLedger(allow=False), {"budget_error": Budget}, ps.Skipped("envelope"), 0),
                ("no budget class", TierSend(Budget("b")), None, {}, ps.Skipped("send"), 1)):
            with self.subTest(label):
                self.assertEqual(self.tier("T2", send, ledger, **kw), (want, None))
                self.assertEqual(len(send.calls), calls)

    def test_reason_is_capped(self):  # negative: a hostile refusal text never grows the event
        def check(text):
            _, reason = self.tier("T2", TierSend(Budget(text)), budget_error=Budget)
            self.assertEqual(reason, str(Budget(text))[:120])
            self.assertLessEqual(len(reason), 120)
        adversarial.each(self, ("x" * 5000, *adversarial.HOSTILE_TEXT), check)


class LedgerRowTest(_cred.Base):  # the real broker, a temp root and a fake post: no network
    def setUp(self):
        super().setUp()
        self.snap()
        self.reply = (200, json.dumps({"content": [{"type": "text", "text": PASS}],
                                       "usage": {"input_tokens": 10, "output_tokens": 5}}).encode())

    def broker(self, req):
        return _cred.api.send(ps.ENVELOPE, req.model, req.system, list(req.messages), req.max_tokens, root=self.root,
                              clock=lambda: _cred.NOW, reader=self.reader, post=self.post)

    def test_t2_row_names_sonnet(self):  # acceptance: the ledger row names the model used; no new purpose
        got = ps.run_tier("s", "r", "d", "p", tier="T2", send=self.broker, ledger=FakeLedger(),
                          budget_error=_cred.api.ApiRefused)
        self.assertEqual(got, (ps.Verdict("pass", ()), None))
        self.assertEqual({(r["purpose"], r["model"]) for r in self.rows()}, {("prescreen", SONNET)})  # every row the broker books

    def test_fallback_row_names_haiku(self):  # acceptance: after a broker refusal the row names Haiku
        def send(req):
            if req.model == SONNET:
                raise _cred.api.ApiRefused("budget: prescreen envelope")
            return self.broker(req)
        got = ps.run_tier("s", "r", "d", "p", tier="T2", send=send, ledger=FakeLedger(),
                          budget_error=_cred.api.ApiRefused)
        self.assertEqual(got, (ps.Verdict("pass", ()), "budget: prescreen envelope"))
        self.assertEqual({(r["purpose"], r["model"]) for r in self.rows()}, {("prescreen", HAIKU)})  # every row the broker books

    def test_default_row_names_haiku(self):
        ps.run_tier("s", "r", "d", "p", tier="T1", send=self.broker, ledger=FakeLedger(),
                    budget_error=_cred.api.ApiRefused)
        self.assertEqual({(r["purpose"], r["model"]) for r in self.rows()}, {("prescreen", HAIKU)})  # every row the broker books


class GateFallbackTest(_tc.TestPrescreenGate):  # the conveyor fixture: temp dirs, faked credential/network/clock
    def spy(self, sonnet_error):
        api, self.models = _tc.conveyor.conveyor_api, []

        def send(purpose, model, system, messages, max_tokens):
            self.models.append((purpose, model))
            if model == SONNET:
                raise sonnet_error
            return PASS
        p = mock.patch.object(api, "send", send)
        p.start()
        self.addCleanup(p.stop)
        self.ready()  # the fixture's own (T1) slice, screened on Haiku through the spy
        self.models.clear()
        [src] = self.entry("SRC")
        return src

    def gate(self, src, tier, ap):
        s = dict(src, tier=tier) if tier is not None else {k: v for k, v in src.items() if k != "tier"}
        return self.c.prescreen_gate(s, "SRC", "a" * 40, None, ["scripts/a.py"], "e" * 40, ap, set(), {})

    def test_gate_t2_budget_refusal_falls_back(self):  # acceptance: one Haiku retry + prescreen_fallback event
        api = _tc.conveyor.conveyor_api
        src, ap = self.spy(api.ApiRefused("budget: day cap")), {}
        self.assertIsNone(self.gate(src, "T2", ap))
        self.assertEqual(self.models, [("prescreen", SONNET), ("prescreen", HAIKU)])
        [e] = self.ev("prescreen_fallback")
        self.assertEqual((e["src"], e["model"], e["reason"]), ("SRC", HAIKU, "budget: day cap"))
        [d] = ap["prescreen"]["days"].values()
        self.assertEqual((d["runs"], d["pass"]), (1, 1))

    def test_gate_t2_other_failure_no_retry(self):  # acceptance: a non-budget failure gives no retry
        api = _tc.conveyor.conveyor_api
        src, ap = self.spy(api.ApiError("http 500")), {}
        self.gate(src, "T2", ap)
        self.assertEqual(self.models, [("prescreen", SONNET)])
        self.assertEqual(self.ev("prescreen_fallback"), [])
        [d] = ap["prescreen"]["days"].values()
        self.assertEqual(d["skipped:send"], 1)

    def test_gate_non_t2_stays_haiku(self):  # input contract: T1, missing, "t2", non-str from backlog.json
        api = _tc.conveyor.conveyor_api
        src = self.spy(api.ApiRefused("budget: day cap"))
        for tier in ("T1", None, "t2", 2, ["T2"]):
            with self.subTest(tier=tier):
                self.models.clear()
                self.gate(src, tier, {})
                self.assertEqual(self.models, [("prescreen", HAIKU)])
        self.assertEqual(self.ev("prescreen_fallback"), [])


_only_new_tests(GateFallbackTest, _tc.TestPrescreenGate)


if __name__ == "__main__":
    unittest.main()
