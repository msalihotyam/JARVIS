"""NIGHTRUN1: scripts/night_lessons_run.py with a fake broker, a fake clock and temp dirs only."""
import ast
import contextlib
import importlib.util
import io
import json
import os
import re
import tempfile
import threading
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, deep_json, each, narrow_stdout

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"nightrun_{name}", SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


runner = _load("night_lessons_run")
nl = _load("night_lessons")
T0 = 1_800_000_000
DATE = datetime.fromtimestamp(T0, timezone.utc).strftime("%Y-%m-%d")
FINDING = "SECRETFINDINGTEXT never leaves the reports"
LESSON = "SECRETLESSONTEXT only in the LESSONS file"
LINE_RE = re.compile(r"night \d{4}-\d{2}-\d{2}: [a-z_]+ findings=\d+ requests=\d+ usd=\d+\.\d{4}")


class Refused(Exception):
    pass


BROKER_NEED = {"custom_id", "model", "messages", "max_tokens"}  # conveyor_api.submit's request check


class FakeApi:
    ApiRefused = Refused
    ROOT = Path("fake-ledger-root")

    def __init__(self, status="settled", refuse=False, spent=0.0, gate=None, faults=()):
        self.status, self.refuse, self.spent, self.gate = status, refuse, spent, gate
        self.faults = list(faults)  # raised by collect, in order, before the status replies
        self.submits, self.collects, self.months, self.requests, self.roots = [], 0, [], [], []

    def submit(self, purpose, requests, *, root=None):
        self.submits.append(purpose)
        if self.gate is not None:
            self.gate[0].set()
            self.gate[1].wait(10)
        if self.refuse:
            raise Refused("cut switch")
        for r in requests:  # the broker's schema: any other key refuses the whole batch
            if not isinstance(r, dict) or not BROKER_NEED <= set(r) <= BROKER_NEED | {"system"}:
                raise Refused("batch request: custom_id, model, messages, max_tokens[, system]")
        self.requests = list(requests)
        return "0123456789abcdef"

    def collect(self, ref, *, root=None):
        self.collects += 1
        if self.faults:
            raise self.faults.pop(0)
        reply = json.dumps({"lessons": [{"lesson": LESSON, "evidence": ["S1"], "rule_hint": "hint"}]})
        return {"status": self.status, "results": {r["custom_id"]: reply for r in self.requests}}

    def _envelope_config(self, root):
        self.roots.append(root)
        return {"night": 60.0}

    def report(self, month, *, root=None):
        self.months.append(month)
        return {"by_purpose": {"night": self.spent}}

    def main_checkout(self, here):
        raise AssertionError("tests always pass base")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.reports = self.base / "build" / "reports"
        self.reports.mkdir(parents=True)
        self.out = self.base / "build" / "orch" / "lessons"
        self.t = [T0]

    def clock(self):
        return self.t[0]

    def sleep(self, s):
        self.t[0] += s

    def put_report(self, mtime, name="CLREV-S1.md"):
        p = self.reports / name
        p.write_text(f"STATUS: BLOCKED\nBRANCH: x\nFINDINGS:\nF1 MAJOR: {FINDING}\n", encoding="utf-8")
        os.utime(p, (mtime, mtime))

    def put_state(self, state):
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "state.json").write_text(state if isinstance(state, str) else json.dumps(state),
                                             encoding="utf-8")

    def state(self):
        return json.loads((self.out / "state.json").read_text(encoding="utf-8"))

    def run_main(self, api, argv=(), lessons=nl, root=None):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = runner.main(list(argv), api=api, lessons=lessons, base=self.base, root=root,
                               clock=self.clock, sleep=self.sleep)
        return code, buf.getvalue()


class AcceptanceTest(Base):
    def test_written_run_books_state_and_one_ascii_line(self):
        self.put_report(T0 - 3600)
        api = FakeApi()
        with narrow_stdout() as stream:
            code = runner.main([], api=api, lessons=nl, base=self.base, clock=self.clock, sleep=self.sleep)
            stream.flush()
            printed = stream.buffer.getvalue().decode("cp1252")
        self.assertEqual(code, 0)
        self.assertEqual(len(api.submits), 1)
        line = printed.strip()
        self.assertRegex(line, LINE_RE)
        self.assertTrue(line.startswith(f"night {DATE}: written findings=1 requests=1 usd=0."))
        log = (self.out / "runs.log").read_bytes()
        self.assertEqual(log.decode("ascii"), line + "\n")
        self.assertEqual(self.state(), {"last_date": DATE, "last_until": T0})
        self.assertEqual(api.months, [DATE[:7]])
        lessons = [p for p in self.out.iterdir() if p.name.startswith("LESSONS_")]
        self.assertEqual(len(lessons), 1)
        self.assertIn(LESSON, lessons[0].read_text(encoding="utf-8"))
        for text in (printed, log.decode("ascii"), (self.out / "state.json").read_text()):
            self.assertNotIn("SECRET", text)

    def test_no_findings_exits_zero_and_advances(self):
        self.put_report(T0 - 2 * 86400)  # outside the default 24 h window
        api = FakeApi()
        code, out = self.run_main(api)
        self.assertEqual((code, api.submits), (0, []))
        self.assertEqual(out, f"night {DATE}: no_findings findings=0 requests=0 usd=0.0000\n")
        self.assertEqual(self.state(), {"last_date": DATE, "last_until": T0})

    def test_since_is_the_previous_until(self):
        self.put_state({"last_date": "2027-01-13", "last_until": T0 - 3 * 86400})
        self.put_report(T0 - 2 * 86400)
        api = FakeApi()
        code, out = self.run_main(api)
        self.assertEqual(code, 0)
        self.assertIn(": written findings=1 ", out)

    def test_dry_prints_count_and_cost_without_submit_or_state(self):
        self.put_report(T0 - 3600)
        api = FakeApi()
        code, out = self.run_main(api, ["--dry"])
        self.assertEqual(code, 0)
        self.assertEqual((api.submits, api.collects), ([], 0))
        self.assertRegex(out.strip(), LINE_RE)
        self.assertIn(": dry findings=1 requests=1 usd=0.", out)
        self.assertNotIn("usd=0.0000", out)
        self.assertFalse((self.out / "state.json").exists())
        self.assertFalse(any(p.name.startswith("LESSONS_") for p in self.out.iterdir()))

    def test_second_start_same_date_already_ran(self):
        self.put_report(T0 - 3600)
        api = FakeApi()
        self.assertEqual(self.run_main(api)[0], 0)
        before = (self.out / "state.json").read_bytes()
        self.t[0] = T0 + 3600
        code, out = self.run_main(api)
        self.assertEqual(code, 0)
        self.assertIn("already ran", out)
        self.assertEqual(len(api.submits), 1)
        self.assertEqual((self.out / "state.json").read_bytes(), before)

    def test_envelope_short_exits_two(self):
        self.put_report(T0 - 3600)
        api = FakeApi(spent=60.0)
        code, out = self.run_main(api)
        self.assertEqual((code, api.submits), (2, []))
        self.assertIn(": envelope_short ", out)
        self.assertFalse((self.out / "state.json").exists())

    def test_failure_exits_two_without_traceback_or_text(self):
        def boom(*a):
            raise RuntimeError(FINDING)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, out = self.run_main(FakeApi(), lessons=types.SimpleNamespace(run=boom))
        self.assertEqual(code, 2)
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("SECRET", out)
        self.assertEqual(out, f"night {DATE}: error findings=0 requests=0 usd=0.0000\n")
        self.assertEqual((self.out / "runs.log").read_text(encoding="ascii"), out)
        self.assertEqual(self.run_main(FakeApi(), ["--x"])[0], 2)


class NegativeTest(Base):
    def test_submit_refused_exits_two_state_unchanged(self):
        self.put_state({"last_date": "2027-01-14", "last_until": T0 - 50_000})
        before = (self.out / "state.json").read_bytes()
        self.put_report(T0 - 3600)
        api = FakeApi(refuse=True)
        code, out = self.run_main(api)
        self.assertEqual((code, len(api.submits), api.collects), (2, 1, 0))
        self.assertIn(": refused ", out)
        self.assertEqual((self.out / "state.json").read_bytes(), before)
        self.assertFalse((self.out / "state.json.tmp").exists())

    def test_submitted_requests_carry_only_broker_keys(self):
        self.put_report(T0 - 3600)
        api = FakeApi()
        code, out = self.run_main(api)
        self.assertEqual((code, len(api.submits)), (0, 1), out)  # night_lessons plans "temperature"
        self.assertTrue(api.requests)
        for r in api.requests:
            self.assertTrue(BROKER_NEED <= set(r) <= set(runner.BATCH_KEYS), sorted(r))
        self.assertEqual(api.roots, [FakeApi.ROOT])  # root=None: the broker's own ROOT

        sent = []
        extra = {"custom_id": "c1", "model": "m", "messages": [], "max_tokens": 5, "system": "s",
                 "temperature": 0, "top_p": 1, "stop_sequences": ["x"], "tools": []}

        def stub_run(reports_dir, out_dir, since, until, send, ledger, clock):
            sent.append(send("night", [dict(extra)]))
            return types.SimpleNamespace(reason="written", findings=1, requests=1)
        api = FakeApi()
        self.t[0] = T0 + 86400
        code, out = self.run_main(api, lessons=types.SimpleNamespace(run=stub_run))
        self.assertEqual(code, 0, out)
        self.assertEqual(api.requests, [{k: extra[k] for k in runner.BATCH_KEYS}])
        self.assertIn("c1", sent[0])

    def test_ledger_busy_then_settled_writes_one_submit(self):
        self.put_report(T0 - 3600)
        api = FakeApi(faults=[Refused("ledger busy"), Refused("ledger busy"), OSError("net")])
        code, out = self.run_main(api)
        self.assertEqual((code, len(api.submits), api.collects), (0, 1, 4), out)
        self.assertIn(": written findings=1 ", out)
        self.assertEqual(self.t[0] - T0, 3 * runner.POLL_S)
        self.assertEqual(self.state(), {"last_date": DATE, "last_until": T0})

    def test_collect_refused_forever_gives_up_at_six_hours_one_submit(self):
        self.put_report(T0 - 3600)
        api = FakeApi(faults=[Refused("ledger busy")] * (runner.GIVE_UP_S // runner.POLL_S + 5))
        code, out = self.run_main(api)
        self.assertEqual((code, len(api.submits)), (2, 1))
        self.assertIn(": send_failed ", out)
        waited = self.t[0] - T0
        self.assertGreaterEqual(waited, runner.GIVE_UP_S)
        self.assertLess(waited, runner.GIVE_UP_S + runner.POLL_S)
        self.assertEqual(self.state(), {"last_date": DATE, "last_until": T0 - 86400})

    def test_envelope_override_under_the_same_root(self):
        conveyor_api = _load("conveyor_api")
        root = self.base / "ledger_root"
        root.mkdir()
        cfg = {"monthly_usd": 200.0, "prescreen": 60.0, "night": 100.0, "visual": 10.0, "watch": 10.0}

        def run(text, spent):
            (root / conveyor_api.ENVELOPES_NAME).write_text(text, encoding="utf-8")
            api = FakeApi(spent=spent)
            api._envelope_config = conveyor_api._envelope_config
            self.t[0] += 86400
            self.put_report(self.t[0] - 3600)
            return self.run_main(api, root=root), api
        (code, out), api = run(json.dumps(cfg), 60.0)  # raised above the 60 USD default
        self.assertEqual((code, len(api.submits)), (0, 1), out)
        (code, out), api = run(json.dumps({**cfg, "night": 0.0}), 0.0)  # lowered to zero
        self.assertEqual((code, api.submits), (2, []), out)
        self.assertIn(": envelope_short ", out)
        (code, out), api = run("{", 0.0)  # unreadable: the broker would refuse every call
        self.assertEqual((code, api.submits), (2, []), out)
        self.assertIn(": envelope_short ", out)

    def test_unlistable_reports_fails_before_the_watermark_moves(self):
        self.put_state({"last_date": "2027-01-14", "last_until": T0 - 50_000})
        before = (self.out / "state.json").read_bytes()
        self.reports.rmdir()
        for make in (lambda: None, lambda: self.reports.write_text("x", encoding="utf-8")):
            make()
            api = FakeApi()
            code, out = self.run_main(api)
            self.assertEqual((code, api.submits), (2, []))
            self.assertEqual(out, f"night {DATE}: error findings=0 requests=0 usd=0.0000\n")
            self.assertEqual((self.out / "state.json").read_bytes(), before)

    def test_log_failure_prints_exactly_one_line(self):
        self.put_report(T0 - 3600)
        self.out.mkdir(parents=True)
        (self.out / "runs.log").mkdir()  # opening it for append fails
        code, out = self.run_main(FakeApi())
        self.assertEqual(code, 0)
        self.assertEqual(out.count("\n"), 1)
        self.assertIn(": written ", out)

        def boom(*a):
            raise RuntimeError(FINDING)
        self.t[0] += 86400
        code, out = self.run_main(FakeApi(), lessons=types.SimpleNamespace(run=boom))
        self.assertEqual(code, 2)
        self.assertEqual(out.count("\n"), 1)
        self.assertIn(": error ", out)

    def test_pending_forever_gives_up_at_six_hours_one_submit(self):
        self.put_report(T0 - 3600)
        api = FakeApi(status="pending")
        code, out = self.run_main(api)
        self.assertEqual((code, len(api.submits)), (2, 1))
        self.assertIn(": send_failed ", out)
        waited = self.t[0] - T0
        self.assertGreaterEqual(waited, runner.GIVE_UP_S)
        self.assertLess(waited, runner.GIVE_UP_S + runner.POLL_S)
        self.assertEqual(api.collects, runner.GIVE_UP_S // runner.POLL_S + 1)
        self.assertEqual(self.state(), {"last_date": DATE, "last_until": T0 - 86400})
        self.assertIn("already ran", self.run_main(api)[1])  # no second submit that date
        self.assertEqual(len(api.submits), 1)

    def test_kill_while_polling_blocks_a_second_submit(self):
        self.put_report(T0 - 3600)
        api = FakeApi()

        def killed(ref, *, root=None):
            raise KeyboardInterrupt
        api.collect = killed
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            runner.main([], api=api, lessons=nl, base=self.base, clock=self.clock, sleep=self.sleep)
        self.assertEqual(self.state(), {"last_date": DATE, "last_until": T0 - 86400})
        code, out = self.run_main(api)
        self.assertEqual((code, len(api.submits)), (0, 1))
        self.assertIn("already ran", out)

    def test_refused_without_prior_state_leaves_none(self):
        self.put_report(T0 - 3600)
        self.assertEqual(self.run_main(FakeApi(refuse=True))[0], 2)
        self.assertFalse((self.out / "state.json").exists())

    def test_two_concurrent_starts_one_runs(self):
        self.put_report(T0 - 3600)
        entered, release = threading.Event(), threading.Event()
        api = FakeApi(gate=(entered, release))
        codes = []
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            first = threading.Thread(target=lambda: codes.append(runner.main(
                [], api=api, lessons=nl, base=self.base, clock=self.clock, sleep=self.sleep)))
            first.start()
            self.assertTrue(entered.wait(10))
            second = runner.main([], api=api, lessons=nl, base=self.base, clock=self.clock, sleep=self.sleep)
            release.set()
            first.join(10)
        self.assertEqual((second, codes, len(api.submits)), (0, [0], 1))
        self.assertIn("already ran (locked)", buf.getvalue())
        self.assertIn(": written ", buf.getvalue())

    def test_bad_state_falls_back_to_one_day(self):
        def check_text(text):
            with tempfile.TemporaryDirectory() as d:
                p = Path(d) / "state.json"
                p.write_text(text, encoding="utf-8")
                self.assertEqual(runner._since(runner._read_state(p), T0), T0 - 86400)
        each(self, (*HOSTILE_JSON, deep_json(), "", "[]", "{", '"x"', "\x00\xff"), check_text)
        each(self, (*HOSTILE_NUMBERS, 0, T0, T0 + 1, 10**20),
             lambda v: self.assertEqual(runner._since({"last_until": v}, T0), T0 - 86400))
        self.assertEqual(runner._since({}, T0), T0 - 86400)
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(runner._read_state(Path(d) / "missing.json"), {})

    def test_future_state_end_to_end_never_negative_window(self):
        self.put_state({"last_date": "2027-01-14", "last_until": T0 + 86400})
        self.put_report(T0 - 3600)
        code, out = self.run_main(FakeApi())
        self.assertEqual(code, 0)
        self.assertIn(": written findings=1 ", out)

    def test_charge_true_books_nothing(self):
        conveyor_api = _load("conveyor_api")
        fake = FakeApi()
        api = types.SimpleNamespace(ApiRefused=conveyor_api.ApiRefused, ROOT=conveyor_api.ROOT,
                                    _envelope_config=conveyor_api._envelope_config,
                                    report=conveyor_api.report, submit=fake.submit, collect=fake.collect)
        calls = []

        def spy_run(reports_dir, out_dir, since, until, send, ledger, clock):
            def spy(purpose, usd, charge):
                got = ledger(purpose, usd, charge)
                calls.append((purpose, charge, got))
                return got
            return nl.run(reports_dir, out_dir, since, until, send, spy, clock)

        self.put_report(T0 - 3600)
        root = self.base / "ledger_root"
        root.mkdir()
        code, out = self.run_main(api, lessons=types.SimpleNamespace(run=spy_run), root=root)
        self.assertEqual(code, 0, out)
        self.assertEqual(calls, [("night", False, True), ("night", True, True)])
        self.assertEqual(list(root.iterdir()), [])


class StaticTest(unittest.TestCase):
    def test_no_conveyor_import_and_only_conveyor_api_network(self):
        tree = ast.parse((SCRIPTS / "night_lessons_run.py").read_text(encoding="utf-8"))
        mods, loads, attrs = set(), set(), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods.add((node.module or "").split(".")[0])
            elif isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_load":
                loads |= {a.value for a in node.args if isinstance(a, ast.Constant)}
            elif isinstance(node, ast.Attribute):
                attrs.add(node.attr)
        self.assertEqual(mods, {"importlib", "json", "os", "sys", "time", "datetime", "pathlib", "msvcrt"})
        self.assertEqual(loads, {"conveyor_api", "night_lessons"})
        self.assertFalse(attrs & {"environ", "getenv", "urlopen", "Popen", "system"})
        self.assertNotIn("conveyor", mods | loads)


if __name__ == "__main__":
    unittest.main()
