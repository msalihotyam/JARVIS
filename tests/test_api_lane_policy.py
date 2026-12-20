"""APILANE1: the overflow-lane decision (scripts/api_lane_policy.py). Pure; no clock, no I/O."""

import ast
import importlib.util
import itertools
import re
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from tests import adversarial

ROOT = Path(__file__).resolve().parents[1]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pol = _load("api_lane_policy", "scripts/api_lane_policy.py")
SOURCE = (ROOT / "scripts" / "api_lane_policy.py").read_text(encoding="utf-8")
FORBIDDEN_MODEL = "fa" + "ble"
TODAY = date(2026, 11, 27)
SLICE = {"id": "X1", "tier": "T1", "class": "B", "files": ["jarvis/x.py", "tests/test_x.py"], "api_ok": True}


def state(**kw):
    st = {"subscription_blocked": "yes", "ready_slices": [dict(SLICE)], "envelope_remaining_usd": 100.0,
          "per_slice_cap_usd": 20.0, "lanes_open": 0, "running_cost_usd": 0.0,
          "credits": [{"remaining_usd": 50.0, "expires": date(2027, 3, 1)}], "ledger_ok": True, "snapshot_age_s": 60,
          "today": TODAY,
          "today_spent_usd": 0.0, "daily_target_usd": 30.0, "max_lanes": 1}
    st.update(kw)
    return st


class IntSub(int):  # CDX F1: subclasses that lie about their value must never be read as valid
    def __float__(self):
        return 5.0


class FloatSub(float):
    pass


class DictSub(dict):
    pass


class ListSub(list):
    pass


class EqStr(str):
    __hash__ = str.__hash__

    def __eq__(self, other):
        return True

    def __ne__(self, other):
        return False


MODULES = {"math", "posixpath", "re", "unicodedata", "datetime", "typing"}
FROM_OK = {("datetime", "date"), ("typing", "NamedTuple")}  # CDX F2: (module, name) pairs, never a module


MODULE_ATTRS_OK = {"math.isfinite", "math.copysign", "posixpath.normpath", "re.compile", "re.match",
                   "re.split", "re.search", "re.I", "unicodedata.category", "unicodedata.normalize"}


def purity_violations(source):
    out = []
    tree = ast.parse(source)
    # CDX-APILANE1FIX F1: a module name is legal only as the direct value of an allowlisted attribute
    ok_refs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
               and f"{n.value.id}.{n.attr}" in MODULE_ATTRS_OK}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(a.name not in MODULES or a.asname for a in node.names):
                out.append(ast.dump(node))
        elif isinstance(node, ast.ImportFrom):
            if node.level or any((node.module, a.name) not in FROM_OK or a.asname for a in node.names):
                out.append(ast.dump(node))
        elif isinstance(node, ast.Name):
            if node.id.startswith("__") or node.id in {"open", "eval", "exec", "compile", "input", "globals",
                                                       "breakpoint", "getattr", "setattr", "vars", "print"}:
                out.append(node.id)
            elif node.id in MODULES and id(node) not in ok_refs:
                out.append(f"bare {node.id}")  # alias, argument, store or del of a module
        elif isinstance(node, ast.Attribute):
            # F2 probe: frame/traceback introspection (gi_frame.f_globals) reaches module globals and builtins
            if node.attr.startswith(("__", "gi_", "cr_", "ag_", "f_", "tb_")) or node.attr in {"now", "today", "utcnow", "time", "environ", "system", "popen", "read_text",
                             "write_text", "open"}:
                out.append(node.attr)
            elif isinstance(node.value, ast.Name) and node.value.id in MODULES and f"{node.value.id}.{node.attr}" not in MODULE_ATTRS_OK:
                out.append(f"{node.value.id}.{node.attr}")  # module attrs: allowlist only
    return out


def late_state(**kw):  # month-end window: a December 2026 lot expiring in 3 days with 50 > cap left (opus: APIOPEN1)
    kw.setdefault("today", date(2026, 12, 24))
    kw.setdefault("credits", [{"remaining_usd": 50.0, "expires": date(2026, 12, 27)}])
    return state(**kw)


class AcceptanceTests(unittest.TestCase):
    def test_open_when_blocked_ready_covered_none_open_fresh(self):  # A1, A2
        d = pol.decide(state(ready_slices=[{**SLICE, "id": "T2X", "tier": "T2", "files": ["jarvis/n6_gate.py"]},
                                           dict(SLICE)]))
        self.assertEqual(d, pol.Decision("OPEN", "", "sonnet", "high", "X1"))

    def test_each_missing_open_condition_closes(self):  # A2, A6
        for kw in ({"subscription_blocked": "no"}, {"subscription_blocked": "unknown"}, {"ready_slices": []},
                   {"envelope_remaining_usd": 19.99}, {"lanes_open": 1}, {"snapshot_age_s": pol.SNAPSHOT_MAX_S + 1}, {"ledger_ok": False},
                   {"credits": [{"remaining_usd": 19.0, "expires": date(2027, 1, 5)}]},
                   {"credits": [{"remaining_usd": 90.0, "expires": date(2026, 11, 26)}]}):  # expired lot
            with self.subTest(kw=kw):
                d = pol.decide(state(**kw))
                self.assertEqual(d.kind, "CLOSED")
                self.assertTrue(d.reason)

    def test_month_end_opens_while_subscription_runs_and_allows_opus(self):  # A3
        self.assertEqual(pol.decide(late_state(subscription_blocked="no")).model, "sonnet")
        d = pol.decide(late_state(subscription_blocked="no", ready_slices=[{**SLICE, "model": "opus"}]))
        self.assertEqual((d.kind, d.model, d.effort), ("OPEN", "opus", "high"))
        self.assertEqual(pol.decide(late_state(subscription_blocked="unknown")).kind, "CLOSED")

    def test_month_end_margin_and_inert_after_27th(self):  # A3
        at_margin = [{"remaining_usd": 20.0, "expires": date(2026, 12, 31)}]  # late_state today 12-24: K28 window
        self.assertEqual(pol.decide(late_state(subscription_blocked="no", credits=at_margin)).kind, "CLOSED")
        self.assertEqual(pol.decide(late_state(subscription_blocked="no", today=date(2026, 12, 2),
                                               credits=[{"remaining_usd": 20.0, "expires": date(2026, 12, 5)}])).kind,
                         "CLOSED")  # pre-K28 rule keeps the same margin
        self.assertEqual(pol.decide(late_state(subscription_blocked="no", today=date(2026, 12, 28))).kind, "CLOSED")
        self.assertEqual(pol.decide(state(subscription_blocked="no", today=date(2026, 12, 2),
                                          credits=[{"remaining_usd": 50.0, "expires": date(2026, 12, 13)}])).kind,
                         "CLOSED")  # 11 days out: outside the 5-day window (pre-K28 rule)

    def test_eligible_t1_clean_files_not_security(self):  # A4
        self.assertTrue(pol.eligible(SLICE))
        self.assertTrue(pol.eligible({"tier": "T1", "class": "C", "owned_files": ["jarvis/a.py"], "api_ok": True}))

    def test_stop_conditions_with_a_lane_open(self):  # A5, A6
        for kw, why in (({"running_cost_usd": 20.0}, "per-slice cap reached"),
                        ({"envelope_remaining_usd": 0.0}, "envelope exhausted"),
                        ({"snapshot_age_s": pol.SNAPSHOT_MAX_S + 1}, "credit snapshot older than 14 days"),
                        ({"ledger_ok": False}, "ledger unreadable"),
                        ({"credits": []}, "credit exhausted"),
                        ({"lanes_open": 2}, "too many overflow lanes")):
            with self.subTest(kw=kw):
                self.assertEqual(pol.decide(state(**{"lanes_open": 1, **kw})), pol.stop(why))
        self.assertEqual(pol.decide(state(lanes_open=1, running_cost_usd=19.99)).kind, "CLOSED")
        self.assertEqual(pol.decide(state(running_cost_usd=20.0)), pol.stop("per-slice cap reached"))  # no lane


class UnknownInputTests(unittest.TestCase):  # N1
    def test_hostile_numbers_in_every_numeric_field(self):  # unreadable lane count = STOP (CLREV F1)
        for key in ("envelope_remaining_usd", "per_slice_cap_usd", "lanes_open", "running_cost_usd", "snapshot_age_s"):
            want = "STOP" if key == "lanes_open" else "CLOSED"
            adversarial.each(self, adversarial.HOSTILE_NUMBERS,
                             lambda v, k=key, w=want: self.assertEqual(pol.decide(state(**{k: v})).kind, w))

    def test_unknown_input_with_a_lane_open_stops(self):  # CLREV F1
        for key in ("envelope_remaining_usd", "per_slice_cap_usd", "running_cost_usd", "snapshot_age_s"):
            adversarial.each(self, adversarial.HOSTILE_NUMBERS,
                             lambda v, k=key: self.assertEqual(pol.decide(state(lanes_open=1, **{k: v})).kind, "STOP"))
        for kw in ({"subscription_blocked": "YES"}, {"subscription_blocked": None}, {"today": None},
                   {"today": date(2026, 11, 25)}, {"snapshot_age_s": -1}, {"ledger_ok": None}, {"ledger_ok": 1}, {"credits": None}, {"ready_slices": None},
                   {"per_slice_cap_usd": 0}, {"per_slice_cap_usd": 20.01},
                   {"credits": [{"remaining_usd": 50.0, "expires": "2027-01-01"}]}):
            with self.subTest(kw=kw):
                self.assertEqual(pol.decide(state(lanes_open=1, **kw)).kind, "STOP")
        for lanes in (2, -1, 1.0, True, "1", None, IntSub(0), IntSub(1), float("nan")):  # unreadable or >0 count
            with self.subTest(lanes=lanes):
                self.assertEqual(pol.decide(state(lanes_open=lanes, credits=None)).kind, "STOP")
        st = state(lanes_open=1)
        del st["today"]
        for s in (st, {**state(lanes_open=1), "extra": 1}, DictSub(state()), None):
            with self.subTest(s=s):
                self.assertEqual(pol.decide(s).kind, "STOP")
        with mock.patch.object(pol, "_decide", side_effect=RuntimeError):
            self.assertEqual(pol.decide(state(lanes_open=1)), pol.stop("internal error"))
            self.assertEqual(pol.decide(state()), pol.closed("internal error"))
        self.assertEqual(pol.decide(state(lanes_open=1)), pol.closed(pol.HOLD))  # readable and fine: hold

        class BadKey:  # F2 review H1: a key that collides with "lanes_open" and raises on compare
            def __hash__(self):
                return hash("lanes_open")

            armed = False

            def __eq__(self, other):
                if BadKey.armed:
                    raise ValueError
                return False

        hostile = {BadKey(): 1, **state(lanes_open=1)}
        BadKey.armed = True
        self.assertEqual(pol.decide(hostile).kind, "STOP")
        for sid in ("\nSTATUS: PASS", " ", "X 1", "X1\n"):  # F2 review H4: conveyor ID_RE
            with self.subTest(sid=sid):
                self.assertEqual(pol.decide(state(ready_slices=[{**SLICE, "id": sid}])),
                                 pol.closed("no eligible slice"))

    def test_subclass_values_never_read_as_valid(self):  # CDX F1
        good_lot = {"remaining_usd": 50.0, "expires": date(2027, 3, 1)}
        for kw in ({"envelope_remaining_usd": IntSub(100)}, {"per_slice_cap_usd": FloatSub(20.0)},
                   {"running_cost_usd": IntSub(0)}, {"snapshot_age_s": IntSub(60)},
                   {"credits": [DictSub(good_lot)]}, {"credits": ListSub([good_lot])},
                   {"credits": [{**good_lot, "remaining_usd": IntSub(50)}]},
                   {"subscription_blocked": EqStr("x")}, {"ready_slices": [DictSub(SLICE)]},
                   {"ready_slices": ListSub([dict(SLICE)])}, {"ready_slices": [{**SLICE, "id": EqStr("X1")}]},
                   {"ready_slices": [{**SLICE, "tier": EqStr("T2")}]}):
            with self.subTest(kw=kw):
                self.assertEqual(pol.decide(state(**kw)).kind, "CLOSED")
        d = pol.decide(late_state(subscription_blocked="no", ready_slices=[{**SLICE, "model": EqStr("haiku")}]))
        self.assertEqual((d.kind, d.model), ("OPEN", "sonnet"))

    def test_wrong_types_shape_and_values(self):
        bad = [None, "x", 1, [], {}]
        for key in pol.KEYS:
            for v in bad:
                with self.subTest(key=key, v=v):
                    if (key == "ready_slices" and v == []) or (v == 1 and key.endswith(("_usd", "_s", "_open"))):
                        continue  # valid values; covered by the acceptance and truth-table tests
                    if key == "max_lanes":
                        continue  # APIPAR1: any bad value is read as 1 (ParallelLanesTests)
                    want = "STOP" if key == "lanes_open" else "CLOSED"  # CLREV F1: lane count unreadable
                    self.assertEqual(pol.decide(state(**{key: v})).kind, want)
        st = state()
        del st["today"]
        for s, want in ((None, "STOP"), ([], "STOP"), ("state", "STOP"), (st, "CLOSED"),
                        ({**state(), "extra": 1}, "CLOSED")):
            self.assertEqual(pol.decide(s).kind, want)
        for kw in ({"subscription_blocked": "YES"}, {"subscription_blocked": True},
                   {"today": datetime(2026, 11, 27, 12)}, {"per_slice_cap_usd": 20.01}, {"per_slice_cap_usd": 0},
                   {"credits": [{"remaining_usd": 50.0}]}, {"credits": [{"remaining_usd": 50.0, "expires": "2027-01-01"}]},
                   {"credits": [{"remaining_usd": 50.0, "expires": date(2027, 1, 1), "x": 1}]},
                   {"credits": [{"remaining_usd": float("nan"), "expires": date(2027, 1, 1)}]},
                   {"ready_slices": [{**SLICE, "id": None}]}, {"ready_slices": ["X1"]}):
            with self.subTest(kw=kw):
                self.assertEqual(pol.decide(state(**kw)).kind, "CLOSED")


class EligibilityTests(unittest.TestCase):  # N2
    def test_not_eligible(self):
        for s in ({**SLICE, "tier": "T2", "files": ["jarvis/risk_table.py"]}, {**SLICE, "tier": "T0"}, {**SLICE, "tier": "t1"},
                  {k: v for k, v in SLICE.items() if k != "tier"}, {**SLICE, "class": "security"},
                  {**SLICE, "class": " Security "}, {**SLICE, "class": None}, {**SLICE, "files": []},
                  {**SLICE, "files": "jarvis/x.py"}, {**SLICE, "files": ["jarvis/x.py", 3]},
                  {**SLICE, "owned_files": [".env"]}, None, "X1",
                  {k: v for k, v in SLICE.items() if k != "class"}, {**SLICE, "class": "A"},  # CLREV F2: unmarked
                  {**SLICE, "class": "b"}, {**SLICE, "class": " B"}, {**SLICE, "class": ""},
                  {**SLICE, "class": EqStr("A")}, {**SLICE, "tier": EqStr("T2")}, DictSub(SLICE),  # CDX F1
                  {**SLICE, "files": ListSub(["jarvis/x.py"])}, {**SLICE, "files": [EqStr("jarvis/x.py")]},
                  # F2 review H2: a folder, extensionless or ".." entry would cover R1 files (conveyor grant gate)
                  *({**SLICE, "files": [p]} for p in ("jarvis", "jarvis/", "build", "a/../build", "dev",
                                                       "dev/dashboard", ".git", ".git/config", "tests",
                                                       "jarvis/./x.py/..", "jarvis/x y.py"))):
            with self.subTest(s=s):
                self.assertFalse(pol.eligible(s))
        self.assertTrue(pol.eligible({**SLICE, "class": "C"}))

    def test_r1_security_names_are_protected(self):  # CLREV F3
        for d in pol.GRANT_DENY:
            for p in (f"jarvis/{d}x.py", f"jarvis/{d.upper()}x.py", f"docs/a/x{d.title()}"):
                with self.subTest(p=p):
                    self.assertTrue(pol.protected(p))
                    self.assertFalse(pol.eligible({**SLICE, "files": ["jarvis/x.py", p]}))
        for p in ("jarvis/policy_proxy.py", "jarvis/memory.py", "jarvis/trusted_exec.py", "jarvis/talk_redact.py",
                  "jarvis/Auth/x.py", "build/x.md", "jarvis/pοlicy.py", "jarvis/ｐolicy.py", "jarvis/sеcret.py"):
            with self.subTest(p=p):
                self.assertTrue(pol.protected(p))

    def test_protected_files(self):
        for p in ("data/jarvis.db", "data\\x.json", "uv.lock", ".env.local", ".claude/settings.json",
                  ".github/workflows/ci.yml", "scripts/conveyor.py", "scripts/api_lane_policy.py", "jarvis/key.pem",
                  "jarvis/skip_list.py", "jarvis/load-sensitive.json", "AGENTS.md", "dev/dashboard/x.js",
                  "../x.py", "/x.py", "jarvis/*.py", "jarvis/x.py:s", "CLAUDE~1/x", "x/.jarvis/a",
                  *adversarial.HOSTILE_PATH_PARTS[:31]):
            with self.subTest(p=p):
                self.assertFalse(pol.eligible({**SLICE, "files": ["jarvis/x.py", p]}))

    def test_mirror_matches_conveyor(self):
        conv = _load("conveyor_apilane1", "scripts/conveyor.py")
        self.assertEqual(pol.GRANT_DENY, conv.GRANT_DENY)  # CLREV F3
        corpus = (*adversarial.HOSTILE_PATH_PARTS, "jarvis/x.py", "tests/test_x.py", "docs/a.md", "jarvis/riot/a.py",
                  "scripts/test_parallel.py", "a/CLAUDE.md", "jarvis/allowlist.py", "x.sqlite3", ".Env", "data",
                  "jarvis/policy.py", "jarvis/Secret_x.py", "jarvis\\token.py", "docs/release.md")
        for p in corpus:
            with self.subTest(p=p):
                if (conv.codex_veto(p) or p.lower() in conv.PROTECTED_FILES or conv.SKIPLIST_RE.search(p)
                        or any(d in p.replace("\\", "/").lower() for d in conv.GRANT_DENY)):
                    self.assertTrue(pol.protected(p))  # the lane set is a superset of the conveyor's
                self.assertEqual(bool(pol.codex_veto(p)), bool(conv.codex_veto(p)))
                self.assertEqual(bool(pol.protected_path(p)), bool(conv.protected_path(p)))


class TruthTableTests(unittest.TestCase):  # N3, A6, N5
    def test_open_only_in_the_allowed_rows(self):
        daily = {"ok": (0.0, 30.0), "1x": (30.0, 30.0), "2x": (60.0, 30.0), "zero": (0.0, 0.0)}  # (spent, target)
        rows = itertools.product(("yes", "no", "unknown"), (True, False), (True, False), (0, 1), (True, False),
                                 (True, False), daily)
        for blocked, elig, env, lanes, fresh, late, day in rows:
            make = late_state if late else state
            d = pol.decide(make(subscription_blocked=blocked, lanes_open=lanes,
                                ready_slices=[{**SLICE, "model": "opus", "tier": "T1" if elig else "T2",
                                               "files": SLICE["files"] if elig else ["jarvis/risk_table.py"]}],
                                envelope_remaining_usd=100.0 if env else 10.0, snapshot_age_s=60 if fresh else pol.SNAPSHOT_MAX_S + 1,
                                today_spent_usd=daily[day][0], daily_target_usd=daily[day][1]))
            want = ((blocked == "yes" or (late and blocked == "no")) and elig and env and lanes == 0 and fresh
                    and day == "ok")
            with self.subTest(row=(blocked, elig, env, lanes, fresh, late, day), d=d):
                if lanes == 1 and fresh:  # K28: 2x (or an unusable target) stops; 1x lets the slice finish
                    self.assertEqual(d, pol.stop("daily stop: 2x target") if day in ("2x", "zero") else pol.closed(pol.HOLD))
                self.assertEqual(d.kind == "OPEN", want)
                if d.kind == "OPEN":
                    self.assertEqual((d.model, d.effort), ("opus" if late else "sonnet", "high"))
                else:
                    self.assertEqual(d.model, "")
                    self.assertTrue(0 < len(d.reason) <= 40)
                if lanes == 1 and not fresh:
                    self.assertEqual(d.kind, "STOP")


class DateTests(unittest.TestCase):  # N4
    def test_month_end_never_outside_december_2026(self):
        for today, exp in ((date(2026, 11, 28), date(2026, 11, 30)), (date(2026, 12, 29), date(2027, 1, 1)),
                           (date(2027, 12, 27), date(2027, 12, 31)), (date(2026, 12, 27), date(2026, 12, 26)),
                           (date(2025, 12, 27), date(2025, 12, 31))):
            credits = [{"remaining_usd": 50.0, "expires": exp}, {"remaining_usd": 50.0, "expires": date(2028, 1, 1)}]
            with self.subTest(today=today, exp=exp):
                self.assertFalse(pol.month_end([(50.0, exp)], today, 20.0))
                d = pol.decide(state(subscription_blocked="no", today=today, credits=credits,
                                     ready_slices=[{**SLICE, "model": "opus"}]))
                self.assertEqual(d.kind, "CLOSED")

    def test_clock_going_backwards_closes(self):
        for kw in ({"snapshot_age_s": -1}, {"snapshot_age_s": -0.5}, {"today": date(2026, 11, 25)}):
            with self.subTest(kw=kw):
                self.assertEqual(pol.decide(state(**kw)), pol.closed("clock went backwards"))
        self.assertEqual(pol.decide(late_state(snapshot_age_s=-1)).kind, "CLOSED")


class ModelTests(unittest.TestCase):  # N5
    def test_only_sonnet_or_opus_and_no_forbidden_name(self):
        for want in ("haiku", FORBIDDEN_MODEL, "claude-opus-5-5", "OPUS", "opus"):
            for make in (state, late_state):
                with self.subTest(want=want, late=make is late_state):
                    d = pol.decide(make(ready_slices=[{**SLICE, "model": want}]))
                    expect = "opus" if (make is late_state and want == "opus") else "sonnet"
                    self.assertEqual((d.kind, d.model), ("OPEN", expect))
        self.assertNotIn(FORBIDDEN_MODEL, SOURCE.casefold())
        self.assertNotIn(FORBIDDEN_MODEL, repr(pol.__dict__.get("MODEL_SONNET")) + repr(pol.__dict__.get("MODEL_OPUS")))


DEC31 = [{"remaining_usd": 50.0, "expires": date(2026, 12, 31)}]


class K28DailyTargetTests(unittest.TestCase):  # APILANE1B A1, A3, A4, N1, N4
    def test_hostile_spend_and_target_are_unknown_input(self):
        for key in ("today_spent_usd", "daily_target_usd"):
            for lanes, want in ((0, "CLOSED"), (1, "STOP")):
                adversarial.each(self, (*adversarial.HOSTILE_NUMBERS, -1.0, -0.01, IntSub(5), FloatSub(5.0)),
                                 lambda v, k=key, n=lanes, w=want: self.assertEqual(
                                     pol.decide(state(lanes_open=n, **{k: v})),
                                     pol.closed("number or credit unreadable") if w == "CLOSED"
                                     else pol.stop("number or credit unreadable")))

    def test_open_needs_spend_under_a_positive_target(self):
        self.assertEqual(pol.decide(state(today_spent_usd=29.99)).kind, "OPEN")
        for spent, target in ((30.0, 30.0), (31.0, 30.0), (0.0, 0.0), (0, 0)):
            with self.subTest(spent=spent, target=target):
                self.assertEqual(pol.decide(state(today_spent_usd=spent, daily_target_usd=target)),
                                 pol.closed("daily target reached"))
                self.assertEqual(pol.decide(late_state(subscription_blocked="no", today_spent_usd=spent,
                                                       daily_target_usd=target)), pol.closed("daily target reached"))

    def test_running_lane_holds_past_1x_and_stops_at_2x(self):
        for spent, want in ((30.0, pol.closed(pol.HOLD)), (45.0, pol.closed(pol.HOLD)),
                            (59.99, pol.closed(pol.HOLD)), (60.0, pol.stop("daily stop: 2x target")),
                            (90.0, pol.stop("daily stop: 2x target"))):
            with self.subTest(spent=spent):
                self.assertEqual(pol.decide(state(lanes_open=1, today_spent_usd=spent)), want)
        self.assertEqual(pol.decide(state(lanes_open=1, daily_target_usd=0.0)), pol.stop("daily stop: 2x target"))
        for lanes in (None, "1", 1.0, True, IntSub(1)):
            with self.subTest(lanes=lanes):
                self.assertEqual(pol.decide(state(lanes_open=lanes, today_spent_usd=60.0)).kind, "STOP")


class K28DateTests(unittest.TestCase):  # APILANE1B A2, N2
    def test_before_early_from_the_old_rule_holds(self):
        self.assertEqual(pol.EARLY_FROM, date(2026, 12, 3))
        self.assertEqual(pol.decide(state(subscription_blocked="no", today=date(2026, 12, 2), credits=DEC31)),
                         pol.closed("subscription running"))
        d = pol.decide(state(subscription_blocked="no", today=date(2026, 12, 2),
                             credits=[{"remaining_usd": 50.0, "expires": date(2026, 12, 5)}]))
        self.assertEqual((d.kind, d.model), ("OPEN", "sonnet"))  # pre-K28 5-day rule unchanged

    def test_window_opens_from_the_3rd_to_the_26th(self):
        for day in (3, 10, 26):
            with self.subTest(day=day):
                d = pol.decide(state(subscription_blocked="no", today=date(2026, 12, day), credits=DEC31,
                                     ready_slices=[{**SLICE, "model": "opus"}]))
                self.assertEqual(d, pol.Decision("OPEN", "", "opus", "high", "X1"))  # APIOPEN1 A2: no OPUS_DAYS

    def test_window_inert_from_the_27th_and_needs_a_usable_december_credit(self):
        for today in (date(2026, 12, 27), date(2026, 12, 28), date(2027, 1, 2), date(2027, 12, 10)):
            with self.subTest(today=today):
                self.assertEqual(pol.decide(state(subscription_blocked="no", today=today,
                                                  credits=[*DEC31, {"remaining_usd": 50.0, "expires": date(2028, 1, 1)}])),
                                 pol.closed("subscription running"))
        for credits in ([{"remaining_usd": 50.0, "expires": date(2027, 1, 5)}],
                        [{"remaining_usd": 0.0, "expires": date(2026, 12, 31)},
                         {"remaining_usd": 50.0, "expires": date(2027, 1, 5)}],
                        [{"remaining_usd": 90.0, "expires": date(2026, 12, 9)},
                         {"remaining_usd": 50.0, "expires": date(2027, 1, 5)}]):  # December lot already expired
            with self.subTest(credits=credits):
                self.assertEqual(pol.decide(state(subscription_blocked="no", today=date(2026, 12, 10), credits=credits)),
                                 pol.closed("subscription running"))

    def test_window_needs_more_than_the_per_slice_cap_in_one_december_lot(self):  # APILANE1BFIX V1-V9
        def dec(*lots):
            return [{"remaining_usd": r, "expires": e} for r, e in lots]
        big_2027 = (500.0, date(2027, 1, 5))
        closed_rows = (
            (20.0, dec((20.0, date(2026, 12, 31)), big_2027)),  # V1 at cap (APICREDIT3: big lot covers the margin)
            (20.0, dec((19.99, date(2026, 12, 31)), big_2027)),  # V2 under cap
            (20.0, dec((0.01, date(2026, 12, 31)), big_2027)),  # V4 tiny December lot + non-December money
            (20.0, dec((15.0, date(2026, 12, 20)), (15.0, date(2026, 12, 31)), big_2027)),  # V5 per lot, not summed
            (5.0, dec((5.0, date(2026, 12, 31)), big_2027)),  # V6 margin follows the state's cap
            (20.0, dec((90.0, date(2026, 12, 2)), big_2027)),  # V7 expired lot
        )
        for day in (3, 10, 20, 26):  # V8 window edges
            for cap, credits in closed_rows:
                with self.subTest(day=day, cap=cap, credits=credits):
                    self.assertEqual(pol.decide(state(subscription_blocked="no", today=date(2026, 12, day),
                                                      per_slice_cap_usd=cap, credits=credits)),
                                     pol.closed("subscription running"))
            # V9 quota "yes" does not need the December margin
            self.assertEqual(pol.decide(state(today=date(2026, 12, day), credits=dec((20.0, date(2026, 12, 31)),
                                                                                    big_2027))).kind, "OPEN")
        for cap, credits, today in ((20.0, dec((20.01, date(2026, 12, 31)), big_2027), date(2026, 12, 20)),  # V3 (+big: margin)
                                    (5.0, dec((5.01, date(2026, 12, 31)), big_2027), date(2026, 12, 20)),  # V6
                                    (20.0, dec((20.01, date(2026, 12, 10)), big_2027), date(2026, 12, 10))):  # V7 expires today
            with self.subTest(cap=cap, credits=credits, today=today):
                self.assertEqual(pol.decide(state(subscription_blocked="no", today=today, per_slice_cap_usd=cap,
                                                  credits=credits)).kind, "OPEN")

    def test_quota_unknown_and_clock_backwards_still_close(self):
        at = {"today": date(2026, 12, 10), "credits": DEC31}
        self.assertEqual(pol.decide(state(subscription_blocked="unknown", **at)), pol.closed("quota line unknown"))
        self.assertEqual(pol.decide(state(subscription_blocked="no", **{**at, "snapshot_age_s": -1})),
                         pol.closed("clock went backwards"))
        self.assertEqual(pol.decide(state(subscription_blocked="no", today=date(2026, 11, 25), credits=DEC31)),
                         pol.closed("clock went backwards"))


class K28OpusTests(unittest.TestCase):  # APILANE1B A5, N3
    def opus(self, today, exp, left=50.0, model="opus"):
        d = pol.decide(state(subscription_blocked="no", today=today, ready_slices=[{**SLICE, "model": model}],
                             credits=[{"remaining_usd": left, "expires": exp}]))
        self.assertEqual(d.kind, "OPEN")
        return d.model

    # test_opus_only_within_three_days_of_expiry: replaced by ApiOpenTests (APIOPEN1 A2)

    def test_left_at_or_below_cap_never_enables_opus(self):
        for left in (20.0, 20, 19.99):
            with self.subTest(left=left):
                d = pol.decide(state(today=date(2026, 12, 16), ready_slices=[{**SLICE, "model": "opus"}],
                                     credits=[{"remaining_usd": left, "expires": date(2026, 12, 18)},
                                              {"remaining_usd": 50.0, "expires": date(2027, 3, 1)}]))
                self.assertEqual((d.kind, d.model), ("OPEN", "sonnet"))

    def test_never_a_model_other_than_sonnet_or_opus(self):
        for model in ("haiku", FORBIDDEN_MODEL, "OPUS", "claude-opus-5-5", None, 1, EqStr("opus")):
            with self.subTest(model=model):
                self.assertEqual(self.opus(date(2026, 12, 16), date(2026, 12, 18), model=model), "sonnet")


class OwnRecordExemptionTests(unittest.TestCase):  # APIELIGIBLE1
    REC, REP = "scripts/test_durations.d/FOO1.json", "build/reports/FOO1.md"
    PRODUCT = ["jarvis/x.py", "tests/test_x.py"]

    def foo(self, *extra, **kw):
        return {"id": "FOO1", "tier": "T1", "class": "B", "files": [*self.PRODUCT, self.REC, self.REP, *extra], "api_ok": True, **kw}

    def test_own_record_and_report_are_exempt(self):  # A1, A2
        self.assertTrue(pol.eligible(self.foo()))
        self.assertTrue(pol.eligible({**self.foo(), "class": "C"}))
        self.assertTrue(pol.eligible({**self.foo(), "files": list(self.PRODUCT), "owned_files": [self.REC, self.REP]}))
        d = pol.decide(state(ready_slices=[self.foo()]))
        self.assertEqual((d.kind, d.slice_id), ("OPEN", "FOO1"))

    def test_exempt_pair_alone_is_not_eligible(self):  # DECISION: a product file is still required
        self.assertFalse(pol.eligible({**self.foo(), "files": [self.REC, self.REP]}))

    def test_other_or_near_miss_paths_are_not_exempt(self):  # N1, N2
        for path in ("scripts/test_durations.d/OTHER1.json", "build/reports/OTHER1.md", "build/reports/FOO1/x.png",
                     "build/reports/../scripts/conveyor.py", self.REC + " ", " " + self.REC,
                     "Scripts/test_durations.d/FOO1.json", "scripts\\test_durations.d\\FOO1.json",
                     "build\\reports\\FOO1.md", "./" + self.REC, EqStr(self.REC)):
            with self.subTest(path=path):
                self.assertFalse(pol.eligible(self.foo(path)))

    def test_bad_id_gives_no_exemption(self):  # A2, N3
        for sid in (None, 1, ["FOO1"], EqStr("FOO1"), "foo1", "../X", "A" * 70, "A" * 65, "", "FOO1\n", "1FOO"):
            with self.subTest(sid=sid):
                s = {**self.foo(), "id": sid}
                if type(sid) is str:
                    s["files"] = [*self.PRODUCT, f"scripts/test_durations.d/{sid}.json", f"build/reports/{sid}.md"]
                self.assertFalse(pol.eligible(s))
        del_id = self.foo()
        del del_id["id"]
        self.assertFalse(pol.eligible(del_id))
        long_id = "A" * 64  # boundary: 64 characters still exempt
        self.assertTrue(pol.eligible({**self.foo(), "id": long_id, "files": [
            *self.PRODUCT, f"scripts/test_durations.d/{long_id}.json", f"build/reports/{long_id}.md"]}))

    def pair(self, sid):
        return {**self.foo(), "id": sid, "files": [
            *self.PRODUCT, f"scripts/test_durations.d/{sid}.json", f"build/reports/{sid}.md"]}

    def test_vetoed_report_name_gives_no_exemption(self):  # APIELIGIBLE1FIX CDX F1: device / instruction names
        devices = [f"{d}{i}" for d in ("COM", "LPT") for i in range(1, 10)]
        for sid in ("CON", "PRN", "AUX", "NUL", *devices, "CLAUDE", "AGENTS", "RIOT", "RIOT-X"):
            with self.subTest(sid=sid):
                self.assertTrue(pol.SLICE_ID_RE.fullmatch(sid) and pol.ID_RE.fullmatch(sid))  # the id itself is valid
                self.assertTrue(pol.codex_veto(f"build/reports/{sid}.md"))
                self.assertFalse(pol.eligible(self.pair(sid)))
                self.assertFalse(pol.eligible({**self.foo(), "id": sid, "files": [*self.PRODUCT, f"build/reports/{sid}.md"]}))
                self.assertFalse(pol.eligible({**self.foo(), "id": sid, "files": [
                    *self.PRODUCT, f"scripts/test_durations.d/{sid}.json"]}))

    def test_near_miss_names_stay_exempt(self):  # APIELIGIBLE1FIX: only the vetoed names lose the exemption
        for sid in ("CONX", "CON-1", "COM0", "COM10", "LPT0", "NULL", "AUXFIX1", "CLAUDE1", "AGENTS-2"):
            with self.subTest(sid=sid):
                self.assertFalse(pol.codex_veto(f"build/reports/{sid}.md"))
                self.assertTrue(pol.eligible(self.pair(sid)))

    def test_protected_paths_still_refused(self):  # A3, N4
        for path in ("scripts/conveyor.py", "scripts/test_durations.json", "scripts/ci.ps1", ".claude/x.md",
                     "data/x", "uv.lock"):
            with self.subTest(path=path):
                self.assertTrue(pol.protected(path))
                self.assertFalse(pol.eligible(self.foo(path)))

    def test_tier_and_class_rules_unchanged(self):  # A4, N5
        for kw in ({"class": None}, {"class": "A"}, {"tier": "T2", "files": ["jarvis/card_grant.py"]}):
            with self.subTest(kw=kw):
                s = {**self.foo(), **kw}
                if kw.get("class") is None and "class" in kw:
                    del s["class"]
                self.assertFalse(pol.eligible(s))
        self.assertFalse(pol.eligible(DictSub(self.foo())))
        self.assertFalse(pol.eligible({**self.foo(), "files": ListSub(self.foo()["files"])}))


class T2EligibilityTests(unittest.TestCase):  # APILANET2
    T2 = {"id": "BAR2", "tier": "T2", "files": ["jarvis/x.py", "tests/test_x.py"], "api_ok": True}
    # one path per STRICT entry, not caught by protected(), so only the STRICT check refuses it
    STRICT_HITS = ("scripts/conveyor_x.py", "scripts/api_lane_policy.py", "scripts/conveyor_api.py",
                   "scripts/orchbot.py", "jarvis/n6_gate.py", "jarvis/dora_screen.py", "jarvis/brain_port.py",
                   "jarvis/brain_runtime.py", "jarvis/brain_session.py", "jarvis/risk_table.py", "jarvis/card_grant.py",
                   "jarvis/phone_approve.py", "jarvis/workers/a/b.py", "jarvis/hotkey.py", "jarvis/credentials.md",
                   "jarvis/approve.py", "docs/CLAUDE.md", "docs/lane_rules.md", ".claude/x.md",
                   "tests/test_load_sensitive.py")
    UNPROTECTED_STRICT = ("jarvis/n6_gate.py", "jarvis/dora_screen.py", "jarvis/brain_port.py", "jarvis/brain_runtime.py",
                          "jarvis/brain_session.py", "jarvis/risk_table.py", "jarvis/card_grant.py",
                          "jarvis/workers/a/b.py", "jarvis/hotkey.py", "docs/lane_rules.md")

    def test_t2_outside_strict_and_protected_is_eligible(self):  # (b)
        for s in (dict(self.T2), {**self.T2, "class": "A"}, {**self.T2, "class": "B"}, {**self.T2, "class": "C"},
                  {**self.T2, "files": [*self.T2["files"], "scripts/test_durations.d/BAR2.json", "build/reports/BAR2.md"]},
                  {**self.T2, "files": ["jarvis/x.py"], "owned_files": ["docs/a.md"]}):
            with self.subTest(s=s):
                self.assertTrue(pol.eligible(s))
        d = pol.decide(state(ready_slices=[dict(self.T2)]))
        self.assertEqual(d, pol.Decision("OPEN", "", "sonnet", "high", "BAR2"))

    def test_every_strict_entry_refuses_t2_and_t1(self):  # STRICT, any tier
        self.assertEqual(len(self.STRICT_HITS), len(pol.STRICT))
        for pat, p in zip(pol.STRICT, self.STRICT_HITS):
            with self.subTest(pat=pat, p=p):
                self.assertTrue(re.fullmatch(pat, p.lower()))
                self.assertTrue(pol.strict(p))
                self.assertFalse(pol.eligible({**self.T2, "files": ["jarvis/x.py", p]}))
                self.assertFalse(pol.eligible({**SLICE, "files": ["jarvis/x.py", p]}))
                self.assertFalse(pol.eligible({**self.T2, "files": ["jarvis/x.py"], "owned_files": [p]}))
        for p in self.UNPROTECTED_STRICT:  # mutation guard: these pass protected(), only STRICT refuses them
            with self.subTest(unprotected=p):
                self.assertFalse(pol.protected(p))
                self.assertFalse(pol.eligible({**self.T2, "files": [p]}))
                self.assertFalse(pol.eligible({**SLICE, "files": [p]}))

    def test_strict_spelling_variants_still_strict(self):
        for p in ("jarvis//n6_gate.py", "jarvis/./risk_table.py", "JARVIS/Card_Grant.py", "jarvis/x/../workers/a.py",
                  "Docs/Claude.MD", "jarvis/KEYS.py"):
            with self.subTest(p=p):
                self.assertTrue(pol.strict(p))
                self.assertFalse(pol.eligible({**self.T2, "files": [p]}))
        for p in ("jarvis/x.py", "jarvis/n6_gate_view.py", "docs/a.md"):
            with self.subTest(p=p):
                self.assertFalse(pol.strict(p))

    def test_protected_still_refuses_t2(self):  # mutation guard: T2 never skips protected()
        for p in ("scripts/test_parallel.py", "data/x.json", "uv.lock", ".env", "jarvis/policy_x.py", "jarvis/token.py",
                  "build/x.md", "jarvis/x.pem", "jarvis/skip_list.py", "jarvis", "../x.py", "jarvis\\x.py",
                  *adversarial.HOSTILE_PATH_PARTS[:31]):
            with self.subTest(p=p):
                self.assertFalse(pol.eligible({**self.T2, "files": ["jarvis/x.py", p]}))
        self.assertFalse(pol.eligible({**self.T2, "files": ["jarvis/token.py"]}))  # the only file protected

    def test_review_and_integration_ids_refused(self):  # conveyor refuses them at launch
        for sid in ("CLREV-X1", "CDX-X1", "DRY-X1", "INT9", "int-x", "XCLREV", "BAR-CDX"):
            with self.subTest(sid=sid):
                self.assertFalse(pol.eligible({**self.T2, "id": sid}))
        for sid in ("INTERFACE1", "BAR2", "FOO-1"):
            with self.subTest(sid=sid):
                self.assertTrue(pol.eligible({**self.T2, "id": sid}))
        d = pol.decide(state(ready_slices=[{**self.T2, "id": "CLREV-X1"}, dict(SLICE)]))
        self.assertEqual((d.kind, d.slice_id), ("OPEN", "X1"))

    def test_malformed_t2_inputs_close(self):  # fail closed; exact built-in types
        bad = [{**self.T2, "tier": t} for t in ("T3", "t2", " T2", "T2 ", "", None, 2, True, EqStr("T2"), ["T2"])]
        bad += [{**self.T2, "class": c} for c in (None, "", "a", "D", " B", "security", True, 1, EqStr("B"))]
        bad += [{**self.T2, "id": i} for i in (None, 1, True, ["BAR2"], EqStr("BAR2"))]
        bad += [{k: v for k, v in self.T2.items() if k != "id"}]
        bad += [{**self.T2, "files": f} for f in ("jarvis/x.py", ("jarvis/x.py",), ListSub(["jarvis/x.py"]), None, {},
                                                  [], ["jarvis/x.py", 3], ["jarvis/x.py", None], ["jarvis/x.py", True],
                                                  ["jarvis/x.py", b"jarvis/y.py"], ["jarvis/x.py", EqStr("jarvis/y.py")])]
        bad += [{**self.T2, "owned_files": o} for o in ("docs/a.md", None, [1], ["jarvis/n6_gate.py"])]
        bad += [DictSub(self.T2), None, "BAR2", ["BAR2"]]
        adversarial.each(self, bad, lambda s: self.assertFalse(pol.eligible(s)))
        adversarial.each(self, adversarial.HOSTILE_TEXT,
                         lambda t: self.assertIs(pol.eligible({**self.T2, "files": ["jarvis/x.py", t]}), False))
        adversarial.each(self, [*adversarial.HOSTILE_TEXT, *adversarial.HOSTILE_NUMBERS],
                         lambda t: self.assertIs(pol.eligible({**self.T2, "tier": t}), False))
        adversarial.each(self, adversarial.HOSTILE_TEXT,
                         lambda t: self.assertIs(pol.eligible({**self.T2, "id": t}), False))


class StaticPurityTests(unittest.TestCase):  # N6
    def test_imports_and_calls(self):
        self.assertEqual(purity_violations(SOURCE), [])

    def test_guard_rejects_smuggled_imports(self):  # CDX F2
        for src in ("from posixpath import os\nos.listdir('.')", "from posixpath import sys", "from datetime import datetime",
                    "from typing import NamedTuple, TYPE_CHECKING", "from re import compile as c", "import math as m",
                    "from datetime import date as os", "from . import x", "import os", "import os.path",
                    "from os import path", "x = open('f')", "datetime" + ".now()", "math.pi",  # split: test_clock_audit
                    # F2 review H3: reflection past the import guard
                    "posixpath.normpath.__globals__['os'].listdir('.')", "__builtins__['__import__']('os')",
                    "__loader__.load_module('os')", "().__class__.__base__.__subclasses__()",
                    "type.__getattribute__(posixpath, 'os')", "vars(posixpath)['os'].remove('x')", "print(1)"):
            with self.subTest(src=src):
                self.assertTrue(purity_violations(src))

    def test_guard_rejects_module_aliases(self):  # CDX-APILANE1FIX F1: a module escaping its allowlisted attribute
        for src in ("import posixpath\np = posixpath\np.os.listdir('.')", "p = posixpath", "f(posixpath)", "[posixpath][0].os",
                    "(posixpath if 1 else re).os", "lambda: posixpath", "x = {'m': math}", "p, q = posixpath, re",
                    "posixpath = 1", "del posixpath", "for m in (math,): pass", "def f(m=unicodedata): pass",
                    "(p := posixpath)", "f(*[re])", "x: int = math", "@posixpath\ndef f(): pass",
                    # F2 probe: frame introspection hands back module globals and builtins
                    "(x for x in ()).gi_frame.f_builtins['open']('f')",
                    "(x for x in ()).gi_frame.f_globals['posixpath'].os.listdir('.')", "c.cr_frame.f_back", "a.ag_frame",
                    "e.__traceback__.tb_frame"):
            with self.subTest(src=src):
                self.assertTrue(purity_violations(src))
        for src in ("posixpath.normpath('a')", "re.compile('x').match", "math.isfinite(1.0)", "f(re.I)"):
            with self.subTest(src=src):
                self.assertEqual(purity_violations(src), [])


class ApiFirstOrderTests(unittest.TestCase):  # APIFIRST1
    def test_api_first_first_otherwise_stable(self):
        a, b, c = ({**SLICE, "id": i} for i in ("A1", "B1", "C1"))
        self.assertEqual(pol.decide(state(ready_slices=[a, b, c])).slice_id, "A1")  # absent: unchanged order
        self.assertEqual(pol.decide(state(ready_slices=[a, b, {**c, "api_first": True}])).slice_id, "C1")
        self.assertEqual(pol.decide(state(ready_slices=[a, {**b, "api_first": True}, {**c, "api_first": True}])).slice_id,
                         "B1")

    def test_only_exact_bool_true_counts(self):
        def check(v):
            d = pol.decide(state(ready_slices=[{**SLICE, "id": "A1"}, {**SLICE, "id": "B1", "api_first": v}]))
            self.assertEqual(d.slice_id, "A1")

        adversarial.each(self, (False, 1, 1.0, [True], "true", "True", "api", "", None, EqStr("x"))
                         + adversarial.HOSTILE_TEXT, check)

    def test_route_field_is_not_read(self):
        d = pol.decide(state(ready_slices=[{**SLICE, "id": "A1"}, {**SLICE, "id": "B1", "route": "api"}]))
        self.assertEqual(d.slice_id, "A1")

    def test_ineligible_api_first_is_never_chosen_and_rules_hold(self):
        strict = {**SLICE, "id": "A1", "api_first": True, "files": ["scripts/conveyor.py"]}
        self.assertEqual(pol.decide(state(ready_slices=[strict])), pol.closed("no eligible slice"))
        self.assertEqual(pol.decide(state(ready_slices=[strict, dict(SLICE)])).slice_id, "X1")
        marked = [{**SLICE, "api_first": True}]
        self.assertEqual(pol.decide(state(ready_slices=marked, subscription_blocked="no")).kind, "CLOSED")
        self.assertEqual(pol.decide(state(ready_slices=marked, today_spent_usd=30.0)), pol.closed("daily target reached"))
        self.assertEqual(pol.decide(state(ready_slices=marked, lanes_open=1)).kind, "CLOSED")  # HOLD


class ApiOkOptOutTests(unittest.TestCase):  # STUCKFIX1 (ÖN K219): backlog key "api_ok"
    T2 = {"id": "BAR2", "tier": "T2", "files": ["jarvis/x.py", "tests/test_x.py"], "api_ok": True}

    def test_absent_or_exactly_true_is_unchanged(self):
        for base in (dict(SLICE), dict(self.T2)):
            with self.subTest(base=base["id"]):
                self.assertTrue(pol.eligible(base))
                self.assertTrue(pol.eligible({**base, "api_ok": True}))
        self.assertFalse(pol.eligible({**SLICE, "files": ["scripts/conveyor.py"], "api_ok": True}))  # True grants nothing

    def test_any_other_value_is_not_eligible(self):
        hostile = (False, "false", 0, None, 1, "true", "True", 1.0, [], {}, [True], IntSub(1),
                   *[v for v in adversarial.HOSTILE_NUMBERS if v is not True], *adversarial.HOSTILE_TEXT[:20])
        for base in (dict(SLICE), dict(self.T2)):
            adversarial.each(self, hostile, lambda v, b=base: self.assertFalse(pol.eligible({**b, "api_ok": v})))
        self.assertEqual(pol.decide(state(ready_slices=[{**SLICE, "api_ok": False}])), pol.closed("no eligible slice"))


class ParallelLanesTests(unittest.TestCase):  # APIPAR1: up to max_lanes (1..4) overflow lanes
    GRID = [{}, {"envelope_remaining_usd": 0.0}, {"envelope_remaining_usd": 10.0}, {"credits": []},
            {"today_spent_usd": 60.0}, {"today_spent_usd": 30.0}, {"running_cost_usd": 20.0},
            {"ready_slices": []}, {"subscription_blocked": "no"}, {"subscription_blocked": "unknown"},
            {"snapshot_age_s": pol.SNAPSHOT_MAX_S + 1}, {"ledger_ok": False}]

    def test_ceiling_is_four(self):
        self.assertEqual(pol.MAX_OVERFLOW_LANES, 4)
        self.assertIn("max_lanes", pol.KEYS)

    def test_max_one_default_rows_unchanged(self):  # every existing row runs at max 1 (state() default)
        self.assertEqual(pol.decide(state()).kind, "OPEN")
        self.assertEqual(pol.decide(state(lanes_open=1)), pol.closed(pol.HOLD))
        self.assertEqual(pol.decide(state(lanes_open=2)), pol.stop("too many overflow lanes"))
        self.assertEqual(pol.decide(state(lanes_open=1, ready_slices=[])), pol.closed(pol.HOLD))

    def test_max_four_opens_up_to_three_holds_at_four_stops_at_five(self):
        rich = [{"remaining_usd": 500.0, "expires": date(2027, 3, 1)}]  # APIPAR1FIX: covers (n+1)*cap
        for n in (1, 2, 3):
            with self.subTest(lanes=n):
                self.assertEqual(pol.decide(state(max_lanes=4, lanes_open=n, credits=rich)),
                                 pol.Decision("OPEN", "", "sonnet", pol.EFFORT, "X1"))
        self.assertEqual(pol.decide(state(max_lanes=4, lanes_open=4)), pol.closed(pol.HOLD))
        self.assertEqual(pol.decide(state(max_lanes=4, lanes_open=5)), pol.stop("too many overflow lanes"))
        self.assertEqual(pol.decide(state(max_lanes=2, lanes_open=2)), pol.closed(pol.HOLD))
        self.assertEqual(pol.decide(state(max_lanes=2, lanes_open=3)), pol.stop("too many overflow lanes"))

    def test_bad_max_lanes_is_one(self):
        bad = ["4", True, False, 0, 5, -1, None, 2.0, IntSub(4), [4], {"n": 4}, *adversarial.HOSTILE_NUMBERS]

        def check(v):
            self.assertEqual(pol.max_lanes(v), 1)
            for lanes in (0, 1, 2, 3):
                for kw in self.GRID:
                    self.assertEqual(pol.decide(state(max_lanes=v, lanes_open=lanes, **kw)),
                                     pol.decide(state(max_lanes=1, lanes_open=lanes, **kw)), (lanes, kw))

        adversarial.each(self, bad, check)
        self.assertEqual([pol.max_lanes(v) for v in (1, 2, 3, 4)], [1, 2, 3, 4])

    def test_stop_rules_still_stop_with_lanes_open(self):
        for lanes in (1, 2, 3):
            for kw, want in (({"envelope_remaining_usd": 0.0}, pol.stop("envelope exhausted")),
                             ({"credits": []}, pol.stop("credit exhausted")),
                             ({"today_spent_usd": 60.0}, pol.stop("daily stop: 2x target")),
                             ({"running_cost_usd": 20.0}, pol.stop("per-slice cap reached")),
                             ({"snapshot_age_s": pol.SNAPSHOT_MAX_S + 1}, pol.stop("credit snapshot older than 14 days")),
                             ({"ledger_ok": False}, pol.stop("ledger unreadable"))):
                with self.subTest(lanes=lanes, kw=kw):
                    self.assertEqual(pol.decide(state(max_lanes=4, lanes_open=lanes, **kw)), want)

    def test_closed_open_path_holds_the_running_lanes(self):  # below max: a closed open path never STOPs them
        for kw in ({"envelope_remaining_usd": 10.0}, {"credits": [{"remaining_usd": 15.0, "expires": date(2027, 3, 1)}]},
                   {"ready_slices": []}, {"subscription_blocked": "no"}, {"subscription_blocked": "unknown"},
                   {"today_spent_usd": 30.0}):
            with self.subTest(kw=kw):
                self.assertEqual(pol.decide(state(max_lanes=4, lanes_open=2, **kw)), pol.closed(pol.HOLD))
                self.assertEqual(pol.decide(state(max_lanes=4, **kw)).kind, "CLOSED")

    def test_open_reserves_each_running_lanes_full_cap(self):  # APIPAR1FIX F1: env and usable >= (n+1)*cap
        rich = [{"remaining_usd": 500.0, "expires": date(2027, 3, 1)}]  # usable 475
        opened = pol.Decision("OPEN", "", "sonnet", pol.EFFORT, "X1")
        self.assertEqual(pol.decide(state(envelope_remaining_usd=20.0, credits=rich)), opened)  # lanes 0: need = cap
        self.assertEqual(pol.decide(state(envelope_remaining_usd=19.99, credits=rich)).kind, "CLOSED")
        for n in (1, 2, 3):
            need = (n + 1) * 20.0
            for env in (20.0, need - 20.0, need - 0.01):  # covers the running lanes' caps, not one more
                with self.subTest(lanes=n, env=env):
                    self.assertEqual(pol.decide(state(max_lanes=4, lanes_open=n, envelope_remaining_usd=env,
                                                      credits=rich)), pol.closed(pol.HOLD))
            with self.subTest(lanes=n, env=need):
                self.assertEqual(pol.decide(state(max_lanes=4, lanes_open=n, envelope_remaining_usd=need,
                                                  credits=rich)), opened)
            for left in (need / 0.95 - 1.0, need, 21.0 + 2.0):  # usable = left - 5% margin, below need
                with self.subTest(lanes=n, credit=left):
                    self.assertEqual(pol.decide(state(max_lanes=4, lanes_open=n, envelope_remaining_usd=500.0,
                                                      credits=[{"remaining_usd": left, "expires": date(2027, 3, 1)}])),
                                     pol.closed(pol.HOLD))
            with self.subTest(lanes=n, credit=need / 0.95 + 1.0):
                self.assertEqual(pol.decide(state(max_lanes=4, lanes_open=n, envelope_remaining_usd=500.0,
                                                  credits=[{"remaining_usd": need / 0.95 + 1.0,
                                                            "expires": date(2027, 3, 1)}])), opened)

    def test_unknown_shape_closes_and_never_raises(self):
        st = state(max_lanes=4, lanes_open=2)
        del st["max_lanes"]
        self.assertEqual(pol.decide(st).kind, "STOP")  # lanes open: the wrapper's CLOSED -> STOP
        st = state(max_lanes=4)
        del st["max_lanes"]
        self.assertEqual(pol.decide(st).kind, "CLOSED")
        self.assertEqual(pol.decide({**state(max_lanes=4), "extra": 1}).kind, "CLOSED")
        adversarial.each(self, [None, [], "x"],  # no readable lane count: fail-closed STOP, as on main
                         lambda v: self.assertIn(pol.decide(v).kind, ("CLOSED", "STOP")))


class ApiGuardTests(unittest.TestCase):  # APIGUARD1 (ÖN K250-2, K219): api_ok exactly True (face rule: APIOPEN1)
    T1 = {"id": "G1", "tier": "T1", "class": "B", "files": ["jarvis/x.py", "tests/test_x.py"]}
    T2 = {"id": "G2", "tier": "T2", "files": ["jarvis/x.py", "tests/test_x.py"]}

    def refused_api_ok(self, value):
        for base in (self.T1, self.T2):
            self.assertFalse(pol.eligible({**base, "api_ok": value}))

    def refused_files(self, files):
        for base in (self.T1, self.T2):
            s = {**base, "files": files, "api_ok": True}
            self.assertFalse(pol.eligible(s))
            self.assertEqual(pol.decide(state(ready_slices=[s])), pol.closed("no eligible slice"))

    def test_absent_api_ok_refused(self):
        for base in (self.T1, self.T2):
            self.assertFalse(pol.eligible(dict(base)))
            self.assertEqual(pol.decide(state(ready_slices=[dict(base)])), pol.closed("no eligible slice"))

    def test_api_ok_false_refused(self):
        self.refused_api_ok(False)

    def test_api_ok_none_refused(self):
        self.refused_api_ok(None)

    def test_api_ok_string_true_refused(self):
        self.refused_api_ok("true")

    def test_api_ok_int_one_refused(self):
        self.refused_api_ok(1)

    def test_api_ok_bool_subclass_stand_in_refused(self):
        self.refused_api_ok(IntSub(1))  # bool cannot be subclassed; an int subclass equal to True stands in

    def test_api_ok_hostile_values_refused(self):
        hostile = (*[v for v in adversarial.HOSTILE_NUMBERS if v is not True], *adversarial.HOSTILE_TEXT)
        adversarial.each(self, hostile, self.refused_api_ok)

    def test_non_face_t2_api_ok_true_eligible(self):
        s = {**self.T2, "api_ok": True}
        self.assertTrue(pol.eligible(s))
        self.assertEqual(pol.decide(state(ready_slices=[s])).kind, "OPEN")

    def test_t1_class_b_api_ok_true_eligible(self):
        s = {**self.T1, "api_ok": True}
        self.assertTrue(pol.eligible(s))
        self.assertEqual(pol.decide(state(ready_slices=[s])).kind, "OPEN")


class ApiOpenTests(unittest.TestCase):  # APIOPEN1 A1 (window work, Salih 20:13) and A2 (opus, Salih 20:18)
    T1 = ApiGuardTests.T1
    T2 = ApiGuardTests.T2
    FACE = ["jarvis/face/x.py", "tests/test_x.py"]

    def admitted(self, files):
        for base in (self.T1, self.T2):
            s = {**base, "files": files, "api_ok": True}
            self.assertTrue(pol.eligible(s))
            self.assertEqual(pol.decide(state(ready_slices=[s])).kind, "OPEN")

    def model(self, today, credits, **extra):
        d = pol.decide(state(subscription_blocked="no", today=today, ready_slices=[{**SLICE, **extra}],
                             credits=credits))
        self.assertEqual(d.kind, "OPEN")
        return d.model

    def test_neg_face_slice_without_api_ok_not_eligible(self):
        for base in (self.T1, self.T2):
            for extra in ({}, {"api_ok": False}, {"api_ok": "true"}, {"api_ok": 1}):
                with self.subTest(tier=base["tier"], extra=extra):
                    s = {**base, "files": self.FACE, **extra}
                    self.assertFalse(pol.eligible(s))
                    self.assertEqual(pol.decide(state(ready_slices=[s])), pol.closed("no eligible slice"))

    def test_neg_face_slice_touching_scripts_not_eligible(self):
        for extra in ("scripts/x.py", "scripts/conveyor.py", "build/x.md"):
            for base in (self.T1, self.T2):
                with self.subTest(extra=extra, tier=base["tier"]):
                    self.assertFalse(pol.eligible({**base, "files": [*self.FACE, extra], "api_ok": True}))

    def test_neg_strict_file_still_not_eligible(self):
        for extra in ("jarvis/brain_port.py", "jarvis/n6_gate.py", "jarvis/workers/w.py", "jarvis/face/api_key.qml"):
            for base in (self.T1, self.T2):
                with self.subTest(extra=extra, tier=base["tier"]):
                    self.assertFalse(pol.eligible({**base, "files": [*self.FACE, extra], "api_ok": True}))

    def test_neg_opus_refused_when_credit_at_margin(self):
        for left in (20.0, 20, 19.99):  # per_slice_cap_usd 20.0 is the margin opus_ok is given
            with self.subTest(left=left):
                credits = [{"remaining_usd": left, "expires": date(2026, 12, 26)},
                           {"remaining_usd": 50.0, "expires": date(2027, 3, 1)}]
                d = pol.decide(state(today=date(2026, 12, 5), ready_slices=[{**SLICE, "model": "opus"}],
                                     credits=credits))
                self.assertEqual((d.kind, d.model), ("OPEN", "sonnet"))

    def test_face_slice_with_api_ok_eligible(self):
        self.admitted(self.FACE)
        self.admitted(["jarvis/face/x.py", "jarvis/face/x.qml", "jarvis/face/ui/Panel.js"])

    def test_qml_under_jarvis_with_api_ok_eligible(self):
        for f in ("jarvis/x.qml", "jarvis/ui/Main.qml", "jarvis/a/b/c.QML", "jarvis/x.js", "jarvis/ui/util.JS"):
            with self.subTest(f=f):
                self.admitted([f])

    def test_opus_granted_early_in_december_credit(self):
        credits = [{"remaining_usd": 129.6, "expires": date(2026, 12, 26)}]
        for day in (3, 5, 14, 20, 26):  # K28 OPUS_DAYS gave sonnet before 12-23 for this lot
            with self.subTest(day=day):
                self.assertEqual(self.model(date(2026, 12, day), credits, model="opus"), "opus")
                self.assertEqual(self.model(date(2026, 12, day), credits, model="sonnet"), "sonnet")
        lots = [{"remaining_usd": 129.6, "expires": date(2026, 12, 4)},
                {"remaining_usd": 50.0, "expires": date(2026, 12, 26)}]
        self.assertEqual(self.model(date(2026, 12, 5), lots, model="opus"), "opus")  # the expired lot is ignored
        self.assertFalse(pol.opus_ok([(129.6, date(2026, 12, 4))], date(2026, 12, 5), 20.0))  # expired: no opus
        self.assertFalse(pol.opus_ok([(129.6, date(2027, 1, 31))], date(2026, 12, 5), 20.0))  # not December 2026

    def test_sonnet_default_when_slice_asks_nothing(self):
        credits = [{"remaining_usd": 129.6, "expires": date(2026, 12, 26)}]
        s = {k: v for k, v in SLICE.items() if k != "model"}
        for day in (5, 24):
            with self.subTest(day=day):
                d = pol.decide(state(subscription_blocked="no", today=date(2026, 12, day), ready_slices=[s],
                                     credits=credits))
                self.assertEqual((d.kind, d.model), ("OPEN", "sonnet"))


if __name__ == "__main__":
    unittest.main()
