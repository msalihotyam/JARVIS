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


if __name__ == "__main__":
    unittest.main()
