import ast
import dataclasses
import random
import unittest
from pathlib import Path

from jarvis import work_ci_watch as w
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

NOW = 1_800_000_000


def shard(k, n, status="pass", failed=()):
    return {"id": f"{k}/{n}", "status": status, "failed": list(failed)}


def run(*shards, expected=None):
    return {"expected_shards": len(shards) if expected is None else expected, "shards": list(shards)}


def entry(test, until=NOW + 60, reason="flaky"):
    return {"test": test, "until": until, "reason": reason}


A, B = "tests.test_a.T.test_one", "tests.test_b.T.test_two"


class CiWatchTests(unittest.TestCase):
    def assertUnknown(self, decision, *causes):
        self.assertEqual(decision.kind, "unknown")
        self.assertEqual(decision.problems, tuple(sorted(causes)))
        self.assertEqual((decision.new_failures, decision.known_failures, decision.expired), ((), (), ()))

    def test_decision_frozen_sorted_tuples(self):
        d = w.decide(run(shard(1, 1, "fail", [B, A])), [], NOW)
        self.assertEqual(d, w.Decision("red", (A, B), (), (), ()))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            d.kind = "green"

    def test_point5_table(self):
        rows = [
            ("all pass", run(shard(1, 2), shard(2, 2)), [], ("green", (), (), ())),
            ("one fail fully known", run(shard(1, 1, "fail", [A])), [entry(A)], ("known_red", (), (A,), ())),
            ("half known -> red", run(shard(1, 1, "fail", [A, B])), [entry(A)], ("red", (B,), (A,), ())),
            ("expired 1s ago", run(shard(1, 1, "fail", [A])), [entry(A, NOW - 1)], ("red", (A,), (), (A,))),
            ("until == now is expired", run(shard(1, 1, "fail", [A])), [entry(A, NOW)], ("red", (A,), (), (A,))),
            ("known not failing ignored", run(shard(1, 1)), [entry(B)], ("green", (), (), ())),
            ("known not failing, red", run(shard(1, 1, "fail", [A])), [entry(B)], ("red", (A,), (), ())),
            ("live beats expired", run(shard(1, 1, "fail", [A])), [entry(A, NOW - 5), entry(A)],
             ("known_red", (), (A,), ())),
            ("fail across shards", run(shard(1, 2, "fail", [A]), shard(2, 2, "fail", [A, B])), [entry(B)],
             ("red", (A,), (B,), ())),
        ]
        for name, r, known, (kind, new, known_f, expired) in rows:
            with self.subTest(name):
                self.assertEqual(w.decide(r, known, NOW), w.Decision(kind, new, known_f, expired, ()))

    def test_point4_table(self):
        rows = [
            ("shape", ["not a run"], ("shape",)),
            ("count len", [run(shard(1, 2), expected=2)], ("count",)),
            ("count n", [run(shard(1, 3))], ("count",)),
            ("duplicate", [run(shard(1, 2), shard(1, 2))], ("duplicate",)),
            ("cancelled", [run(shard(1, 1, "cancelled"))], ("incomplete",)),
            ("missing", [run(shard(1, 1, "missing"))], ("incomplete",)),
            ("no_cause", [run(shard(1, 1, "fail"))], ("no_cause",)),
            ("contradiction", [run(shard(1, 1, "pass", [A]))], ("contradiction",)),
            ("test_id", [run(shard(1, 1, "fail", ["bad id"]))], ("test_id",)),
            ("several", [run(shard(1, 3, "fail"), shard(1, 3, "missing", ["x y"]))],
             ("count", "duplicate", "incomplete", "no_cause", "test_id")),
        ]
        for name, (r,), causes in rows:
            with self.subTest(name):
                self.assertUnknown(w.decide(r, [entry(A)], NOW), *causes)

    def test_now_not_finite(self):
        good = run(shard(1, 1))
        each(self, [v for v in HOSTILE_NUMBERS if v != 10**400 and v != -0.0], lambda v: self.assertUnknown(
            w.decide(good, [], v), "now"))
        self.assertEqual(w.decide(good, [], 10**400).kind, "green")
        self.assertUnknown(w.decide(run(shard(1, 1, "cancelled")), [], float("nan")), "incomplete", "now")

    def test_shape_matrix(self):
        ok = shard(1, 1)
        bad_runs = [
            None, [], "x", 1, {"expected_shards": 1}, {"shards": [ok]},
            {"expected_shards": 1, "shards": [ok], "extra": 1},
            {"expected_shards": True, "shards": [ok]},
            {"expected_shards": 1.0, "shards": [ok]},
            {"expected_shards": "1", "shards": [ok]},
            {"expected_shards": 0, "shards": []},
            {"expected_shards": 65, "shards": [shard(k, 65) for k in range(1, 66)]},
            run(*[shard(k, 64) for k in range(1, 66)], expected=64),
            {"expected_shards": 1, "shards": (ok,)},
            run(shard(1, 1, "fail", [f"t{i}" for i in range(2001)])),
            run(shard(1, 2, "fail", [f"t{i}" for i in range(1000)]),
                shard(2, 2, "fail", [f"u{i}" for i in range(1001)])),
            run(None), run([ok]), run({"id": "1/1", "status": "pass"}),
            run({"id": "1/1", "status": "pass", "failed": [], "x": 1}),
            run({"id": 1, "status": "pass", "failed": []}),
            run({"id": "1/1", "status": "PASS", "failed": []}),
            run({"id": "1/1", "status": "ok", "failed": []}),
            run({"id": "1/1", "status": "fail", "failed": "t"}),
            run({"id": "1/1", "status": "fail", "failed": [1]}),
            run({"id": "1/1", "status": "fail", "failed": [None]}),
        ]
        bad_runs += [run({"id": i, "status": "pass", "failed": []}) for i in (
            "0/1", "01/1", "1/01", "2/1", "1", "1/1/1", "a/1", " 1/1", "1/1\n", "١/1", "1/" + "9" * 5000, "-1/1")]
        bad_runs += [run({"id": t, "status": "pass", "failed": []}) for t in HOSTILE_TEXT if isinstance(t, str)]
        each(self, bad_runs, lambda r: self.assertIn("shape", w.decide(r, [], NOW).problems))
        each(self, bad_runs, lambda r: self.assertEqual(w.decide(r, [], NOW).kind, "unknown"))

    def test_limits_hold_exactly(self):
        r = run(shard(1, 1, "fail", [f"t{i}" for i in range(2000)]))
        self.assertEqual(len(w.decide(r, [], NOW).new_failures), 2000)
        self.assertEqual(w.decide(run(*[shard(k, 64) for k in range(1, 65)]), [], NOW).kind, "green")
        self.assertEqual(w.decide(run(shard(1, 1, "fail", ["x" * 200])), [], NOW).kind, "red")

    def test_test_id_rule(self):
        ok = ["a", "tests.x.Y.test_z", "x[1]", "a/b:c-d_e.f"]
        self.assertEqual(w.decide(run(shard(1, 1, "fail", ok)), [], NOW).new_failures, tuple(sorted(ok)))
        bad = ["", "x" * 201, "x" * 1_000_000, "a b", "a\n", "é", "a\x00", "a;b", "١"]
        bad += [t for t in HOSTILE_TEXT if isinstance(t, str) and not w._is_test_id(t)]
        each(self, bad, lambda t: self.assertUnknown(w.decide(run(shard(1, 1, "fail", [t])), [], NOW), "test_id"))

    def test_bad_known_red(self):
        failing = run(shard(1, 1, "fail", [A]))
        for name, known in [
            ("not a list", {"test": A}), ("none", None), ("tuple", (entry(A),)),
            ("over 200", [entry(A)] * 201),
        ]:
            with self.subTest(name):
                self.assertEqual(w.decide(failing, known, NOW), w.Decision("red", (A,), (), (), ("bad_known_red",)))
        self.assertEqual(w.decide(failing, [entry(A)] * 200, NOW).kind, "known_red")
        bad_entries = [None, A, [A], {"test": A, "until": NOW + 9}, dict(entry(A), extra=1),
                       entry("bad id"), entry(A, reason=None), entry(A, until="9" * 20)]
        bad_entries += [entry(A, until=v) for v in HOSTILE_NUMBERS if v != 10**400 and v != -0.0]
        each(self, bad_entries, lambda e: self.assertEqual(
            w.decide(failing, [e, entry(B)], NOW), w.Decision("red", (A,), (), (), ("bad_known_red",))))
        self.assertEqual(w.decide(run(shard(1, 1)), [None], NOW), w.Decision("green", (), (), (), ("bad_known_red",)))
        self.assertUnknown(w.decide(run(shard(1, 1, "missing")), None, NOW), "bad_known_red", "incomplete")

    def test_property_live_entry_is_monotone(self):
        rng = random.Random(22)
        pool = [f"t{i}" for i in range(6)]
        for _ in range(400):
            n = rng.randint(1, 4)
            shards = []
            for k in range(1, n + 1):
                tests = rng.sample(pool, rng.randint(0, 3))
                shards.append(shard(k, n, "fail" if tests else "pass", tests))
            known = [entry(rng.choice(pool), NOW + rng.randint(-3, 3)) for _ in range(rng.randint(0, 4))]
            before = w.decide(run(*shards), known, NOW)
            after = w.decide(run(*shards), known + [entry(rng.choice(pool))], NOW)
            with self.subTest(shards=shards, known=known):
                if before.kind == "green":
                    self.assertEqual(after.kind, "green")
                if before.kind == "red":
                    self.assertNotEqual(after.kind, "green")
                self.assertEqual(before, w.decide(run(*shards), known, NOW))

    def test_hostile_subclasses_never_raise(self):
        class BadDict(dict):
            def __getitem__(self, key):
                raise RuntimeError("boom")

        class BadStr(str):
            def __hash__(self):
                raise RuntimeError("boom")

        class BadInt(int):
            def __gt__(self, other):
                raise RuntimeError("boom")

        self.assertUnknown(w.decide(BadDict(run(shard(1, 1))), [], NOW), "shape")
        self.assertUnknown(w.decide(run(BadDict(shard(1, 1))), [], NOW), "shape")
        self.assertUnknown(w.decide(run(shard(1, 1, "fail", [BadStr(A)])), [], NOW), "shape")
        self.assertUnknown(w.decide(run(shard(1, 1)), [], BadInt(NOW)), "now")
        failing = run(shard(1, 1, "fail", [A]))
        for bad in (BadDict(entry(A)), entry(BadStr(A)), entry(A, BadInt(NOW + 9))):
            self.assertEqual(w.decide(failing, [bad], NOW), w.Decision("red", (A,), (), (), ("bad_known_red",)))

    def test_hostile_keys_never_raise(self):
        class EqStr(str):  # hashes like the real key name, raises on compare
            def __eq__(self, other):
                raise RuntimeError("boom")

            __hash__ = str.__hash__

        class EqObj:  # not a str at all, same trap
            def __init__(self, name):
                self.name = name

            def __hash__(self):
                return hash(self.name)

            def __eq__(self, other):
                raise RuntimeError("boom")

        def swap(d, name, key):
            return {(key if k == name else k): v for k, v in d.items()}

        failing = run(shard(1, 1, "fail", [A]))
        for make in (EqStr, EqObj):
            for name in ("expected_shards", "shards"):
                with self.subTest(make=make.__name__, level="run", key=name):
                    self.assertUnknown(w.decide(swap(run(shard(1, 1)), name, make(name)), [], NOW), "shape")
            for name in ("id", "status", "failed"):
                with self.subTest(make=make.__name__, level="shard", key=name):
                    bad = swap(shard(1, 1, "fail", [A]), name, make(name))
                    self.assertUnknown(w.decide(run(bad), [], NOW), "shape")
                    self.assertUnknown(w.decide(run(bad, shard(2, 2)), [], NOW), "shape")
            for name in ("test", "until", "reason"):
                with self.subTest(make=make.__name__, level="known_red", key=name):
                    self.assertEqual(w.decide(failing, [swap(entry(A), name, make(name))], NOW),
                                     w.Decision("red", (A,), (), (), ("bad_known_red",)))
        for key in (1, ("id",), None):
            with self.subTest(key=key):
                self.assertUnknown(w.decide(run({key: "1/1", "status": "pass", "failed": []}), [], NOW), "shape")

    def test_inputs_not_mutated(self):
        r, known = run(shard(1, 1, "fail", [B, A])), [entry(A, NOW - 1)]
        snapshot = repr((r, known))
        w.decide(r, known, NOW)
        self.assertEqual(repr((r, known)), snapshot)

    def test_static_imports_only_re_and_dataclasses(self):
        source = Path(w.__file__).read_text(encoding="utf-8")
        names = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module or "")
        self.assertEqual(names, {"re", "dataclasses"})
        self.assertNotIn("def heartbeat", source)
        self.assertNotIn("project_folders", source)


if __name__ == "__main__":
    unittest.main()
