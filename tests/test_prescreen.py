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

    def item(self, **kw):
        v = ps.parse(json.dumps({"status": "fix", "items": [{"check": "c", "detail": "d", **kw}]}))
        self.assertIsInstance(v, ps.Verdict)
        return v.items

    def test_neg_a_reply_without_the_file_key_is_still_good(self):  # PRESREPORT2
        self.assertEqual(self.item(), (("c", "d"),))
        self.assertEqual(self.item(file="build/reports/SRC.md"), (("c", "d", "build/reports/SRC.md"),))
        self.assertEqual(self.item(file="d/" * 99 + "ab"), (("c", "d", "d/" * 99 + "ab"),))  # 200 characters
        self.assertIn('plus optionally the key "file"', ps.SYSTEM)
        only_file = json.dumps({"status": "fix", "items": [{"check": "c", "file": "a.py"}]})
        self.assertEqual(ps.parse(only_file), ps.Refused("bad_reply"))  # it never stands in for a needed key

    def test_neg_a_strange_path_counts_as_no_file(self):  # PRESREPORT2
        for f in ("build/reports/../x.md", "..", "a..b.md", "C:/x.md", "C:x.md", "build\\reports\\SRC.md", "/build/x.md",
                  "//host/x.md", "build//x.md", "build/reports/", "", " ", "a b.md", "a.md\n", "a\x00.md", "ç.md", "\ud800",
                  "{SRC}.md", "a.md, b.md", "d/" * 99 + "abc", None, 1, True, ["a.md"], {"a.md": 1}):
            with self.subTest(file=repr(f)[:60]):
                self.assertEqual(self.item(file=f), (("c", "d"),))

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


ROW_FILES = ["scripts/a.py", "tests/test_a.py", "build/reports/X1.md"]  # a backlog row's "files" list
LANE_NOTE = "build/reports/X1.md (lane report; gitignored, so git cannot list it)"  # the conveyor's stat line


class OwnedCheckTest(unittest.TestCase):
    """PRESCREENIMPACT1RLFIX3: check 3 knows the owned files from the backlog row only; its one alarm is a changed
    file outside them."""

    def _run(self, files, stat, spec="spec", report="rep", reply=PASS, tier="T1"):
        return ps.run_tier(spec, report, stat, "chain_verify: ok", tier=tier, send=FakeSend(reply), ledger=FakeLedger(),
                           files=files)[0]

    def test_neg_changed_file_outside_the_row_fails(self):
        for tier in ("T1", "T2"):
            with self.subTest(tier):
                got = self._run(ROW_FILES, "scripts/a.py\nscripts/other.py\n" + LANE_NOTE, tier=tier)
                self.assertEqual(got, ps.Verdict("fix", (("3. owned_files (deterministic)",
                                                          "changed, not owned: scripts/other.py"),)))

    def test_neg_alarm_also_after_the_haiku_fallback(self):
        send = TierSend(Budget("day cap"))
        got = ps.run_tier("s", "r", "scripts/other.py", "p", tier="T2", send=send, ledger=FakeLedger(), budget_error=Budget,
                          files=ROW_FILES)
        self.assertEqual([r.model for r in send.calls], [SONNET, HAIKU])
        self.assertEqual((got[0].status, got[1]), ("fix", "day cap"))

    def test_unchanged_owned_file_is_no_alarm(self):  # F1: no reason line is read, in either direction
        for report in ("rep", "UNTOUCHED OWNED FILES: tests/test_a.py (why); x.md", "NOT UNTOUCHED OWNED: tests/test_a.py was edited",
                       "Example: UNTOUCHED OWNED: tests/a.py - x"):
            with self.subTest(report):
                self.assertEqual(self._run(ROW_FILES, "scripts/a.py", report=report), ps.Verdict("pass", ()))
        self.assertEqual(ps.owned_check(ROW_FILES, ""), [])
        self.assertEqual(ps.owned_check(ROW_FILES + ["dev/pack/", "tests/x*.py"], "scripts/a.py"), [])

    def test_neg_report_text_never_clears_a_changed_file(self):
        got = self._run(ROW_FILES, "scripts/other.py", report="UNTOUCHED OWNED: scripts/other.py - x")
        self.assertEqual(got.status, "fix")

    def test_names_without_a_known_suffix_are_owned(self):  # F2
        names = [".gitignore", "LICENSE", "dev/n6/acceptance/SHA256SUMS", "a,b.py", "dev/(impact)/y.py"]
        self.assertEqual(ps.owned_check(names, "\n".join(names)), [])
        for name in names[:3]:
            with self.subTest(name):
                self.assertEqual(ps.owned_check(ROW_FILES, name), ["changed, not owned: " + name])

    def test_prompt_text_is_not_read(self):  # F2, F3: neither to own a file nor to require one
        spec = "Owned files: scripts/other.py, C:\\temp\\x.py, /tmp/, .gitignore (impact), a.py,b.py. Anything else -> STOP (C2).\n"
        self.assertEqual(self._run(ROW_FILES, "scripts/a.py", spec=spec), ps.Verdict("pass", ()))
        self.assertEqual(self._run(ROW_FILES, "scripts/other.py", spec=spec).items[-1][1], "changed, not owned: scripts/other.py")
        self.assertEqual(self._run(None, "scripts/z.py", spec=spec), ps.Verdict("pass", ()))

    def test_directory_and_star_entries(self):
        files = ["dev/pack/", "tests/test_x*.py", "docs/*"]
        self.assertEqual(ps.owned_check(files, "dev/pack/a.py\ndev/pack/sub/LICENSE\ntests/test_x_y.py\ndocs/a.md\ndocs/b/c.md"), [])
        self.assertEqual(ps.owned_check(files, "dev/packs/a.py\ndev/pack.py\ntests/test_y.py\nxdocs/a.md"),
                         ["changed, not owned: dev/pack.py", "changed, not owned: dev/packs/a.py",
                          "changed, not owned: tests/test_y.py", "changed, not owned: xdocs/a.md"])

    def test_neg_exact_entry_owns_only_itself(self):
        for path in ("scripts/a.pyi", "xscripts/a.py", "scripts/a.py/b", "a.py", "scripts"):
            with self.subTest(path):
                self.assertEqual(ps.owned_check(["scripts/a.py"], path), ["changed, not owned: " + path])
        # without a '*' the other glob marks are plain characters
        for entry, path in (("docs/a[1].md", "docs/a1.md"), ("docs/a?.md", "docs/ab.md")):
            with self.subTest(entry):
                self.assertEqual(ps.owned_check([entry], path), ["changed, not owned: " + path])
                self.assertEqual(ps.owned_check([entry], entry), [])

    def test_durations_and_reports_always_allowed(self):
        self.assertEqual(ps.owned_check(["scripts/a.py"], "scripts/test_durations.d/X1.json\nbuild/reports/OTHER.md\n" + LANE_NOTE), [])
        # neg: the shared durations file and look-alike folders are not
        for path in ("scripts/test_durations.json", "scripts/test_durations.dx/X1.json", "x/build/reports/a.md"):
            with self.subTest(path):
                self.assertEqual(ps.owned_check(["scripts/a.py"], path), ["changed, not owned: " + path])
                self.assertEqual(ps.owned_check([path], path), [])

    def test_unusable_row_list_changes_nothing(self):  # it never guesses
        for files in (None, [], "scripts/a.py", ("scripts/a.py",), {"scripts/a.py": 1}, ["scripts/a.py", None], [1], ["", " "], 7):
            with self.subTest(files=files):
                self.assertIsNone(ps.owned_check(files, "scripts/z.py"))
                self.assertEqual(self._run(files, "scripts/z.py"), ps.Verdict("pass", ()))
                self.assertEqual(self._run(files, "scripts/z.py", reply=FIX), ps.parse(FIX))

    def test_path_spelling(self):  # backslash, case, "./", blanks, doubles; stat bars and git's summary line
        files = [" scripts\\A.py ", "./tests/b.py", "./tests/b.py", "","docs/a[1].md"]
        stat = "scripts/a.py | 3 ++-\nTests\\B.py | 1 +\ndocs/a[1].md\n 3 files changed, 4 insertions(+)\n\n"
        self.assertEqual(ps.owned_check(files, stat), [])
        self.assertEqual(ps.owned_check(files, stat + "scripts/z.py | 1 +\nscripts/z.py"), ["changed, not owned: scripts/z.py"])

    def test_model_items_kept_and_capped(self):
        full = json.dumps({"status": "fix", "items": [{"check": "c", "detail": "d"}] * ps.MAX_ITEMS})
        got = self._run(ROW_FILES, "z.py", reply=full)
        self.assertEqual(got.items, (("c", "d"),) * (ps.MAX_ITEMS - 1)
                         + (("3. owned_files (deterministic)", "changed, not owned: z.py"),))
        self.assertEqual(self._run(ROW_FILES, "z.py", reply=FIX).items[0], ("owned_files", "tests/x.py not owned"))
        detail = self._run(ROW_FILES, "\n".join(f"scripts/extra_{i:03}.py" for i in range(40))).items[-1][1]
        self.assertTrue(len(detail) <= ps.DETAIL_MAX and detail.endswith(ps.CUT))

    def test_neg_skipped_stays_skipped(self):
        for tier in ("T1", "T2"):
            self.assertEqual(self._run(ROW_FILES, "z.py", reply="nope", tier=tier), ps.Skipped("bad_reply"))

    def test_none_diff_stat(self):  # PK2PRUNE1: no public function raises
        for stat in (None, b"scripts/a.py", 7, ["scripts/a.py"]):
            with self.subTest(stat=stat):
                self.assertIsNone(ps.owned_check(ROW_FILES, stat))
                self.assertEqual(self._run(ROW_FILES, stat), ps.Skipped("input"))


class AskOwnedTest(unittest.TestCase):
    """PK2PRUNE1: the model gets check 3 only when owned_check cannot decide it."""

    def sent(self, files, tier="T1", send=None):
        send = send or FakeSend(PASS)
        ps.run_tier("s", "r", "scripts/a.py", "p", tier=tier, send=send, ledger=FakeLedger(), budget_error=Budget,
                    files=files)
        return [(r.model, r.system) for r in send.calls]

    def test_owned_files_not_asked(self):
        self.assertEqual(self.sent(ROW_FILES), [(HAIKU, ps.SYSTEM_NO_OWNED)])
        self.assertEqual(self.sent(ROW_FILES, "T2"), [(SONNET, ps.SYSTEM_NO_OWNED)])
        self.assertEqual(self.sent(ROW_FILES, "T2", TierSend(Budget("day cap"))),
                         [(SONNET, ps.SYSTEM_NO_OWNED), (HAIKU, ps.SYSTEM_NO_OWNED)])

    def test_unusable_row_list_is_still_asked(self):
        for files in (None, [], ["scripts/a.py", None]):
            with self.subTest(files=files):
                self.assertEqual(self.sent(files), [(HAIKU, ps.SYSTEM)])
                self.assertEqual(self.sent(files, "T2"), [(SONNET, ps.SYSTEM)])

    def test_text_differs_by_check_three_only(self):
        want = [line.replace("five", "four") for line in ps.SYSTEM.split("\n") if not line.startswith("3. ")]
        got = ps.SYSTEM_NO_OWNED.split("\n")
        self.assertEqual(got, want)
        self.assertEqual(len(got), len(ps.SYSTEM.split("\n")) - 1)
        self.assertEqual([line[:2] for line in got if line[1:3] == ". "], ["1.", "2.", "4.", "5."])
        self.assertNotIn("owned", ps.SYSTEM_NO_OWNED)
        self.assertNotIn("five", ps.SYSTEM_NO_OWNED)

    def test_only_false_leaves_the_check_out(self):
        for ask in (True, None, 0, ""):
            with self.subTest(ask=ask):
                self.assertIs(ps.build("s", "r", "d", "p", ask_owned=ask).system, ps.SYSTEM)
        self.assertIs(ps.build("s", "r", "d", "p", ask_owned=False).system, ps.SYSTEM_NO_OWNED)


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

HAIKU, SONNET, FABLE = "claude-haiku-5-5", "claude-sonnet-5-6", "claude-fable-5-2"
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

    def test_t2_prescreen_uses_sonnet_5_6(self):  # MODEL56: the id that reaches the broker, not only the constant
        send = FakeSend()
        ps.run("s", "r", "d", "p", send=send, ledger=FakeLedger(), model=ps.model_for("T2"))
        self.assertEqual([r.model for r in send.calls], ["claude-sonnet-5-6"])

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
        bad = (FABLE, "claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5", "CLAUDE-HAIKU-5-5", "", None, 1, b"claude-haiku-5-5", [HAIKU],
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
        # PRESREPORT2: SYSTEM offers the optional key "file" (base 9b4db9d was a3882184...ce16335)
        # PRESCREENIMPACT1RLFIX3: SYSTEM check 3 reworded (base 8a8ef0d was e25e95c2...3cc436)
        self.assertEqual(digest, "8ba43dbbadbbdff4043d79f02c178486a77b91c90aab3daaa85018f37b08aa45")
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

    def test_gate_checks_the_diff_against_the_row_files(self):  # PRESCREENIMPACT1RLFIX3: the row's list, not the prompt
        api = _tc.conveyor.conveyor_api
        src = self.spy(api.ApiRefused("budget: day cap"))
        for tier in ("T1", "T2"):
            for files, want in ((["scripts/a.py"], "pass"), (["scripts/"], "pass"), (None, "pass"), (["scripts/b.py"], "fix")):
                with self.subTest(tier=tier, files=files):
                    ap = {}
                    self.gate(dict(src, files=files), tier, ap)
                    [d] = ap["prescreen"]["days"].values()
                    self.assertEqual((d["runs"], d.get(want)), (1, 1))


_only_new_tests(GateFallbackTest, _tc.TestPrescreenGate)


if __name__ == "__main__":
    unittest.main()
