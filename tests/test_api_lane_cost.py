"""APILANE3: overflow session cost meter (counts only) and its one ledger row per session."""
import builtins
import contextlib
import importlib.util
import io
import json
import math
import os
import re
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, deep_json, each

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "api_lane_cost.py"
_SPEC = importlib.util.spec_from_file_location("api_lane_cost", _PATH)
lc = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lc)
PRICES = lc.ca.PRICES
SONNET, HAIKU = "claude-sonnet-5-6", "claude-haiku-5-5"
SECRET = "SECRET-PROMPT-TEXT-do-not-store"


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def msg(mid="m1", model=SONNET, sid="s1", **usage):
    return {"type": "assistant", "session_id": sid,
            "message": {"id": mid, "model": model, "usage": usage,
                        "content": [{"type": "text", "text": SECRET}]}}


def meter(cap=1.0, **kw):
    return lc.Meter(PRICES, cap, clock=Clock(), **kw)


def ledger_rows(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


class AcceptanceTests(unittest.TestCase):
    def test_running_total_and_cap(self):
        m = meter(cap=12.0)
        m.feed(msg(input_tokens=1_000_000, output_tokens=0))
        self.assertAlmostEqual(m.usd(), 2.0)
        self.assertFalse(m.over_cap())
        m.feed(msg("m2", output_tokens=1_000_000))
        self.assertAlmostEqual(m.usd(), 12.0)
        self.assertTrue(m.over_cap())

    def test_cache_rates_and_kinds(self):
        m = meter()
        m.feed(msg(cache_read_input_tokens=1_000_000, cache_creation_input_tokens=1_000_000))
        self.assertAlmostEqual(m.usd(), 2.0 * 0.1 + 2.0 * 1.25)
        c = m.final({"type": "result"})
        self.assertEqual(c.tokens, {"in": 0, "out": 0, "cache_read": 1_000_000, "cache_write": 1_000_000})

    def test_repeated_message_counted_once(self):
        m = meter()
        m.feed(msg(input_tokens=500_000, output_tokens=10))
        m.feed(msg(input_tokens=500_000, output_tokens=100_000))
        self.assertAlmostEqual(m.usd(), 1.0 + 1.0)

    def test_final_cost_charges_the_larger(self):
        clock = Clock(10.0)
        m = lc.Meter(PRICES, 5.0, clock=clock)
        m.feed(msg(model=HAIKU, input_tokens=1_000_000))
        clock.t = 72.34
        c = m.final({"type": "result", "total_cost_usd": 0.75, "session_id": "s1"})
        self.assertEqual((c.usd, c.measured_usd, c.reported_usd), (0.75, 0.1, 0.75))
        self.assertEqual((c.model, c.seconds, c.session), (HAIKU, 62.3, "s1"))
        m2 = meter()
        m2.feed(msg(input_tokens=1_000_000))
        c2 = m2.final({"type": "result", "total_cost_usd": 0.5})
        self.assertEqual((c2.usd, c2.measured_usd, c2.reported_usd), (2.0, 2.0, 0.5))

    def test_result_event_finalizes(self):
        m = meter()
        m.feed(msg(input_tokens=10))
        m.feed({"type": "result", "total_cost_usd": 1.5})
        self.assertEqual(m.cost.usd, 1.5)

    def test_unknown_model_dearest_rate_and_flag(self):
        for model in ("claude-mystery-9", "claude-fable-5-2", None):
            m = meter()
            m.feed(msg(model=model, input_tokens=1_000_000, output_tokens=1_000_000))
            self.assertAlmostEqual(m.usd(), 2.0 + 10.0)
            self.assertIn("unknown_model", m.final().flags)

    def test_old_transcript_still_priced(self):  # default rates: 5.5 rows stay for transcripts of older runs
        for model, usd in (("claude-sonnet-5-5", 12.0), ("claude-opus-5-5", 24.0), ("claude-sonnet-5-6", 12.0), ("claude-opus-5-6", 24.0)):
            with self.subTest(model=model):
                m = lc.Meter(cap=1.0, clock=Clock())
                m.feed(msg(model=model, input_tokens=1_000_000, output_tokens=1_000_000))
                self.assertAlmostEqual(m.usd(), usd)
                self.assertNotIn("unknown_model", m.final().flags)

    def test_killed_session_charged_with_measured(self):
        m = meter()
        m.feed(msg(output_tokens=100_000))
        c = m.final(None)
        self.assertAlmostEqual(c.usd, 1.0)
        self.assertIn("no_final", c.flags)

    def test_no_text_kept(self):
        m = meter()
        m.feed(msg(input_tokens=5))
        c = m.final({"type": "result", "result": SECRET})
        self.assertNotIn(SECRET, repr(c) + repr(vars(m)))
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "api_ledger.jsonl"
            lc.write(p, "APILANE3", c, clock=Clock())
            self.assertNotIn(SECRET, p.read_text(encoding="utf-8"))


class EventMatrixTests(unittest.TestCase):
    def test_hostile_counts(self):
        def check(v):
            m = meter()
            m.feed(msg(input_tokens=v, output_tokens=v, cache_read_input_tokens=v))
            u = m.usd()
            self.assertTrue(math.isfinite(u) and u >= 0)
            c = m.final()
            self.assertTrue(all(isinstance(n, int) and 0 <= n <= lc.HUGE for n in c.tokens.values()))
        each(self, HOSTILE_NUMBERS, check)

    def test_flags_for_bad_counts(self):
        for v, flag in ((-5, "negative_count"), (10**400, "huge_count"), (True, "bad_count"),
                        (float("nan"), "bad_count"), ("7", "bad_count")):
            m = meter()
            m.feed(msg(input_tokens=v))
            self.assertIn(flag, m.final().flags, v)

    def test_malformed_events_ignored(self):
        m = meter()
        for e in (None, 3, "x", [], {}, {"type": "assistant"}, {"type": "assistant", "message": 5},
                  {"type": "assistant", "message": {"usage": "x"}}, {"type": "user", "message": {"usage": {}}},
                  {"type": "assistant", "message": {"id": 5, "model": 7, "usage": {"input_tokens": 1}}}):
            m.feed(e)
        self.assertGreaterEqual(m.usd(), 0)
        self.assertIn("bad_event", m.final().flags)

    def test_bad_reported_total_ignored(self):
        for rep in (-1, float("nan"), float("inf"), True, "9", None):
            m = meter()
            m.feed(msg(input_tokens=1_000_000))
            c = m.final({"type": "result", "total_cost_usd": rep})
            self.assertEqual(c.usd, 2.0)
            self.assertIsNone(c.reported_usd)

    def test_bad_cap_is_reached(self):
        for cap in (float("nan"), -1, True, "5", None, float("inf") * 0):
            self.assertTrue(meter(cap=cap).over_cap(), cap)

    def test_hostile_reported_total_never_raises(self):
        # APILANE3FIX F1: 10**400 made math.isfinite raise OverflowError
        def check(v):
            for via_feed in (False, True):
                m = meter()
                m.feed(msg(input_tokens=1_000_000))
                ev = {"type": "result", "total_cost_usd": v}
                if via_feed:
                    m.feed(ev)
                    c = m.cost
                else:
                    c = m.final(ev)
                self.assertIsNotNone(c)
                self.assertEqual(c.usd, 2.0)
                self.assertNotIn("bad_event", c.flags)
                if v is not None and not (isinstance(v, float) and v == 0):  # only -0.0 is a valid amount
                    self.assertIn("bad_reported", c.flags)
                    self.assertIsNone(c.reported_usd)
                elif v is not None:  # -0.0 is booked as 0.0, never a signed zero
                    self.assertEqual(math.copysign(1, c.reported_usd), 1)
        each(self, HOSTILE_NUMBERS + (-10**400,), check)

    def test_hostile_cap_never_raises_and_is_reached(self):
        def check(v):
            m = meter(cap=v)
            self.assertTrue(m.over_cap())
            if not (isinstance(v, float) and v == 0):  # only -0.0 is a valid cap (0, reached)
                self.assertIn("bad_cap", m.flags)
        each(self, HOSTILE_NUMBERS + (-10**400,), check)

    def test_over_cap_honours_final_charge(self):
        # APILANE3FIX F3: the reported total above the measured one counts against the cap
        m = meter(cap=1.0)
        self.assertFalse(m.over_cap())
        m.final({"type": "result", "total_cost_usd": 2})
        self.assertTrue(m.over_cap())
        m2 = meter(cap=3.0)
        m2.feed(msg(input_tokens=1_000_000))
        m2.final({"type": "result", "total_cost_usd": 0.5})
        self.assertFalse(m2.over_cap())
        m3 = meter(cap=1.0)
        m3.feed({"type": "result", "total_cost_usd": 1.0})
        self.assertTrue(m3.over_cap())

    def test_events_after_final_and_duplicate_final(self):
        m = meter()
        m.feed(msg(input_tokens=1_000_000))
        c = m.final({"type": "result", "total_cost_usd": 3.0})
        m.feed(msg("m9", output_tokens=10**6))
        m.feed({"type": "result", "total_cost_usd": 99.0})
        self.assertIs(m.final(None), c)
        self.assertEqual(m.usd(), 2.0)
        self.assertIn("late_event", m.flags)
        self.assertIn("duplicate_final", m.flags)


class LedgerTests(unittest.TestCase):
    def test_one_row_broker_readable(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "api_ledger.jsonl"
            m = meter(session="sess-1")
            m.feed(msg(input_tokens=1_000_000))
            self.assertTrue(lc.write(p, "APILANE3", m.final(None), clock=Clock(1.8e9)))
            rows = lc.ca.read_ledger(p)
            self.assertEqual(len(rows), 1)
            r = rows[0]
            self.assertEqual((r["purpose"], r["slice"], r["session"], r["usd"], r["ts"]),
                             ("overflow", "APILANE3", "sess-1", 2.0, 1.8e9))
            self.assertIn("no_final", r["flags"])

    def test_no_usage_writes_zero_and_flag(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "api_ledger.jsonl"
            lc.write(p, "S", meter().final(None), clock=Clock())
            (r,) = ledger_rows(p)
            self.assertEqual(r["usd"], 0.0)
            self.assertIn("no_usage", r["flags"])

    def test_same_session_written_once(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "api_ledger.jsonl"
            c = meter(session="s").final(None)
            self.assertTrue(lc.write(p, "S", c, clock=Clock()))
            self.assertFalse(lc.write(p, "S", c, clock=Clock()))
            self.assertFalse(lc.write(p, "S", meter(session="s").final(None), clock=Clock()))
            self.assertEqual(len(ledger_rows(p)), 1)
            self.assertTrue(lc.write(p, "S", meter(session="other").final(None), clock=Clock()))
            self.assertEqual(len(ledger_rows(p)), 2)

    def test_direct_final_takes_result_session(self):
        # APILANE3FIX F2: final(result) without an earlier session event used a random session
        res = {"type": "result", "session_id": "S1", "total_cost_usd": 1}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "api_ledger.jsonl"
            self.assertTrue(lc.write(p, "S", meter().final(dict(res)), clock=Clock()))
            self.assertFalse(lc.write(p, "S", meter().final(dict(res)), clock=Clock()))
            self.assertEqual([r["session"] for r in ledger_rows(p)], ["S1"])
        self.assertEqual(meter(session="pre").final(res).session, "pre")  # a known session is kept
        self.assertEqual(meter().final({"session_id": "x" * 500}).session, "x" * lc.SLICE_MAX)
        for bad in ("", 7, None, ["S1"], True):
            a, b = meter().final({"session_id": bad}), meter().final({"session_id": bad})
            self.assertNotEqual(a.session, b.session, bad)  # no usable id: never merged

    def test_slice_id_scrubbed_and_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "api_ledger.jsonl"
            lc.write(p, "x" * 500, meter().final(None), clock=Clock())
            self.assertEqual(len(ledger_rows(p)[0]["slice"]), lc.SLICE_MAX)


class RoomTests(unittest.TestCase):
    """POLISHC1: write() keeps the broker's room rule; the cap is patched, never a big file."""
    REF, N = "0123456789abcdef", 300
    COST = lc.Cost(1.0, {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0}, HAIKU, 1.0, 1.0, None, "o1", ())

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = self.root / lc.ca.LEDGER_NAME
        self.trap = self.root / "ROOT_TRIP"  # never created: guarded_run points ca.ROOT here
        pin = mock.patch.object(lc.ca, "cut_set", lambda: False)  # never the real cut switch
        pin.start()
        self.addCleanup(pin.stop)

    def pending(self):  # one submitted batch, no final yet
        self.ledger.write_text(json.dumps({
            "ts": 1000.0, "usd": 1.0, "purpose": "night", "batch": self.REF, "server": "msgbatch_x",
            "status": "batch submitted", "n": self.N, "models": {f"c{i}": HAIKU for i in range(self.N)}}) + "\n",
            encoding="utf-8")
        return self.ledger.read_bytes()

    def row_len(self):  # bytes the overflow row takes, measured in a scratch ledger
        p = self.root / "scratch.jsonl"
        lc.write(p, "S", self.COST, clock=Clock())
        return p.stat().st_size

    def get(self, url, headers, body, timeout):  # a fake batch endpoint: ended, every request errored
        if url.endswith("/results"):
            return 200, "\n".join(json.dumps({"custom_id": f"c{i}", "result": {"type": "errored"}})
                                  for i in range(self.N)).encode()
        return 200, json.dumps({"processing_status": "ended"}).encode()

    def test_overflow_row_keeps_the_batch_final_room(self):
        before = self.pending()
        cap = len(before) + self.row_len()  # the row alone fits the cap; the final would not fit after it
        with mock.patch.object(lc.ca, "LEDGER_MAX_BYTES", cap):
            with self.assertRaisesRegex(lc.ca.ApiRefused, "no room"):
                lc.write(self.ledger, "S", self.COST, clock=Clock())
            self.assertEqual(self.ledger.read_bytes(), before)
            got = lc.ca.collect(self.REF, root=self.root, clock=Clock(2000.0),
                                reader=lambda: "sk-ant-TESTONLY", get=self.get)
            self.assertEqual(got["status"], "settled")
            self.assertLessEqual(self.ledger.stat().st_size, cap)
        last = lc.ca.read_ledger(self.ledger)[-1]
        self.assertEqual((last["batch"], last["final"], last["status"]), (self.REF, True, "batch settled"))

    def test_settled_batch_frees_its_room(self):
        before = self.pending()
        with open(self.ledger, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 1000.0, "usd": 0.0, "release": 1.0, "purpose": "night",
                                "batch": self.REF, "status": "batch settled", "final": True}) + "\n")
        with mock.patch.object(lc.ca, "LEDGER_MAX_BYTES", len(before) + 4096):
            self.assertTrue(lc.write(self.ledger, "S", self.COST, clock=Clock()))
        self.assertEqual(ledger_rows(self.ledger)[-1]["session"], "o1")

    def test_hostile_ledger_rows_refuse_typed(self):
        # untrusted rows: written (unreadable ledger, as on main) or a typed refusal, never a traceback
        bad = [*HOSTILE_JSON, deep_json(), '{"ts": 1, "usd": 1e400}', json.dumps(
            {"ts": 1, "usd": 0.0, "batch": self.REF, "server": "x", "models": json.loads(deep_json(900))})]

        def check(line):
            self.ledger.write_text(line + "\n", encoding="utf-8")
            before = self.ledger.read_bytes()
            try:
                self.assertTrue(lc.write(self.ledger, "S", self.COST, clock=Clock()))
            except lc.ca.ApiRefused:
                self.assertEqual(self.ledger.read_bytes(), before)
        each(self, bad, check)

    def guarded_run(self):
        """The overflow + collect path with every real exit replaced by a recorder.

        _exchange and _key swallow exceptions, so tripwires are mocks asserted not called, not raisers."""
        trips = {n: mock.MagicMock(name=n) for n in ("https_get", "https_post", "read_credential")}
        paths, headers = [], []

        def rec(fn, n=1):  # n: leading path args (os.replace has two)
            def inner(*a, **k):
                paths.extend(Path(p) for p in a[:n] if isinstance(p, (str, os.PathLike)))
                return fn(*a, **k)
            return inner

        def fake_get(url, h, body, timeout):
            headers.append(h)
            return self.get(url, h, body, timeout)
        with contextlib.ExitStack() as st:
            for n, m in trips.items():
                st.enter_context(mock.patch.object(lc.ca, n, m))
            for n in ("socket", "create_connection", "getaddrinfo", "gethostbyname"):
                trips["socket." + n] = st.enter_context(mock.patch.object(socket, n))
            trips["sqlite3.connect"] = st.enter_context(mock.patch.object(sqlite3, "connect"))
            st.enter_context(mock.patch.object(lc.ca, "ROOT", self.trap))  # a ROOT fallback lands here
            for n in ("_append", "read_ledger", "_locked"):
                st.enter_context(mock.patch.object(lc.ca, n, rec(getattr(lc.ca, n))))
            for mod, n in ((builtins, "open"), (io, "open"), (os, "open"), (os, "replace")):
                st.enter_context(mock.patch.object(mod, n, rec(getattr(mod, n), 1 + (n == "replace"))))
            before = self.pending()
            st.enter_context(mock.patch.object(lc.ca, "LEDGER_MAX_BYTES", len(before) + self.row_len()))
            with self.assertRaises(lc.ca.ApiRefused):
                lc.write(self.ledger, "S", self.COST, clock=Clock())
            got = lc.ca.collect(self.REF, root=self.root, clock=Clock(2000.0),
                                reader=lambda: "sk-ant-TESTONLY", get=fake_get)
        self.assertEqual(got["status"], "settled")  # the guarded path really ran to the end
        self.assertFalse(self.trap.exists())
        return trips, paths, headers

    def test_neg_no_network(self):
        trips, _, headers = self.guarded_run()
        for n in ("https_get", "https_post", "socket.socket", "socket.create_connection",
                  "socket.getaddrinfo", "socket.gethostbyname"):
            trips[n].assert_not_called()
        self.assertEqual(len(headers), 2)  # status + results went to the fake get only

    def test_neg_no_real_key(self):
        trips, _, headers = self.guarded_run()
        trips["read_credential"].assert_not_called()
        self.assertEqual({h["x-api-key"] for h in headers}, {"sk-ant-TESTONLY"})

    def test_neg_temp_dirs_only_never_the_real_ledger(self):
        _, paths, _ = self.guarded_run()
        self.assertTrue(paths)
        tmp, real = Path(tempfile.gettempdir()).resolve(), Path(lc.ca.ROOT).resolve()  # ROOT unpatched here
        self.assertIn(self.ledger, paths)  # open/os.open recorders saw the real I/O
        for p in paths:
            self.assertTrue(p.resolve().is_relative_to(self.root.resolve()), str(p)[:80])
            self.assertTrue(p.resolve().is_relative_to(tmp), str(p)[:80])
            self.assertFalse(p.resolve().is_relative_to(real), str(p)[:80])

    def test_neg_never_data_jarvis_db(self):
        trips, paths, _ = self.guarded_run()
        trips["sqlite3.connect"].assert_not_called()
        data = _PATH.resolve().parents[1] / "data"
        self.assertFalse([str(p)[:80] for p in paths
                          if p.name.lower() == "jarvis.db" or p.resolve().is_relative_to(data)])


class StaticTests(unittest.TestCase):
    def test_no_network_credential_or_text_access(self):
        src = _PATH.read_text(encoding="utf-8")
        for bad in ("urllib", "socket", "http", "requests", "read_credential", "https_post", "ca.call",
                    "os.environ", "getenv", "subprocess", "ctypes", "keyring"):
            self.assertNotIn(bad, src, bad)
        self.assertIsNone(re.search(r"""["'](content|text|prompt)["']""", src))


if __name__ == "__main__":
    unittest.main()
