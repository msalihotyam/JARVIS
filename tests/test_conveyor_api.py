"""APIBROKER: the guarded Anthropic API client. Fake transport + fake credential reader, temp dirs,
an injected clock; no network, no real credential read, never data/jarvis.db."""
import builtins
import ctypes
import importlib.util
import io
import json
import os
import tempfile
import traceback
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_file_location(
    "conveyor_api", Path(__file__).resolve().parents[1] / "scripts" / "conveyor_api.py")
api = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(api)

KEY = "sk-ant-api03-TESTONLY_secret-0123456789"
HAIKU, SONNET = "claude-haiku-5-5", "claude-sonnet-5-6"
MSG = [{"role": "user", "content": "hi"}]


def ts(day, hour=12):
    return datetime(2026, 11, day, hour, tzinfo=timezone.utc).timestamp()


T0 = ts(8)  # the injected clock: 2026-11-08 12:00 UTC, 10 days (8..17) left; never the wall clock
REAL_END = api.CREDIT_END  # the module's real credit end; the fixture pins its own below
FIXTURE_END = datetime(2026, 11, 18, tzinfo=timezone.utc)  # the share arithmetic here assumes 10 days at T0


def ok_body(n_in=10, n_out=5, text="hello"):
    return json.dumps({"content": [{"type": "text", "text": text}, {"type": "tool_use", "id": "x"}],
                       "usage": {"input_tokens": n_in, "output_tokens": n_out}}).encode()


class ApiBrokerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = self.root / api.LEDGER_NAME
        self.sent = []
        self.reply = (200, ok_body())
        for pin in (mock.patch.object(api, "CREDIT_END", FIXTURE_END),
                    mock.patch.object(api, "ROOT", self.root)):  # the cut switch is read from the live ROOT
            pin.start()
            self.addCleanup(pin.stop)

    def post(self, url, headers, body, timeout):
        self.sent.append((url, headers, body, timeout))
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply

    def call(self, model=HAIKU, messages=MSG, max_tokens=100, reader=lambda: KEY, now=T0, **kw):
        return api.call(model, "sys", messages, max_tokens, kw.pop("purpose", "orch test"), root=self.root,
                        clock=lambda: now, reader=reader, post=self.post, **kw)

    def rows(self):
        return [json.loads(x) for x in self.ledger.read_text(encoding="utf-8").splitlines()]

    def spend(self, *rows):
        with open(self.ledger, "a", encoding="utf-8") as f:
            for t, usd in rows:
                f.write(json.dumps({"ts": t, "usd": usd}) + "\n")

    def refused(self, fn, needle="", mod=None):  # mod: a restarted module has its own ApiRefused
        with self.assertRaises((mod or api).ApiRefused) as cm:
            fn()
        self.assertIn(needle, str(cm.exception))
        self.assertEqual(self.sent, [], "a refusal must come before any request")
        return cm.exception

    def assert_clean(self, exc):
        self.assertIsNone(exc.__context__)  # no chained exception that could carry the key
        for text in (str(exc), repr(exc), "".join(traceback.format_exception(exc))):
            self.assertNotIn(KEY, text)
            self.assertNotIn("sk-ant-", text)

    # --- NEG: the key never leaks -------------------------------------------------------------
    def test_neg_key_never_in_ledger_exception_or_repr(self):
        self.assertEqual(self.call(purpose=f"orch why {KEY}"), "hello")
        self.reply = (401, json.dumps({"error": {"type": f"auth {KEY}", "message": KEY}}).encode())
        with self.assertRaises(api.ApiError) as cm:
            self.call()
        self.assert_clean(cm.exception)
        self.reply = TimeoutError(f"boom {KEY}")
        with self.assertRaises(api.ApiError) as cm:
            self.call()
        self.assert_clean(cm.exception)
        text = self.ledger.read_text(encoding="utf-8")
        self.assertNotIn(KEY, text)
        self.assertNotIn("sk-ant-", text)
        self.assertEqual(self.sent[0][1]["x-api-key"], KEY)  # it does reach the transport header

    def test_neg_unreadable_credential_refuses(self):
        def broken():
            raise OSError(f"denied {KEY}")
        env = {"ANTHROPIC_API_KEY": KEY, "JARVIS_READER_API_KEY": KEY}
        with mock.patch.dict(os.environ, env):  # an env var key is never a fallback
            for reader in (lambda: "", lambda: None, broken, lambda: "not-a-key",
                           lambda: KEY + "\r\nx-evil: 1"):
                self.assert_clean(self.refused(lambda: self.call(reader=reader), "credential"))
        self.assertFalse(self.ledger.exists())

    def test_neg_default_reader_is_the_credential_manager_only(self):
        fake = mock.Mock(return_value="")  # the real CredReadW path is never run in a test
        with mock.patch.object(api, "read_credential", fake):
            self.refused(lambda: api.call(HAIKU, "", MSG, 10, "orch t", root=self.root, clock=lambda: T0,
                                          post=self.post), "credential")
        fake.assert_called_once_with()
        dll = mock.Mock()  # CredReadW fails: "" even with the key in the env (never a fallback)
        dll.CredReadW.return_value = 0
        with mock.patch.object(api.ctypes, "WinDLL", return_value=dll), \
                mock.patch.object(api.sys, "platform", "win32"), \
                mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": KEY}):
            self.assertEqual(api.read_credential(), "")
        self.assertEqual(dll.CredReadW.call_args.args[:3], ("konveyor-bekci", 1, 0))
        dll.CredFree.assert_not_called()

    def test_all_worktrees_share_the_main_checkout_ledger(self):
        main = self.root / "main"
        wt, gitdir = main / ".claude" / "worktrees" / "X", main / ".git" / "worktrees" / "X"
        gitdir.mkdir(parents=True)
        wt.mkdir(parents=True)
        (wt / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
        self.assertEqual(api.main_checkout(wt), main.resolve())
        self.assertEqual(api.main_checkout(main), main)

    def test_neg_non_windows_refuses(self):
        with mock.patch.object(api.sys, "platform", "linux"):
            self.refused(lambda: self.call(), "Windows")
            self.assertEqual(api.read_credential(), "")

    def test_neg_opus_or_unknown_model_refused(self):
        for model in ("claude-opus-5-5", "claude-opus-5-6", "claude-fable-5-1", "claude-haiku-5-5-x", "CLAUDE-HAIKU-5-5",
                      "claude-haiku", "", None):
            self.refused(lambda: self.call(model=model), "model")

    def test_neg_sonnet_5_5_is_not_callable(self):
        old, kw = "claude-sonnet-5-5", {"root": self.root, "clock": lambda: T0, "reader": lambda: KEY, "post": self.post}
        self.refused(lambda: self.call(model=old), "model")
        self.refused(lambda: api.send("prescreen", old, "sys", MSG, 100, **kw), "no price row")
        self.refused(lambda: api.submit("night", [{"custom_id": "a", "model": old, "messages": MSG,
                                                   "max_tokens": 100}], **kw), "no price row")
        self.assertEqual(api.PRICES, {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-6": (2.0, 10.0)})

    def test_neg_text_only_arguments(self):
        blocks = [{"role": "user", "content": [{"type": "document", "source": {}}]}]
        for kw in ({"messages": blocks}, {"messages": [{"role": "user", "content": "x", "stream": True}]},
                   {"messages": []}, {"messages": [{"role": "system", "content": "x"}]},
                   {"max_tokens": 0}, {"max_tokens": True}, {"max_tokens": api.MAX_TOKENS_CAP + 1},
                   {"max_tokens": 8193}):  # the cap itself is pinned, not only cap + 1
            self.refused(lambda: self.call(**kw), "text only")
        self.call()
        body = json.loads(self.sent[0][2])
        self.assertEqual(set(body), {"model", "max_tokens", "messages", "system"})  # no stream/tools
        url, headers, _, timeout = self.sent[0]
        self.assertEqual((url, timeout), ("https://api.anthropic.com/v1/messages", 60))
        self.assertEqual(headers["anthropic-version"], "2023-06-01")

    # --- NEG: money caps refuse before any request ----------------------------------------------
    def test_neg_monthly_cap_refuses_before_request(self):
        self.spend((ts(1), 90.0))
        self.refused(lambda: self.call(), "monthly cap")
        self.spend((ts(1), -1))  # a bad row never undercounts: it refuses
        self.refused(lambda: self.call(), "ledger row invalid")

    def test_neg_daily_share_refuses_before_request(self):
        self.spend((ts(8, 1), 8.99999))  # share today = 90 / 10 days = 9.0; est ~0.00006
        self.refused(lambda: self.call(), "daily share")
        self.assertEqual(len(self.rows()), 1)

    def test_daily_share_carries_over(self):
        spent_today = [(T0 - 60, 9.5)]
        with self.assertRaises(api.ApiRefused):  # Nov 8: 90 / 10 = 9.0
            api.check_budget(T0, [{"ts": t, "usd": u} for t, u in spent_today], 90.0, None, 0.01)
        # Nov 9 after an unused Nov 8: 90 / 9 = 10.0 -> 9.5 fits
        api.check_budget(ts(9), [{"ts": ts(9, 1), "usd": 9.5}], 90.0, None, 0.01)
        # a used-up Nov 8 (9.0) leaves 81 / 9 = 9.0 for Nov 9 -> 9.5 does not fit
        with self.assertRaises(api.ApiRefused):
            api.check_budget(ts(9), [{"ts": ts(8), "usd": 9.0}, {"ts": ts(9, 1), "usd": 9.5}], 90.0, None, 0.01)
        # October spend is another month; the credit end refuses everything
        api.check_budget(T0, [{"ts": ts(8) - 30 * 86400, "usd": 80.0}], 90.0, None, 0.01)
        with self.assertRaises(api.ApiRefused):
            api.check_budget(api.CREDIT_END.timestamp(), [], 90.0, None, 0.0)

    def test_override_file_only_lowers_caps(self):
        caps = self.root / api.CAPS_NAME
        self.assertEqual(api.caps(self.root), (90.0, None))
        caps.write_text('{"monthly_usd": 500, "daily_usd": 1000}')
        self.assertEqual(api.caps(self.root), (90.0, 1000))  # 1000 > share: min() keeps the share
        api.check_budget(T0, [{"ts": T0, "usd": 8.0}], 90.0, 1000, 0.5)
        caps.write_text('{"monthly_usd": 5, "daily_usd": 0.001}')
        self.assertEqual(api.caps(self.root), (5, 0.001))
        self.refused(lambda: self.call(max_tokens=api.MAX_TOKENS_CAP), "daily share")  # est ~0.004
        caps.write_text('{"monthly_usd": 0}')
        self.refused(lambda: self.call(), "monthly cap")
        for bad in ('{"monthly_usd": NaN}', '{"daily_usd": Infinity}', '{"monthly_usd": true}',
                    '{"monthly_usd": -1}', '{"monthly_usd": "1"}', '{"weekly_usd": 1}', '[1]', '{'):
            caps.write_text(bad)
            self.refused(lambda: self.call(), api.CAPS_NAME)

    # --- cost math and failures -----------------------------------------------------------------
    def test_cost_from_usage(self):
        self.reply = (200, ok_body(1_000_000, 1_000_000, "a"))
        with mock.patch.object(api, "check_budget"):  # this test is about the math, not the cap
            self.assertEqual(self.call(), "a")
            self.reply = (200, ok_body(1000, 2000, "b"))
            self.assertEqual(self.call(model=SONNET, purpose="orch " + "p" * 500), "b")
        (rh, h, rs, s) = self.rows()  # a reserve row before each request, then the settled row
        self.assertEqual((rh["status"], rs["status"], h["status"]), ("sent", "sent", 200))
        self.assertEqual((h["model"], h["in"], h["out"], h["usd"]), (HAIKU, 10**6, 10**6, 0.6))
        self.assertEqual((s["model"], s["usd"], len(s["purpose"])), (SONNET, 0.022, 80))
        self.assertEqual(set(h), {"ts", "purpose", "model", "in", "out", "usd", "status", "release"})
        self.assertEqual((h["ts"], rh["ts"]), (T0, T0))  # settle ts is the clock; only a batch final has "at"
        self.assertGreater(rh["usd"], 0)
        self.assertEqual((h["release"], s["release"]), (rh["usd"], rs["usd"]))  # reserve released

    def test_neg_non_2xx_or_malformed_json_is_clean_error_at_zero_cost(self):
        msgs = []
        for reply in ((429, b'{"error": {"type": "rate_limit_error"}}'), (500, b""),
                      (200, b"not json"), (200, b"[1, 2]"), (200, b'{"content": []}')):
            self.reply = reply
            with self.assertRaises(api.ApiError) as cm:
                self.call()
            self.assert_clean(cm.exception)
            self.assertIsNone(cm.exception.__cause__)
            msgs.append(str(cm.exception))
        self.assertEqual(msgs, ["API status 429 rate_limit_error", "API status 500"]
                         + ["API response without usage/content"] * 3)
        rows = self.rows()
        net = [a["usd"] + b["usd"] - b["release"] for a, b in zip(rows[::2], rows[1::2])]
        self.assertEqual(net[:2], [0.0, 0.0])  # not billed: the reserve is released
        self.assertTrue(all(n > 0 for n in net[2:]))  # a 2xx may be billed: the estimate stays
        self.assertEqual([r["status"] for r in rows[1::2]], [429, 500, 200, 200, 200])
        for exc, err in ((TimeoutError(), api.ApiError), (KeyboardInterrupt(), KeyboardInterrupt)):
            self.reply = exc  # sent and maybe billed, or killed mid-call: the reserve row stays
            with self.assertRaises(err):
                self.call()
            last = self.rows()[-1]
            self.assertEqual(last["status"], "sent")
            self.assertGreater(last["usd"], 0)
        self.assertEqual(len(self.rows()), 12)

    def test_neg_never_opens_jarvis_db(self):
        seen = []

        def rec(real):
            return lambda p, *a, **kw: (seen.append(str(p)), real(p, *a, **kw))[1]

        self.spend((ts(1), 1.0))  # read_ledger opens the ledger
        with mock.patch.object(builtins, "open", rec(builtins.open)), mock.patch.object(os, "open", rec(os.open)):
            self.assertEqual(self.call(), "hello")
        self.assertTrue(seen)
        self.assertFalse(any("jarvis.db" in p.lower() for p in seen))

    def test_redirects_are_never_followed(self):
        self.assertIsNone(api._NoRedirect().redirect_request(None, None, 302, "", {}, "https://x"))

    # --- TESTSTR1: the paths MUT1 found unguarded ---------------------------------------------
    def test_read_credential_returns_the_stored_key(self):
        keep = []  # the fake credential must outlive CredReadW

        def cred_read(target, kind, flags, pp):
            ptr = pp._obj
            blob = KEY.encode("utf-16-le")
            buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
            cred = ptr._type_()
            cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
            cred.CredentialBlobSize = len(blob)
            ptr.contents = cred
            keep.extend((buf, cred))
            return 1
        dll = mock.Mock()
        dll.CredReadW.side_effect = cred_read
        with mock.patch.object(api.ctypes, "WinDLL", return_value=dll) as windll, \
                mock.patch.object(api.sys, "platform", "win32"):
            self.assertEqual(api.read_credential(), KEY)
        windll.assert_called_once_with("advapi32", use_last_error=True)
        dll.CredFree.assert_called_once()

    def test_https_post_returns_status_and_body(self):  # fake opener: no network
        resp = mock.MagicMock(status=200)
        resp.__enter__.return_value = resp
        resp.read.return_value = b"ok"
        opener = mock.Mock()
        opener.open.return_value = resp
        with mock.patch.object(api.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(api.https_post("https://x", {}, b"{}", 5), (200, b"ok"))
            opener.open.side_effect = urllib.error.HTTPError("https://x", 429, "busy", {}, io.BytesIO(b"slow"))
            self.assertEqual(api.https_post("https://x", {}, b"{}", 5), (429, b"slow"))

    def test_nan_ledger_row_after_a_good_row_is_unreadable(self):
        self.spend((ts(1), 1.0))
        with open(self.ledger, "a", encoding="utf-8") as f:
            f.write('{"ts": NaN, "usd": 1}\n')
        with self.assertRaisesRegex(api.ApiRefused, "ledger row unreadable"):
            api.read_ledger(self.ledger)

    def test_budget_boundaries_month_start_midnight_and_exact_cap(self):
        with self.assertRaisesRegex(api.ApiRefused, "monthly cap"):  # 00:00 on the 1st is this month
            api.check_budget(T0, [{"ts": ts(1, 0), "usd": 90.0}], 90.0, None, 0.01)
        api.check_budget(T0, [{"ts": ts(1, 0), "usd": 9.0}], 90.0, None, 0.01)  # ...and before today
        with self.assertRaisesRegex(api.ApiRefused, "daily share"):  # 00:00 today is today
            api.check_budget(T0, [{"ts": ts(8, 0), "usd": 9.0}], 90.0, None, 0.01)
        api.check_budget(ts(17), [{"ts": ts(1), "usd": 89.0}], 90.0, None, 1.0)  # exactly the cap fits

    def test_envelope_opened_at_midnight_lives_all_day(self):
        eid = api.open_envelope(1.0, "sinav a", root=self.root, clock=lambda: ts(8, 0))
        self.assertEqual(self.call(purpose="sinav x", envelope=eid), "hello")

    # --- APIBUDGET1: no overspend -------------------------------------------------------------
    def caps_file(self, **o):
        (self.root / api.CAPS_NAME).write_text(json.dumps(o), encoding="utf-8")

    def fresh(self):  # a restarted process: a new module instance reading the same ledger directory
        mod = importlib.util.module_from_spec(_SPEC)
        _SPEC.loader.exec_module(mod)
        mod.CREDIT_END, mod.ROOT = FIXTURE_END, self.root
        return mod

    def test_real_credit_end_refuses_from_2026_12_18_utc(self):
        self.assertEqual(REAL_END, datetime(2026, 12, 18, tzinfo=timezone.utc))
        with mock.patch.object(api, "CREDIT_END", REAL_END):
            self.assertEqual(self.call(now=datetime(2026, 12, 17, 23, 59, tzinfo=timezone.utc).timestamp()),
                             "hello")
            self.sent.clear()
            self.refused(lambda: self.call(now=REAL_END.timestamp()), "API credit period over")

    def test_neg_threads_with_budget_for_one_call_send_exactly_once(self):
        self.caps_file(monthly_usd=0.0001)  # on 11-17 the daily share is the whole monthly cap
        self.reply = (200, ok_body(n_in=0, n_out=100))  # bills 0.00005; every estimate is > 0.00005
        out = []

        def one():
            try:
                out.append(self.call(now=ts(17)))
            except api.ApiRefused:
                out.append("refused")
        with ThreadPoolExecutor(8) as ex:
            for _ in range(8):
                ex.submit(one)
        self.assertEqual((len(self.sent), sorted(out)), (1, ["hello"] + ["refused"] * 7))
        self.assertLessEqual(sum(r["usd"] - r.get("release", 0) for r in self.rows()), 0.0001)

    def test_neg_crash_after_reserve_keeps_it_booked_after_restart(self):
        self.reply = KeyboardInterrupt()  # killed after the reserve row, before any settlement
        with self.assertRaises(KeyboardInterrupt):
            self.call(purpose="okuyucu x", now=ts(17))
        (row,) = self.rows()
        self.assertEqual((row["status"], row["purpose"]), ("sent", "okuyucu x"))
        self.sent, self.reply = [], (200, ok_body())
        api2 = self.fresh()

        def again():
            api2.call(HAIKU, "sys", MSG, 100, "okuyucu y", root=self.root, clock=lambda: ts(17),
                      reader=lambda: KEY, post=self.post)
        for o, needle in (({"monthly_usd": 0.0001}, "monthly cap"),
                          ({"callers": {"okuyucu": 0.0001}}, "caller cap okuyucu: spent 0.0001")):
            self.caps_file(**o)  # one more call fits each cap only if the kept reserve is forgotten
            self.refused(again, needle, api2)

    def test_neg_envelope_ceiling_counts_reserves_and_survives_restart(self):
        eid = api.open_envelope(5.0, "sinav batch", root=self.root, clock=lambda: T0)
        self.reply = (200, ok_body(n_in=0, n_out=495_000))
        self.call(model=SONNET, purpose="sinav q1", envelope=eid)  # settles at 4.95
        self.reply = OSError("reset")
        with self.assertRaises(api.ApiError):  # maybe billed: its ~0.041 reserve stays in the envelope
            self.call(model=SONNET, max_tokens=4096, purpose="sinav q2", envelope=eid)
        self.sent, self.reply = [], (200, ok_body())
        # ~0.0104 more passes 5 USD only together with the reserve (0.05 left without it)
        self.refused(lambda: self.call(model=SONNET, max_tokens=1024, purpose="sinav q3", envelope=eid),
                     "envelope: remaining 0.0088")
        api2 = self.fresh()
        self.refused(lambda: api2.call(SONNET, "sys", MSG, 1024, "sinav q3", root=self.root, clock=lambda: T0,
                                       reader=lambda: KEY, post=self.post, envelope=eid), "envelope: remaining 0.0088", api2)
        self.assertLessEqual(sum(r["usd"] - r.get("release", 0) for r in self.rows()), 5.0)

    def test_neg_envelopes_together_never_exceed_the_daily_share(self):
        def env(usd, purpose="sinav a"):
            return api.open_envelope(usd, purpose, root=self.root, clock=lambda: T0)
        e1 = env(5.0)  # T0: share 9.0
        self.refused(lambda: env(5.0), "daily share")
        env(4.0, "ders b")
        self.refused(lambda: self.call(), "daily share")  # 9.0 held: nothing left outside the envelopes
        self.refused(lambda: self.call(purpose="orch x", envelope=e1), "another caller")
        self.refused(lambda: self.call(purpose="sinav x", envelope=e1, now=ts(9)), "unknown or expired")
        self.refused(lambda: self.call(purpose="sinav x", envelope="nope"), "unknown or expired")
        self.assertEqual(self.call(purpose="sinav x", envelope=e1), "hello")  # its own hold is usable
        self.sent = []
        for bad in (0, -1, float("nan"), True, "5"):
            self.refused(lambda: env(bad), "ceiling")

    def test_neg_unknown_caller_and_per_caller_cap(self):
        for p in ("nope x", "", "orchx", " orch", None):
            self.refused(lambda: self.call(purpose=p), "unknown caller")
        self.refused(lambda: api.open_envelope(1.0, "nope", root=self.root, clock=lambda: T0), "unknown caller")
        with open(self.ledger, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": ts(2), "usd": 4.99999, "purpose": "okuyucu old"}) + "\n")
        self.refused(lambda: self.call(purpose="okuyucu x"), "caller cap okuyucu")  # global: 85 USD left
        self.assertEqual(self.call(purpose="orch x"), "hello")

    def test_caller_caps_table_and_override_only_lowers(self):
        self.assertEqual((api.CALLER_CAPS_VERSION, sum(api.CALLER_CAPS.values())), (1, 165.0))
        dec = datetime(2026, 12, 2, tzinfo=timezone.utc).timestamp()
        self.assertEqual((api.caller_cap(self.root, "sinav", T0), api.caller_cap(self.root, "sinav", dec)),
                         (60.0, 0.0))
        self.caps_file(callers={"orch": 1000})
        self.assertEqual(api.caller_cap(self.root, "orch", T0), 45.0)
        self.caps_file(callers={"orch": 1})
        self.assertEqual(api.caller_cap(self.root, "orch", T0), 1)
        for bad in ({"callers": {"nope": 1}}, {"callers": {"orch": -1}}, {"callers": [1]}):
            self.caps_file(**bad)
            self.refused(lambda: api.caller_cap(self.root, "orch", T0), api.CAPS_NAME)


class CutSwitchTest(unittest.TestCase):
    """CUTSWITCH1: the cut switch refuses every broker call before any send; clearing reopens."""
    setUp, post, call, refused = ApiBrokerTest.setUp, ApiBrokerTest.post, ApiBrokerTest.call, ApiBrokerTest.refused

    def nb(self):
        return api._breaker()

    def test_cut_refuses_call_and_envelope_then_reset_reopens(self):
        self.assertTrue(self.nb().cut(self.root / api.CUT_NAME, T0, "operator"))
        self.refused(lambda: self.call(), "cut switch")
        self.refused(lambda: api.open_envelope(1.0, "orch test", root=self.root, clock=lambda: T0),
                     "cut switch")
        self.assertEqual(self.sent, [])
        self.assertTrue(self.nb().reset(self.root / api.CUT_NAME, T0))
        self.assertFalse(api.cut_set())
        if os.name == "nt":  # the broker itself refuses off Windows
            self.call()
            self.assertEqual(len(self.sent), 1)

    def test_one_resolver_for_every_reader(self):
        self.assertEqual(api.cut_path(), self.root / api.CUT_NAME)  # setUp patched ROOT: read per call
        self.assertTrue(self.nb().cut(api.cut_path(), T0, "operator"))
        self.assertTrue(api.cut_set())
        other = self.root / "elsewhere"
        with mock.patch.object(api, "ROOT", other):
            self.assertEqual(api.cut_path(), other / api.CUT_NAME)
            self.assertFalse(api.cut_set())

    # ---- CUTSWITCH1FIX2 F2 NEG: call()/open_envelope() read the one live cut, never a ledger root's ----
    def test_neg_call_and_envelope_read_the_live_cut_not_the_ledger_root(self):
        ledger = self.root / "ledger"
        self.assertTrue(self.nb().cut(api.cut_path(), T0, "operator"))  # the file hold() reads

        def call(**kw):
            return api.call(HAIKU, "sys", MSG, 100, "orch test", clock=lambda: T0, reader=lambda: KEY,
                            post=self.post, **kw)
        # a ledger root first: before the fix it read ledger/cut.json (absent) and sent
        self.refused(lambda: call(root=ledger), "cut switch")
        self.refused(lambda: api.open_envelope(1.0, "orch test", root=ledger, clock=lambda: T0), "cut switch")
        self.refused(call, "cut switch")
        self.refused(lambda: api.open_envelope(1.0, "orch test", clock=lambda: T0), "cut switch")
        self.assertFalse(ledger.exists())  # refused before any ledger write
        self.assertTrue(self.nb().reset(api.cut_path(), T0))
        self.assertTrue(self.nb().cut(ledger / api.CUT_NAME, T0, "decoy"))
        self.assertFalse(api.cut_set())  # a ledger root's cut.json is not the switch

    def test_unreadable_switch_is_cut(self):
        (self.root / api.CUT_NAME).write_text("{bad", encoding="utf-8")
        self.refused(lambda: self.call(), "cut switch")
        self.assertEqual(self.sent, [])

    def test_breaker_module_failing_to_load_is_cut(self):
        with mock.patch.object(api, "_breaker", side_effect=ImportError("gone")):
            self.assertTrue(api.cut_set())


LAST = datetime(2027, 1, 24, tzinfo=timezone.utc)  # APICREDIT4: where "ultra" ends (the start of its last day)


class NewGrantTest(unittest.TestCase):
    """APICREDIT4: the grant of 24 December 2026 ("ultra", 200.00 USD) on the module's real table.
    A temp root, a snapshot the test writes itself, an injected clock, a fake reader and transport."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sent = []
        pin = mock.patch.object(api, "ROOT", self.root)
        pin.start()
        self.addCleanup(pin.stop)

    def snap(self, ultra=200.0, at="2026-12-28T00:00:00Z", **more):
        o = {"version": 1, "at": at, "remaining": {"max": 0.0, "ultra": ultra, **more}}
        (self.root / api.CREDITS_NAME).write_text(json.dumps(o), encoding="utf-8")

    def post(self, url, headers, body, timeout):
        self.sent.append(url)
        return 200, ok_body()

    def bookings(self, now):
        kw = {"root": self.root, "clock": lambda: now}
        io_ = {"reader": lambda: KEY, "post": self.post}
        return {"call": lambda: api.call(HAIKU, "sys", MSG, 100, "orch test", **kw, **io_),
                "send": lambda: api.send("prescreen", HAIKU, "sys", MSG, 100, **kw, **io_),
                "envelope": lambda: api.open_envelope(1.0, "orch test", **kw),
                "target": lambda: api.daily_target(self.root, now)}

    def refused(self, fn, needle, sent=0):
        with self.assertRaises(api.ApiRefused) as cm:
            fn()
        self.assertIn(needle, str(cm.exception))
        self.assertEqual(len(self.sent), sent, "a refusal comes before any request")

    def test_neg_nothing_is_sent_from_24_january_on(self):
        self.snap(ultra=50.0, at="2027-01-23T00:00:00Z")
        self.bookings(LAST.timestamp() - 1)["call"]()  # 23 January 23:59:59 UTC: the last second that sends
        self.assertEqual(len(self.sent), 1)
        booked = (self.root / api.LEDGER_NAME).read_bytes()
        # 24 January 00:00 UTC on: the real credit still runs to 13:51 that day, the broker is one day early
        for when in (LAST, LAST.replace(hour=13, minute=50), LAST.replace(hour=13, minute=52),
                     datetime(2027, 1, 25, tzinfo=timezone.utc), datetime(2027, 2, 1, 12, tzinfo=timezone.utc)):
            for what, fn in self.bookings(when.timestamp()).items():
                with self.subTest(booking=what, when=when.isoformat()):
                    self.refused(fn, "API credit period over", sent=1)
        self.assertEqual((self.root / api.LEDGER_NAME).read_bytes(), booked)  # nothing was booked after it

    def test_neg_a_snapshot_over_the_grant_is_refused(self):
        now = datetime(2026, 12, 28, 12, tzinfo=timezone.utc).timestamp()
        for ultra in (200.01, 200.000001, 330.14, 1e9, "200.00", True, None, -0.01):
            self.snap(ultra=ultra)
            for what, fn in self.bookings(now).items():
                with self.subTest(ultra=ultra, booking=what):
                    self.refused(fn, "api_credits.json invalid: remaining")
        self.snap(ultra=0.0, max=100.01)  # the ended grant keeps its own bound
        self.refused(self.bookings(now)["call"], "api_credits.json invalid: remaining")
        self.assertFalse((self.root / api.LEDGER_NAME).exists())  # refused before any ledger write
        self.snap(ultra=200.00)  # the whole grant is a valid reading
        self.bookings(now)["call"]()
        self.assertEqual(len(self.sent), 1)

    def test_the_new_grant_gives_a_daily_target(self):
        self.assertEqual(api.CREDIT_GRANTS, {"max": (100.00, datetime(2026, 12, 18, tzinfo=timezone.utc)),
                                             "ultra": (200.00, LAST)})
        now = datetime(2026, 12, 28, 12, tzinfo=timezone.utc).timestamp()
        self.snap(ultra=200.00)
        today, target, lefts = api.daily_target(self.root, now)
        self.assertEqual(today, 0.0)
        self.assertAlmostEqual(target, 200.0 / 27, places=9)  # 28 December .. 23 January: 27 days, about 7.41 USD
        self.assertEqual(lefts, [("max", 0.0, date(2026, 12, 17)), ("ultra", 200.0, date(2027, 1, 23))])
        self.assertEqual(api.margin(200.0), 10.0)  # the 5 % margin is as it was
        with open(self.root / api.LEDGER_NAME, "w", encoding="utf-8") as f:  # today's spend: 2x the target
            f.write(json.dumps({"ts": now - 60, "usd": round(2 * 200.0 / 27, 6), "purpose": "night"}) + "\n")
        self.refused(self.bookings(now)["call"], "daily stop: 2x target")
        self.snap(ultra=14.0, at="2027-01-23T00:00:00Z")  # the last day: what is left is the target
        self.assertEqual(api.daily_target(self.root, LAST.timestamp() - 3600)[1], 14.0)

    # APICREDIT4FIX (CDX-APICREDIT4 F1): the grant before this one was also called "ultra"

    def test_neg_a_reading_of_the_old_grant_is_refused(self):
        now = datetime(2026, 12, 29, 12, tzinfo=timezone.utc).timestamp()
        self.snap(ultra=129.6, at="2026-12-19T17:14:18Z")  # the review's repro: the reading of 19 December
        for what, fn in self.bookings(now).items():
            with self.subTest(booking=what):
                self.refused(fn, "api_credits.json invalid: at before the ultra grant began: an old reading")
        with self.assertRaises(api.ApiRefused):
            api.credit_left(self.root, now, [])
        self.assertFalse((self.root / api.LEDGER_NAME).exists())  # refused before any ledger write

    def test_a_reading_at_the_start_of_the_grant_is_accepted(self):
        self.assertEqual(api.CREDIT_STARTS, {"ultra": datetime(2026, 12, 24, tzinfo=timezone.utc)})
        now = datetime(2026, 12, 29, 12, tzinfo=timezone.utc).timestamp()
        for n, at in enumerate(("2026-12-24T00:00:00Z", "2026-12-24T00:00:00.000000Z", "2026-12-24T00:00:01Z"), 1):
            with self.subTest(at=at):
                self.snap(ultra=129.6, at=at)
                self.assertAlmostEqual(api.daily_target(self.root, now)[1], 129.6 / 26, places=9)
                self.bookings(now)["call"]()
                self.assertEqual(len(self.sent), n)
        self.snap(ultra=129.6, at="2026-12-24T00:00:00Z")  # read in the grant's own first second
        self.bookings(datetime(2026, 12, 24, tzinfo=timezone.utc).timestamp())["call"]()
        self.assertEqual(len(self.sent), 4)

    def test_neg_a_reading_one_second_before_the_start_is_refused(self):
        now = datetime(2026, 12, 29, 12, tzinfo=timezone.utc).timestamp()
        for at in ("2026-12-23T23:59:59Z", "2026-12-23T23:59:59.999999Z", "2026-12-23T00:00:00Z",
                   "2026-12-01T00:00:00Z", "2025-12-25T00:00:00Z"):
            self.snap(ultra=129.6, at=at)
            for what, fn in self.bookings(now).items():
                with self.subTest(at=at, booking=what):
                    self.refused(fn, "at before the ultra grant began")
        self.snap(ultra=0.0, at="2026-12-23T23:59:59Z")  # an empty old reading is an old reading too
        self.refused(self.bookings(now)["call"], "at before the ultra grant began")
        self.assertFalse((self.root / api.LEDGER_NAME).exists())

    def test_a_grant_without_a_start_or_past_its_end_has_no_start_check(self):
        now = datetime(2026, 12, 29, 12, tzinfo=timezone.utc).timestamp()
        self.snap(ultra=129.6, at="2026-12-19T17:14:18Z")
        for starts in ({}, {"max": datetime(2026, 12, 24, tzinfo=timezone.utc)},  # "max" ended on 18 December
                       {"other": datetime(2026, 12, 24, tzinfo=timezone.utc)}):  # a name the table does not hold
            with self.subTest(starts=sorted(starts)), mock.patch.object(api, "CREDIT_STARTS", starts):
                today, target, lefts = api.daily_target(self.root, now)  # as before the fix
                self.assertAlmostEqual(target, 129.6 / 26, places=9)
                self.assertEqual(lefts[1][1], 129.6)
        # after the grant's end the old reading is refused as before, by the period's end
        self.refused(self.bookings(LAST.timestamp())["call"], "API credit period over")

    # APICREDIT4FIX2 (CDX-APICREDIT4FIX F1/F2): the old reading is the one fault a new Console reading cures

    def test_the_old_reading_refusal_has_its_own_type(self):
        self.assertTrue(issubclass(api.OldReading, api.ApiRefused))  # every caller that refuses still refuses
        now = datetime(2026, 12, 29, 12, tzinfo=timezone.utc).timestamp()
        self.snap(ultra=129.6, at="2026-12-19T17:14:18Z")
        calls = {**self.bookings(now), "credits": lambda: api._credits(self.root, now),
                 "left": lambda: api.credit_left(self.root, now, [])}
        for what, fn in calls.items():
            with self.subTest(call=what), self.assertRaises(api.ApiRefused) as cm:
                fn()
            self.assertIs(type(cm.exception), api.OldReading, what)
        self.assertEqual(self.sent, [])

    def test_neg_no_other_snapshot_fault_is_an_old_reading(self):
        now = datetime(2026, 12, 29, 12, tzinfo=timezone.utc).timestamp()
        faults = {"later than now": lambda: self.snap(at="2026-12-29T12:00:01Z"),
                  "over the grant": lambda: self.snap(ultra=200.01),
                  "bad at": lambda: self.snap(at="2026-12-28"),
                  "bad names": lambda: self.snap(other=1.0),
                  "old and over the grant": lambda: self.snap(ultra=200.01, at="2026-12-19T17:14:18Z"),
                  "not JSON": lambda: (self.root / api.CREDITS_NAME).write_text("{", encoding="utf-8")}
        for what, write in faults.items():
            write()
            with self.subTest(fault=what), self.assertRaises(api.ApiRefused) as cm:
                api._credits(self.root, now)
            self.assertIs(type(cm.exception), api.ApiRefused, what)
        self.snap(ultra=129.6, at="2026-12-19T17:14:18Z")  # past the grant's end the period is over, nothing to read
        with self.assertRaises(api.ApiRefused) as cm:
            self.bookings(LAST.timestamp())["call"]()
        self.assertIs(type(cm.exception), api.ApiRefused)
        self.assertEqual(self.sent, [])

if __name__ == "__main__":
    unittest.main()
