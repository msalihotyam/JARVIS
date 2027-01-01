"""TESTSPEED1: scripts/test_parallel.py fills UI processes first when memory or the pool cuts the process
count, so the UI set no longer sets the suite's critical path; ``--ui-split share`` keeps the old cut.
The plan is replayed on scripts/test_durations.json (recorded seconds, no clock); no test module runs."""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "test_parallel.py"
_SPEC = importlib.util.spec_from_file_location("test_parallel", SCRIPT)
tp = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tp)
_SPEC = importlib.util.spec_from_file_location("ci_os_shadow_reader", SCRIPT.with_name("ci_os_shadow.py"))
shadow = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(shadow)

MEMORY_GB = 6.5  # this machine's observed cut: 6 slots, 12 CPUs


def real_units() -> list:
    """The suite's units as discovery would give them, rebuilt from the recorded durations file."""
    data = json.loads(tp.DURATIONS.read_text(encoding="utf-8"))
    modules: dict = {}
    for cls in data["classes"]:
        _, module, name = cls.split(".", 2)
        tests = [t for t in data["tests"] if t.rsplit(".", 1)[0] == cls] or [cls + ".test"]
        modules.setdefault(module, {"split": True, "classes": {}})["classes"][name] = tests
    return tp.build_units({"modules": modules}, tp.ui_modules(sorted(modules)), tp.load_durations(),
                          tp.load_durations(key="tests"))


def old_worker_counts(cpus, free_gb, workers=0, ui_workers=0):
    """The pre-TESTSPEED1 formula, verbatim."""
    w, ui = min(cpus - 1, 6), min(4, cpus // 3)
    if free_gb is not None:
        slots = int(free_gb // tp.WORKER_MEM_GB)
        ui = min(ui, slots * ui // max(1, ui + w))
        w = min(w, slots - ui)
    return max(1, workers or w), max(1, ui_workers or ui)


class PlanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.units = real_units()
        cls.old = tp.worker_counts(12, MEMORY_GB)  # (workers, ui)
        cls.new = tp.worker_counts(12, MEMORY_GB, ui_first=True)

    def plan(self, counts):
        workers, ui_workers = counts
        return tp.plan_processes(self.units, ui_workers, workers)

    def test_counts_on_this_machine(self):
        self.assertEqual(self.old, (4, 2))
        self.assertEqual(self.new, (2, 4))  # same 6 processes, UI first

    def test_every_unit_is_assigned_exactly_once(self):
        self.assertGreater(sum(u.ui for u in self.units), 0)
        want = sorted((u.label, tuple(u.ids)) for u in self.units)
        for counts in (self.old, self.new, (1, 1), (5, 1)):
            planned = [u for run in self.plan(counts).values() for u in run]
            self.assertEqual(len(planned), len(self.units), counts)
            self.assertEqual(sorted((u.label, tuple(u.ids)) for u in planned), want, counts)

    def test_planned_ui_wall_is_at_most_60_percent_of_the_old(self):
        old, new = tp.ui_wall(self.plan(self.old)), tp.ui_wall(self.plan(self.new))
        self.assertGreater(old, 0)
        self.assertLessEqual(new, 0.6 * old, (new, old))

    def test_a_ui_unit_never_lands_on_a_plain_worker(self):
        for counts in (self.old, self.new, (6, 1)):
            for name, run in self.plan(counts).items():
                if name.startswith("plain"):
                    self.assertFalse([u.label for u in run if u.ui], (counts, name))

    def test_execute_runs_ui_units_only_on_ui_processes_each_once(self):
        workers, ui_workers = self.new
        seen: list = []
        fake = lambda python, unit, env, durations: seen.append((unit, int(env["W"]))) or tp.Result(unit, [], 0, "", 0.0)  # noqa: E731
        args = argparse.Namespace(write_durations="", report="", durations=0, python=sys.executable)
        with mock.patch.object(tp, "run_unit", fake), \
                mock.patch.object(tp, "worker_env", lambda index, bases: {"W": str(index)}):
            results, _, _, bases = tp.execute(args, self.units, ui_workers, workers)
        for base in bases:
            shutil.rmtree(base, ignore_errors=True)
        self.assertEqual(sorted(r.unit.label for r in results), sorted(u.label for u in self.units))
        self.assertEqual(len(seen), len(self.units))
        self.assertFalse([u.label for u, index in seen if u.ui and index > ui_workers])


class RollbackTest(unittest.TestCase):
    def test_the_default_split_is_the_old_formula(self):
        for cpus in range(1, 17):
            for free in [None] + [n / 2 for n in range(41)]:
                self.assertEqual(tp.worker_counts(cpus, free), old_worker_counts(cpus, free), (cpus, free))
                self.assertEqual(tp.worker_counts(cpus, free, 5, 3), old_worker_counts(cpus, free, 5, 3))

    def test_the_old_counts_reproduce_the_old_plan(self):
        workers, ui_workers = old_worker_counts(12, MEMORY_GB)
        plan = tp.plan_processes(real_units(), ui_workers, workers)
        self.assertEqual(list(plan), ["ui1", "ui2", "plain3", "plain4", "plain5", "plain6"])

    def test_ui_first_never_more_processes_and_at_least_one_each(self):
        for free in range(0, 41):
            old, new = old_worker_counts(12, free / 2), tp.worker_counts(12, free / 2, ui_first=True)
            self.assertLessEqual(sum(new), max(sum(old), 2), free)
            self.assertGreaterEqual(min(new), 1, free)
        self.assertEqual(tp.worker_counts(12, None, ui_first=True), (6, 4))  # uncut: the CPU defaults

    def pool_split(self, got, ui_first):
        pool = mock.Mock()
        pool.acquire.return_value = got
        with mock.patch.object(tp, "lock_dir", lambda: Path("unused")), mock.patch.dict(os.environ, {"CI": ""}), \
                mock.patch.object(tp, "pool_budget", lambda folder: 8), \
                mock.patch.object(tp, "TestPool", lambda folder, budget: pool):
            return tp.pool_for(4, 6, ui_first)[1:]

    def test_pool_cut_share_is_the_old_split_and_first_fills_ui(self):
        for got in range(1, 10):
            ui = max(1, got * 4 // 10)
            self.assertEqual(self.pool_split(got, False), (ui, got - ui), got)
        self.assertEqual(self.pool_split(6, True), (4, 2))
        self.assertEqual(self.pool_split(1, True), (1, 0))
        self.assertEqual(self.pool_split(10, True), (4, 6))  # not cut: unchanged

    def test_ci_keeps_the_requested_counts(self):
        with mock.patch.dict(os.environ, {"CI": "true"}):
            self.assertEqual(tp.pool_for(4, 6, True), (None, 4, 6))


class SliceDurationsTest(unittest.TestCase):
    """DURD1: records also live in scripts/test_durations.d/<SLICEID>.json, united with the main file."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.main = Path(tmp.name) / "test_durations.json"
        self.d = Path(tmp.name) / "test_durations.d"
        self.d.mkdir()
        patch = mock.patch.object(tp, "DURATIONS_D", self.d)
        patch.start()
        self.addCleanup(patch.stop)
        self.main.write_text(json.dumps({"classes": {"tests.m.A": 1.0, "tests.m.B": 2.0}, "tests": {"tests.m.A.t": 1.0}}),
                             encoding="utf-8")

    def write(self, name: str, data) -> None:
        (self.d / name).write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")

    def load(self, key: str = "classes") -> tuple[dict, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            got = tp.load_durations(self.main, key)
        return got, out.getvalue()

    def test_union_of_main_and_slice_files(self):
        self.write("S1.json", {"classes": {"tests.n.C": 3.0}, "tests": {"tests.n.C.t": 3}, "note": "ignored"})
        self.assertEqual(self.load(), ({"tests.m.A": 1.0, "tests.m.B": 2.0, "tests.n.C": 3.0}, ""))
        self.assertEqual(self.load("tests"), ({"tests.m.A.t": 1.0, "tests.n.C.t": 3.0}, ""))

    def test_main_file_wins_silently(self):
        self.write("S1.json", {"classes": {"tests.m.A": 9.0}})
        self.assertEqual(self.load(), ({"tests.m.A": 1.0, "tests.m.B": 2.0}, ""))  # THIZ refresh: no WARN

    def test_first_slice_file_by_name_wins_with_one_warn_line(self):
        self.write("Z9.json", {"classes": {"tests.n.C": 7.0}})
        self.write("A1.json", {"classes": {"tests.n.C": 3.0}})
        got, out = self.load()
        self.assertEqual(got["tests.n.C"], 3.0)
        self.assertEqual(out.splitlines(), ["WARN: duration record tests.n.C in Z9.json ignored, A1.json has it"])
        self.assertEqual(self.load("tests")[1], "")  # the other map's call prints nothing

    def test_malformed_slice_file_fails_naming_it(self):
        for bad in ("{not json", "[]", {"classes": []}, {"classes": {"tests.n.C": "3"}}, {"tests": {"tests.n.C.t": -1}},
                    {"classes": {"tests.n.C": True}}, '{"classes": {"tests.n.C": NaN}}',
                    '{"classes": {"tests.n.C": Infinity}}', '{"classes": {"tests.n.C": 1%s}}' % ("0" * 400)):
            with self.subTest(bad=str(bad)[:80]):
                self.write("BAD1.json", bad)
                with self.assertRaises(SystemExit) as caught:
                    self.load()
                self.assertIn("BAD1.json", str(caught.exception.code))
                self.assertIn("malformed duration record file", str(caught.exception.code))

    def test_missing_or_empty_directory_is_fine(self):
        self.assertEqual(self.load()[0], {"tests.m.A": 1.0, "tests.m.B": 2.0})  # empty
        self.d.rmdir()
        self.assertEqual(self.load()[0], {"tests.m.A": 1.0, "tests.m.B": 2.0})  # missing

    def test_bom_slice_file_is_read(self):
        (self.d / "S1.json").write_text(json.dumps({"classes": {"tests.n.C": 3.0}}), encoding="utf-8-sig")
        self.assertEqual(self.load()[0]["tests.n.C"], 3.0)

    def test_missing_record_message_names_both_places(self):
        units = [tp.Unit("n", [""], ["tests.n.C.t"], None, False)]
        self.assertIn("add it to scripts/test_durations.json or scripts/test_durations.d/<SLICEID>.json",
                      tp.missing_records_message(units))

    def test_module_recorded_only_in_a_slice_file_is_planned_with_it(self):
        discovery = {"modules": {"n": {"split": True, "classes": {"C": ["tests.n.C.t"]}}}}
        self.assertEqual(tp.build_units(discovery, set(), self.load()[0], self.load("tests")[0])[0].seconds, None)
        self.write("S1.json", {"classes": {"tests.n.C": 42.5}})
        units = tp.build_units(discovery, set(), self.load()[0], self.load("tests")[0])
        self.assertEqual([u.seconds for u in units], [42.5])
        self.assertEqual(tp.missing_records_message(units), "")
        self.assertEqual([u.seconds for shard in tp.shard_plan(units, 2) for u in shard], [42.5])


class AggregateAttemptTest(unittest.TestCase):
    """CIFLAKE1: --aggregate keeps one report per shard, from its highest run attempt (ci-shard-<n>-a<attempt>)."""

    N = 16
    NAMES = [f"tests.m{i:02d}" for i in range(1, N + 1)]
    DISCOVERY = {"modules": {n.split(".")[1]: {"split": False, "classes": {"C": [f"{n}.C.t"]}} for n in NAMES},
                 "errors": [], "serial": [f"{n}.C.t" for n in NAMES]}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.plan = tp.shard_plan(tp.build_units(self.DISCOVERY, set(), {}), self.N)

    def report(self, index, green=True, total=N):
        ids = [t for u in self.plan[index - 1] for t in u.ids]
        return {"shard": [index, total], "green": green, "wall": 1.0, "units": [u.label for u in self.plan[index - 1]],
                "dispatched": ids, "ran": len(ids), "skipped": 0, "skips": [], "failures": 0 if green else 1,
                "errors": 0, "accounted": True, "rule_d": "", "durations": [], "discovered": len(ids)}

    def put(self, folder, data):
        path = self.root / folder / "shard-report.json" if folder else self.root / "shard-report.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")

    def others(self, suffix="-a1", skip=(7,)):
        for i in range(1, self.N + 1):
            if i not in skip:
                self.put(f"ci-shard-{i}{suffix}", self.report(i))

    def run_aggregate(self):
        args = argparse.Namespace(aggregate=str(self.root), shards=self.N, python=sys.executable, durations=30,
                                  write_durations="")
        out = io.StringIO()
        with mock.patch.object(tp, "discover", lambda _: self.NAMES), \
                mock.patch.object(tp, "discover_tests", lambda *a, **k: self.DISCOVERY), \
                mock.patch.object(tp, "ui_modules", lambda _: set()), \
                mock.patch.object(tp, "load_durations", lambda *a, **k: {}), contextlib.redirect_stdout(out):
            code = tp.aggregate(args)
        return code, out.getvalue().splitlines()

    def shard7(self, lines):
        return [ln for ln in lines if ln.startswith("shard 7/16:")]

    def test_later_attempt_green_wins_and_attempt_1_red_does_not_leak(self):
        self.others()
        self.put("ci-shard-7-a1", self.report(7, green=False))
        self.put("ci-shard-7-a2", self.report(7))
        code, lines = self.run_aggregate()
        self.assertEqual((code, lines[-1]), (0, "OK"), lines)
        self.assertTrue(self.shard7(lines)[0].endswith(", attempt 2"), lines)
        self.assertIn("Ran 16 tests over 16 shards", "\n".join(lines))
        self.assertFalse([ln for ln in lines if ln.startswith("PROBLEM")])

    def test_attempts_compare_as_numbers_not_path_order(self):
        self.others()
        self.put("ci-shard-7-a9", self.report(7))
        self.put("ci-shard-7-a10", self.report(7, green=False))  # "a10" sorts before "a9"
        code, lines = self.run_aggregate()
        self.assertEqual((code, lines[-1]), (1, "FAILED"))
        self.assertIn("PROBLEM: shard 7/16: red", lines)
        self.assertTrue(self.shard7(lines)[0].endswith(", attempt 10"), lines)

    def test_success_lists_the_attempt_used_per_shard(self):
        self.others(suffix="-a3", skip=())
        code, lines = self.run_aggregate()
        self.assertEqual(code, 0, lines)
        per_shard = [ln for ln in lines if ln.startswith("shard ")]
        self.assertEqual(len(per_shard), 16)
        self.assertTrue(all(ln.endswith(", attempt 3") for ln in per_shard), per_shard)

    def test_old_names_without_suffix_are_attempt_1(self):
        self.others(suffix="", skip=())
        code, lines = self.run_aggregate()
        self.assertEqual((code, lines[-1]), (0, "OK"), lines)
        self.assertTrue(self.shard7(lines)[0].endswith(", attempt 1"))
        self.put("ci-shard-7-a2", self.report(7, green=False))  # an old-name attempt 1 loses to a suffixed attempt 2
        self.assertEqual(self.run_aggregate()[0], 1)

    def test_report_at_the_root_is_attempt_1(self):
        self.others()
        self.put("", self.report(7))
        code, lines = self.run_aggregate()
        self.assertEqual(code, 0, lines)
        self.assertTrue(self.shard7(lines)[0].endswith(", attempt 1"))

    def test_missing_shard_fails_naming_it(self):
        self.others()
        code, lines = self.run_aggregate()
        self.assertEqual((code, lines[-1]), (1, "FAILED"))
        self.assertIn("PROBLEM: shard 7/16: no report", lines)

    def test_neg_units_differ_from_the_plan(self):
        self.others()
        report = self.report(7)
        report["units"] = ["tests.other"]                  # the right ids, under a unit the plan does not have
        self.put("ci-shard-7-a1", report)
        code, lines = self.run_aggregate()
        self.assertEqual((code, lines[-1]), (1, "FAILED"))
        self.assertEqual([ln for ln in lines if ln.startswith("PROBLEM")],
                         ["PROBLEM: shard 7/16: its units differ from the plan"])

    def test_neg_dispatched_ids_differ_from_the_discovered(self):
        self.others()
        report = self.report(7)
        lost, report["dispatched"] = report["dispatched"][0], ["tests.other.C.t"]  # planned units, same count, another id
        self.put("ci-shard-7-a1", report)
        code, lines = self.run_aggregate()
        self.assertEqual((code, lines[-1]), (1, "FAILED"))
        self.assertEqual([ln for ln in lines if ln.startswith("PROBLEM")],
                         ["PROBLEM: the union of dispatched ids is not the discovered set"])
        self.assertIn("  extra:   tests.other.C.t", lines)
        self.assertIn(f"  missing: {lost}", lines)

    def test_duplicate_within_one_attempt_fails(self):
        self.others()
        self.put("ci-shard-7", self.report(7))
        self.put("ci-shard-7-a1", self.report(7))
        code, lines = self.run_aggregate()
        self.assertEqual(code, 1)
        self.assertIn("PROBLEM: shard 7/16: 2 reports in attempt 1", lines)

    def test_reports_for_another_shard_count_fail(self):
        for total, index in ((15, 15), (17, 17), (17, 3)):
            with self.subTest(total=total, index=index):
                self.setUp()
                self.others(skip=())
                report = self.report(min(index, 16), total=total)
                report["shard"] = [index, total]
                self.put(f"ci-shard-{index}-a2", report)
                code, lines = self.run_aggregate()
                self.assertEqual(code, 1)
                self.assertIn(f"PROBLEM: 1 shard reports do not fit the plan's 16 shards: {index}/{total}", lines)

    def test_hostile_reports_are_skipped_never_raised(self):
        from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, deep_json, each

        def check(value):
            self.setUp()
            self.others()
            if isinstance(value, str) and value not in HOSTILE_NUMBERS:
                self.put("ci-shard-7-a2", value)
            else:
                report = self.report(7)
                report["shard"] = [value, 16]
                self.put("ci-shard-7-a2", json.dumps(report, allow_nan=True))
            code, lines = self.run_aggregate()
            self.assertEqual(code, 1)
            self.assertTrue([ln for ln in lines if ln.startswith("PROBLEM: ")], lines)

        each(self, HOSTILE_JSON + (deep_json(), "{not json", "[]") + HOSTILE_NUMBERS, check)

    def test_every_reader_finds_the_files_of_the_uploaded_layout(self):
        # CISHARDOUT1: upload-artifact roots the artifact at the least common ancestor of its paths
        paths = shard_uploads(WorkflowArtifactNameTest.TEXT)
        top = posixpath.commonpath([posixpath.dirname(p) for p in paths])
        inside = [posixpath.relpath(p, top or ".") for p in paths]
        self.assertEqual(sorted(inside), ["run-id.txt", "shard-report.json", "shard-summary.txt"])
        for i in range(1, self.N + 1):
            text = {"run-id.txt": "4711\n", "shard-summary.txt": "OK\n", "shard-report.json": json.dumps(self.report(i))}
            for rel in inside:
                path = self.root / f"ci-shard-{i}-a1" / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text[posixpath.basename(rel)], encoding="utf-8")
        code, lines = self.run_aggregate()
        self.assertEqual((code, lines[-1]), (0, "OK"), lines)
        self.assertEqual(len(list(self.root.rglob("shard-summary.txt"))), self.N)  # the aggregate job's slowest list
        self.assertEqual(len(list(self.root.glob("ci-shard-*/shard-report.json"))), self.N)  # localci_shadow.py
        self.assertEqual(shadow.run_id(self.root), "4711")
        results = shadow.read_run(self.root, self.NAMES)["windows"]["results"]
        self.assertEqual({r[0] for r in results.values()}, {"pass"})


class WorkflowArtifactNameTest(unittest.TestCase):
    """CIFLAKE1: the shard artifact carries the run attempt; nothing else in the workflow moved."""

    TEXT = (SCRIPT.parents[1] / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")

    def test_shard_artifact_name_has_the_attempt(self):
        self.assertIn("name: ci-shard-${{ matrix.shard }}-a${{ github.run_attempt }}\n", self.TEXT)
        self.assertNotIn("name: ci-shard-${{ matrix.shard }}\n", self.TEXT)
        try:
            import yaml
        except ImportError:
            return
        doc = yaml.safe_load(self.TEXT)
        upload = [s for s in doc["jobs"]["shard"]["steps"] if "upload-artifact" in s.get("uses", "")]
        self.assertEqual(upload[0]["with"]["name"], "ci-shard-${{ matrix.shard }}-a${{ github.run_attempt }}")

    def test_the_rest_is_unchanged(self):
        for needle in ('branches: ["ci/**"]', "workflow_dispatch:", "pattern: ci-shard-*", "path: shards",
                       "shard: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16]",
                       "--aggregate shards --shards 16", "cache-dependency-path: build/ci-pins.txt",
                       "name: ci-os-shadow\n"):
            self.assertIn(needle, self.TEXT)
        self.assertEqual([int(n) for n in re.findall(r"timeout-minutes: (\d+)", self.TEXT)], [90, 30, 15, 60])


def step_text(text, name):
    """One workflow step, from its name to the next blank line."""
    return text.split(f"- name: {name}\n", 1)[1].split("\n\n", 1)[0]


def shard_uploads(text):
    return re.findall(r"^ {12}(\S+)$", step_text(text, "Upload this shard's summary and report"), re.MULTILINE)


class ShardOutputPlaceTest(unittest.TestCase):
    """CISHARDOUT1: the shard step writes in build/ only; its log growing in the root turned test_engine_canary red.
    Read as text: yaml is not installed everywhere."""

    TEXT = WorkflowArtifactNameTest.TEXT

    def test_no_output_of_the_shard_step_lies_outside_build(self):
        step = step_text(self.TEXT, "Run this shard")
        writes = re.findall(r"(?:Set-Content(?: -Encoding \w+)?|Out-File|Tee-Object|--report|[*\d]?>{1,2}) *(\S+)", step)
        self.assertEqual(sorted(posixpath.basename(w) for w in writes),
                         ["run-id.txt", "shard-report.json", "shard-summary.txt"])
        named = re.findall(r"[^\s\"']+\.(?:txt|json)\b", step)  # also what is read back
        self.assertEqual([p for p in writes + named if not posixpath.normpath(p).startswith("build/")], [])
        self.assertLessEqual(set(named), set(writes))
        self.assertEqual(sorted(shard_uploads(self.TEXT)), sorted(writes))
        for path in writes:  # the directory exists before the first write
            made = step.find(f"New-Item -ItemType Directory -Force {posixpath.dirname(path)} ")
            self.assertTrue(0 <= made < step.index(path), path)

    def test_pinned_actions_and_permissions_are_those_of_the_base(self):
        checkout = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
        python = "actions/setup-python@5fda3b95a4ea91299a34e894583c3862153e4b97"
        upload = "actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a"
        download = "actions/download-artifact@3e5f45b2cfb9172054b4087a40e8e0b5a5461e7c"
        self.assertEqual(re.findall(r"\buses: (.+)", self.TEXT),
                         [checkout, python, upload, checkout, python, download, upload, checkout, python,
                          checkout, python, upload])
        blocks = re.findall(r"^( *)permissions:(.*)\n((?:\1 +\S.*\n)+)", self.TEXT, re.MULTILINE)
        self.assertEqual([(rest, body.split()) for _, rest, body in blocks], [("", ["contents:", "read"])] * 2)
        self.assertEqual(self.TEXT.count("permissions:"), 2)
        self.assertNotIn("secrets.", self.TEXT)


class _Stream(io.StringIO):
    """stdout that keeps what was flushed: only that survives a run that is cut."""
    flushed = ""

    def reconfigure(self, **_):
        pass

    def flush(self):
        self.flushed = self.getvalue()


class _HalfStream(_Stream):
    """Writes each text in two halves; the first writer waits between them for a second one to come in."""

    def __init__(self):
        super().__init__()
        self.entered, self.second = 0, threading.Event()

    def write(self, text):
        self.entered += 1
        if self.entered == 2:
            self.second.set()
        middle = len(text) // 2
        super().write(text[:middle])
        if self.entered == 1:
            self.second.wait(1)  # under the lock nobody comes: a pause, never a verdict
        return super().write(text[middle:])


class RedUnitLineTests(unittest.TestCase):
    """PARPRINT1: a red unit is named the moment it ends, so a run cut before its final block shows it."""

    GREEN = "test_a (tests.{0}.X.test_a) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"
    RED = ("test_a (tests.{0}.X.test_a) ... FAIL\n\n======\nFAIL: test_a (tests.{0}.X.test_a)\nboom\n\n"
           "Ran 1 test in 0.1s\n\nFAILED (failures=1)\n")

    def run_units(self, outputs, *, workers=1, stream=None, on_end=None, hang=(), locks=None, ui=(),
                  clock=lambda: 100.0):
        """main() over one fake unit per module of ``outputs`` (red = exit 1), in that order:
        (exit code, stdout). ``on_end(module)`` is called just before a unit's child ends. With ``locks``
        (a temp folder) the run takes its real pool tokens and UI lock there; ``ui`` names the UI modules."""
        stream = stream or _Stream()
        names = list(outputs)
        ids = [f"tests.{name}.X.test_a" for name in names]
        discovery = {"modules": {n: {"split": False, "classes": {"X": [i]}} for n, i in zip(names, ids)},
                     "serial": ids, "errors": []}
        records = {f"tests.{name}.X": 100.0 - i for i, name in enumerate(names)}  # the longest starts first

        def popen(command, **_):
            name = next(n for n in names if any(part.startswith(f"tests.{n}") for part in command))
            text = outputs[name].format(name)

            code = int(not text.endswith("OK\n"))

            def end(timeout=None):
                if on_end:
                    on_end(name)
                return code
            # A hung child has not ended when it is asked; it ends when it is waited for, after the kill.
            return mock.Mock(pid=4242, returncode=code, stdout=io.BytesIO(), stderr=io.BytesIO(text.encode("utf-8")),
                             poll=(lambda: None) if name in hang else end, wait=end)

        env = {k: v for k, v in os.environ.items() if k not in ("CI", "JARVIS_DB_TRIPWIRE")}
        pool_for, ui_lock_for = (tp.pool_for, tp.ui_lock_for) if locks else (lambda *a: (None, 0, workers), lambda *a: None)
        with (mock.patch.dict(os.environ, env, clear=True), mock.patch.object(tp, "SHARDED", False),
              mock.patch.object(tp, "lock_dir", lambda: locks),
              mock.patch.object(tp, "discover", lambda selected: names),
              mock.patch.object(tp, "ui_modules", lambda found: set(ui)),
              mock.patch.object(tp, "discover_tests", lambda python, found, serial: discovery),
              mock.patch.object(tp, "load_durations", lambda path=None, key="classes": records if key == "classes" else {}),
              mock.patch.object(tp, "pool_for", pool_for),
              mock.patch.object(tp, "ui_lock_for", ui_lock_for),
              mock.patch.object(tp, "worker_env", lambda index, bases: {}),
              mock.patch.object(tp, "load_sensitive", lambda: {}),
              mock.patch.object(tp.subprocess, "Popen", popen),
              mock.patch.object(tp.subprocess, "run", lambda *a, **k: None),
              mock.patch.object(tp.os, "killpg", lambda *a: None, create=True),
              mock.patch.object(tp.time, "monotonic", clock),
              mock.patch.object(tp, "unit_timeout", lambda unit: 0.0 if unit.module in hang else 400.0),
              contextlib.redirect_stdout(stream)):
            code = tp.main(["--no-rerun", *(["--workers", "1", "--ui-workers", "1"] if locks else []), *names])
        return code, stream.getvalue()

    def test_neg_green_unit_prints_no_failed_line(self):
        code, text = self.run_units({"test_g": self.GREEN, "test_h": self.GREEN})
        self.assertEqual(0, code, text)
        self.assertNotIn("FAILED", text)
        code, text = self.run_units({"test_g": self.GREEN, "test_r": self.RED})
        self.assertEqual(1, code, text)
        self.assertNotIn("FAILED tests.test_g", text)

    def test_neg_final_summary_is_unchanged(self):
        code, text = self.run_units({"test_r": self.RED, "test_g": self.GREEN})
        self.assertEqual(1, code)
        early, final = text.split("\n\n", 1)
        self.assertEqual("===== FAILED tests.test_r", early.splitlines()[-1])
        self.assertEqual(final, "worker plain1: 0 s\n"
                                "Ran 2 tests in 0.0s wall (skipped=0, failures=1, errors=0)\n"
                                "\n===== FAILED: tests.test_r (exit 1) unittest -v tests.test_r\n"
                                "======\nFAIL: test_a (tests.test_r.X.test_a)\nboom\n\n"
                                "Ran 1 test in 0.1s\n\nFAILED (failures=1)\n\nFAILED\n")

    def test_red_unit_is_printed_before_the_run_ends(self):
        crash = "Fatal Python error: Aborted\n"  # no summary at all
        for name, output, hang in (("fail", self.RED, ()), ("crash", crash, ()), ("timeout", crash, ("test_r",))):
            with self.subTest(name):
                stream, seen = _Stream(), {}
                self.run_units({"test_r": output, "test_g": self.GREEN}, stream=stream, hang=hang,
                               on_end=lambda module: seen.setdefault(module, stream.flushed))
                self.assertNotIn("===== FAILED", seen["test_r"])
                self.assertEqual(1, seen["test_g"].splitlines().count("===== FAILED tests.test_r"), seen["test_g"])

    def test_two_red_units_never_share_a_line(self):
        armed = threading.Event()
        together = threading.Barrier(2, timeout=60)  # both children end at the same moment

        class Late(_HalfStream):
            def write(self, text):  # only the workers' writes are cut in half
                return super().write(text) if armed.is_set() else _Stream.write(self, text)

        def on_end(_module):
            together.wait()
            armed.set()
        _, text = self.run_units({"test_r": self.RED, "test_s": self.RED}, workers=2, stream=Late(), on_end=on_end)
        lines = text.split("\nworker ", 1)[0].splitlines()
        self.assertEqual(["===== FAILED tests.test_r", "===== FAILED tests.test_s"],
                         sorted(line for line in lines if "FAILED" in line), text)


class CiPinsTest(unittest.TestCase):
    """XLSXCI1: every job that installs the pins gets the same nine exact versions, in one pip command."""

    #: CIOFFICE1: Word, PowerPoint, and the three packages that pip would otherwise take in any version for them.
    OFFICE = ["python-docx==1.2.0", "python-pptx==1.0.2", "lxml==6.2.1",
              "typing-extensions==4.16.0", "pillow==13.0.0", "xlsxwriter==3.3.7"]
    PINS = ["PySide6==6.11.2", "openpyxl==3.1.5", "et_xmlfile==2.0.0", *OFFICE]
    INSTALL = "run: python -m pip install -r build/ci-pins.txt"
    SETUP = "- uses: actions/setup-python@5fda3b95a4ea91299a34e894583c3862153e4b97"
    INSTALL_STEP = ("      - name: Install PySide6, openpyxl, et_xmlfile, python-docx, python-pptx, lxml, "
                    "typing-extensions, pillow and xlsxwriter")
    #: job -> its keys, its `if:` lines, its checkout depth, its shell and the two lines that write the pins.
    PWSH = ("pwsh", "New-Item -ItemType Directory -Force build | Out-Null",  # Set-Content writes one item per line
            "Set-Content -Encoding utf8 build/ci-pins.txt " + ", ".join(f'"{pin}"' for pin in PINS))
    BASH = ("bash", "mkdir -p build", "printf '" + "\\n".join(PINS) + "\\n' > build/ci-pins.txt")
    JOBS = {
        "shard": ("name runs-on timeout-minutes strategy env steps", [], 0, *PWSH),
        "aggregate": ("name needs if runs-on timeout-minutes env steps", ["if: always()"], 1, *PWSH),
        "os-shadow": ("name runs-on continue-on-error timeout-minutes permissions env steps", [], 0, *BASH),
    }

    @staticmethod
    def jobs():
        parts = re.split(r"^  ([\w-]+):\n", WorkflowArtifactNameTest.TEXT.split("\njobs:\n", 1)[1], flags=re.MULTILINE)
        return dict(zip(parts[1::2], parts[2::2]))

    @staticmethod
    def pip_lines(job):
        """Every whole line that names pip in any spelling, comments left out: nothing is matched by its form."""
        lines = [line.strip(" ") for line in job.split("\n")]  # a no-break space or form feed stays and is seen
        return [line for line in lines if "pip" in line.lower() and not line.startswith("#")]

    def test_ci_installs_the_exact_office_pins(self):
        self.check_top(WorkflowArtifactNameTest.TEXT)
        jobs = self.jobs()
        self.assertEqual(list(jobs), ["shard", "aggregate", "types", "os-shadow"])
        self.assertNotIn("ci-pins", jobs.pop("types"))  # runs no test, installs only its type checker
        for name, job in jobs.items():
            with self.subTest(name):
                self.check_job(name, job)

    def check_top(self, text):
        """No workflow-wide `env:` (PIP_DRY_RUN) or `defaults:` (working-directory) can change the install."""
        self.assertEqual(re.findall(r"^[^\s#][^:\n]*", text, re.MULTILINE),
                         ["name", "on", "permissions", "concurrency", "jobs"])

    def check_job(self, name, job):
        """XLSXCI1FIX2: every line from the job's env to the install, comments left out, so no variable, condition,
        step or line can be added there; after it no line may name the pins file or pip."""
        keys, conditions, depth, shell, folder, write = self.JOBS[name]
        lines = [line.rstrip(" ") for line in job.split("\n") if line.strip(" ") and not line.strip().startswith("#")]
        self.assertEqual(re.findall(r"^    ([^\s:]+)", "\n".join(lines), re.MULTILINE), keys.split())
        self.assertEqual([line.strip() for line in lines if re.match(r" {4}if\b", line)], conditions)
        start = lines.index("    env:")
        expected = [
            "    env:",
            '      PYTHONUTF8: "1"',
            "    steps:",
            "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "        with:",
            f"          fetch-depth: {depth}",
            "          persist-credentials: false",
            "      - name: Pin the dependencies",
            f"        shell: {shell}",
            "        run: |",
            f"          {folder}",
            f"          {write}",
            "      - uses: actions/setup-python@5fda3b95a4ea91299a34e894583c3862153e4b97",
            "        with:",
            '          python-version: "3.13"',
            "          cache: pip",
            "          cache-dependency-path: build/ci-pins.txt",
            self.INSTALL_STEP,
            f"        shell: {shell}",
            f"        {self.INSTALL}",
        ]
        self.assertEqual(lines[start:start + len(expected)], expected)
        self.assertRegex(lines[start + len(expected)], r"^      - ")  # the install step ends there
        self.assertEqual([line.strip() for line in lines if "ci-pins" in line.lower()],
                         [write, "cache-dependency-path: build/ci-pins.txt", self.INSTALL])
        self.assertEqual(self.pip_lines(job), ["cache: pip", self.INSTALL])
        # PK3CI1: a second setup-python after the install would run the tests on a Python without the pins
        self.assertEqual([line.strip() for line in lines if "setup-python" in line.lower()], [self.SETUP])

    def test_second_setup_python_refused(self):
        jobs = self.jobs()
        for name in self.JOBS:
            self.check_job(name, jobs[name])
            run = f"        {self.INSTALL}\n"
            for step in (f"      {self.SETUP}\n", f'      {self.SETUP}\n        with:\n          python-version: "3.12"\n',
                         "      - uses: actions/setup-python@v5\n", '      - uses: "actions/setup-python@v5"\n',
                         "      - name: again\n        uses: Actions/Setup-Python@v5\n",
                         "      - {uses: actions/setup-python@v5}\n"):
                for changed in (jobs[name].replace(run, run + step), jobs[name].rstrip("\n") + "\n" + step):
                    with self.subTest(name, step=step, at_end=changed.endswith(step)):
                        self.assertEqual(changed.count(step), jobs[name].count(step) + 1)
                        with self.assertRaises(AssertionError):
                            self.check_job(name, changed)

    def test_neg_any_change_to_the_pins_or_their_install_is_seen(self):
        pin_step = "      - name: Pin the dependencies\n"
        install, run = f"{self.INSTALL_STEP}\n", f"        {self.INSTALL}\n"
        jobs = self.jobs()
        for name in self.JOBS:
            write = f"          {self.JOBS[name][-1]}\n"
            changes = [
                (install, install + "        if: false\n"),
                (install, install + '        "if": false\n'),
                (install, install + "        continue-on-error: true\n"),
                (run, run + "        if: false\n"),
                (run, run + "        continue-on-error: true\n"),
                (run, ""),
                (pin_step, pin_step + "        if: false\n"),
                (install, "      - run: echo openpyxl > build/ci-pins.txt\n\n" + install),
                (install, "      - run: echo openpyxl > build/ci-p*.txt\n\n" + install),
                (install, "      - uses: ./.github/actions/other\n\n" + install),
                (write, write + "          echo openpyxl >> build/ci-p*.txt\n"),
                (write, write.replace("openpyxl==3.1.5", "openpyxl==3.1.4")),
                (write, write.replace("et_xmlfile==2.0.0", "et_xmlfile")),
                (run, run + "\n      - run: echo openpyxl > build/CI-PINS.txt\n"),
                (run, run + "\n      - run: python -m pip uninstall -y openpyxl\n"),
                (write, write.replace("\n", "\u00a0\n")),
                (write, write.replace("\n", "\f\n")),
                (run, run.replace("\n", "\u00a0\n")),
                ("    steps:\n", '      PIP_DRY_RUN: "1"\n    steps:\n'),
                ("    steps:\n", "    if: false\n    steps:\n"),
                ("    steps:\n", "    defaults:\n      run:\n        working-directory: x\n    steps:\n"),
            ]
            if name == "aggregate":
                changes.append(("    if: always()\n    runs-on", "    if: false\n    runs-on"))
            for old, new in changes:
                with self.subTest(name, new=new[-80:]):
                    self.assertEqual(jobs[name].count(old), 1)
                    self.assertNotEqual(old, new)
                    with self.assertRaises(AssertionError):
                        self.check_job(name, jobs[name].replace(old, new))

    def test_neg_another_package_or_version_refused(self):
        jobs = self.jobs()
        for name in self.JOBS:
            write = self.JOBS[name][-1]
            join = "\\n" if name == "os-shadow" else '", "'
            changes = [write.replace(self.PINS[-1], self.PINS[-1] + join + extra)
                       for extra in ("requests==2.32.5", "python-docx", "lxml==6.2.0")]
            for pin in self.OFFICE:
                package, version = pin.split("==")
                changes += [write.replace(pin, other) for other in (
                    f"{package}=={version}.1", f"{package}=={version[:-1]}9", f"{package}>={version}", package,
                    f"{package}-x=={version}")]
                changes.append(write.replace(join + pin, ""))
            changes.append(write.replace(join.join(self.OFFICE[:2]), join.join(self.OFFICE[1::-1])))  # one fixed order
            self.assertEqual(len(set(changes)), 3 + 6 * len(self.OFFICE) + 1)
            for changed in changes:
                with self.subTest(name, changed=changed[-80:]):
                    self.assertEqual(jobs[name].count(write), 1)
                    self.assertNotEqual(changed, write)
                    with self.assertRaises(AssertionError):
                        self.check_job(name, jobs[name].replace(write, changed))
            step = f"{self.INSTALL_STEP}\n"  # the step says what it installs
            for package in (pin.split("==")[0] for pin in self.OFFICE):
                with self.subTest(name, step=package):
                    self.assertEqual(jobs[name].count(step), 1)
                    self.assertIn(package, step)
                    with self.assertRaises(AssertionError):
                        self.check_job(name, jobs[name].replace(step, step.replace(package, "x")))

    def test_neg_a_new_top_level_key_is_seen(self):
        text = WorkflowArtifactNameTest.TEXT
        for block in ('env:\n  PIP_DRY_RUN: "1"\n', "defaults:\n  run:\n    working-directory: x\n",
                      "defaults: {run: {working-directory: x}}\n", '"env": {PIP_TARGET: x}\n'):
            for changed in (text.replace("\njobs:\n", f"\n{block}\njobs:\n"), text + block):
                with self.subTest(block, at_end=changed.endswith(block)):
                    self.assertIn(block, changed)
                    with self.assertRaises(AssertionError):
                        self.check_top(changed)

    def test_neg_any_other_pip_line_is_seen(self):
        self.assertEqual(self.pip_lines(f"  # its own pip cache\n  cache: pip\n  {self.INSTALL}\n"),
                         ["cache: pip", self.INSTALL])
        for line in ("run: echo python -m pip install -r build/ci-pins.txt", "python -m pip  install x",
                     "python -m  pip install x", "pip\tinstall x", "pip3 install x", "pip.exe install x",
                     "python -m pip --quiet install x", "PIP INSTALL x", "python -m pip install \\",
                     self.INSTALL + " x", self.INSTALL + " || true"):
            with self.subTest(line):
                self.assertEqual(self.pip_lines(f"  cache: pip\n  {self.INSTALL}\n  {line}\n"),
                                 ["cache: pip", self.INSTALL, line])


class TrainPoolTests(unittest.TestCase):
    """TRAINPOOL1: a train run may take the last RESERVE tokens and stands first in the pool line and the UI line.
    Another run is an object in this process with another pid; every poll is one call in a fixed order (no clock)."""

    OTHER = 999991

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="jarvis-trainpool-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.made = 0
        self.patch("pid_alive", lambda pid: pid == os.getpid() or pid >= self.OTHER)
        self.patch("_say", lambda *args: None)

    def patch(self, name, value):
        patch = mock.patch.object(tp, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def folder(self, name, git="file"):
        """A checkout: a linked worktree (.git is a file), a main checkout (a directory) or no checkout."""
        path = Path(tempfile.mkdtemp(dir=self.dir)) / name
        path.mkdir()
        if git == "file":
            (path / ".git").write_text("gitdir: x", encoding="utf-8")
        elif git == "dir":
            (path / ".git").mkdir()
        return path

    def pool(self, name, budget=16):
        with mock.patch.object(tp, "ROOT", self.folder(name)):
            pool = tp.TestPool(self.dir, budget)
        self.made += 1
        pool.key = str(self.OTHER + self.made)
        pool.entry.update(pid=self.OTHER + self.made, created=None)
        return pool

    def poll(self, pool, want=16):
        with contextlib.redirect_stdout(io.StringIO()):
            return pool.try_acquire(want)

    def others(self, *tokens):
        held = {str(self.OTHER + 100 + i): t for i, t in enumerate(tokens)}
        (self.dir / "pool.json").write_text(json.dumps(held), encoding="utf-8")
        return held

    def line(self, name="pool-queue.json"):
        return [e["id"] for e in json.loads((self.dir / name).read_text(encoding="utf-8"))]

    def ui(self, name, lane="FOO"):
        with mock.patch.object(tp, "ROOT", self.folder(name)), mock.patch.dict(os.environ, {"CONV_LANE": lane}):
            return tp.UiLock(self.dir, "test")

    def test_neg_another_run_never_takes_the_reserve(self):
        self.assertEqual(tp.RESERVE, 6)
        for budget, tokens, want, got in ((16, (), 16, 10), (16, (4,), 16, 6), (16, (9,), 16, 1), (16, (10,), 16, 0),
                                          (16, (5, 5), 1, 0), (16, (12,), 16, 0), (10, (), 10, 4), (10, (4,), 10, 0),
                                          (16, (), 3, 3)):
            with self.subTest(budget=budget, held=tokens, want=want):
                self.others(*tokens)
                self.assertEqual(self.pool("trainpool1", budget)._take(want), got)

    def test_neg_a_folder_that_only_contains_the_word_is_no_train(self):
        for name in ("clrev-int-train829", "xint-train829", "trainpool1", "train829", "inttrain829", "int-trai", "int-829"):
            with self.subTest(name):
                self.assertFalse(tp.is_train(self.folder(name)))
        self.assertFalse(tp.is_train(self.folder("int-train829") / "scripts"))
        for name in ("int-train829", "INT-TRAIN829", "Int-Train829"):
            with self.subTest(name):
                self.assertTrue(tp.is_train(self.folder(name)))

    def test_neg_a_train_name_without_a_worktree_is_no_train(self):
        for git in ("dir", "none"):
            with self.subTest(git):
                self.assertFalse(tp.is_train(self.folder("int-train829", git)))

    def test_neg_no_environment_variable_makes_a_train(self):
        names = {"CONV_LANE": "INT-TRAIN829"}
        with mock.patch.dict(os.environ, names):
            self.assertEqual(self.pool("trainpool1")._take(16), 10)
        self.assertEqual(self.ui("trainpool1", "INT-TRAIN829").entry["prio"], 0)

    def test_neg_a_small_budget_still_gives_one_token(self):
        for budget in range(1, 8):
            with self.subTest(budget):
                self.others()
                self.assertEqual(self.pool("trainpool1", budget)._take(8), 1)
                self.others(1)
                self.assertEqual(self.pool("trainpool1", budget)._take(8), 0)

    def test_neg_a_held_ui_lock_is_not_taken_away(self):
        holder, train = self.ui("trainpool1"), self.ui("int-train829")
        self.assertTrue(holder.try_acquire())
        before = (self.dir / "ui.json").read_text(encoding="utf-8")
        self.assertFalse(train.try_acquire())
        self.assertEqual((self.dir / "ui.json").read_text(encoding="utf-8"), before)
        holder.release()
        self.assertTrue(train.try_acquire())

    def test_a_train_takes_the_reserve(self):
        for tokens, want, got in (((), 16, 16), ((), 10, 10), ((10,), 16, 6), ((5, 5), 4, 4), ((2, 2, 2), 16, 10),
                                  ((15,), 16, 1), ((16,), 16, 0)):
            with self.subTest(held=tokens, want=want):
                held = self.others(*tokens)
                train = self.pool("int-train829")
                self.assertEqual(train._take(want), got)
                after = json.loads((self.dir / "pool.json").read_text(encoding="utf-8"))
                self.assertEqual(after, {**held, train.key: got} if got else held)  # nobody lost a token

    def test_a_waiting_train_is_first_in_line(self):
        self.others(16)
        first, second, train = self.pool("a"), self.pool("b"), self.pool("int-train829")
        for run in (first, second, train):
            self.assertEqual(self.poll(run), 0)
        self.assertEqual(self.line(), [run.entry["id"] for run in (train, first, second)])
        self.others(8)
        self.assertEqual(self.poll(first), 0)  # tokens are free, but the train is next
        self.assertEqual(self.poll(train), 8)
        self.assertEqual(self.line(), [first.entry["id"], second.entry["id"]])

        holder, integration, ui_train = self.ui("a"), self.ui("b", "INT9"), self.ui("INT-TRAIN829")
        self.assertTrue(holder.try_acquire())
        self.assertFalse(integration.try_acquire())
        self.assertFalse(ui_train.try_acquire())
        holder.release()
        self.assertFalse(integration.try_acquire())
        self.assertTrue(ui_train.try_acquire())
        ui_train.release()
        self.assertTrue(integration.try_acquire())

    def test_two_trains_keep_their_order(self):
        self.others(16)
        plain, one, two = self.pool("a"), self.pool("int-train829"), self.pool("int-train830")
        for run in (plain, one, two, two, one):
            self.assertEqual(self.poll(run), 0)
        self.assertEqual(self.line(), [run.entry["id"] for run in (one, two, plain)])

        holder, ui_one, ui_two = self.ui("a"), self.ui("int-train829"), self.ui("int-train830")
        self.assertTrue(holder.try_acquire())
        for lock in (ui_one, ui_two):
            self.assertFalse(lock.try_acquire())
        holder.release()
        self.assertFalse(ui_two.try_acquire())
        self.assertTrue(ui_one.try_acquire())

    def test_an_old_line_without_the_mark_is_read_as_before(self):
        self.others(16)
        pid = self.OTHER + 50
        old = [{"id": "old", "pid": pid, "created": None}]
        odd = [{"id": f"odd{i}", "pid": pid, "created": None, "train": v} for i, v in enumerate((None, 1, "yes", [], {}))]
        text = json.dumps([*old, *odd, 5, {"train": True}])
        (self.dir / "pool-queue.json").write_text(text, encoding="utf-8")
        plain, train = self.pool("a"), self.pool("int-train829")
        waiting = [e["id"] for e in old + odd]
        self.assertEqual(self.poll(plain), 0)
        self.assertEqual(self.line(), [*waiting, plain.entry["id"]])
        self.assertEqual(self.poll(train), 0)
        self.assertEqual(self.line(), [train.entry["id"], *waiting, plain.entry["id"]])


class _ChildClock:
    """TESTLIMIT1: the time of a real child's run, moved only by the child: its line ``clock +N`` on stderr is N
    seconds. The runner has looked at its limits before and after each move and the child goes on only then, so
    the load of the machine decides nothing."""

    def __init__(self, folder):
        self.now, self.looks, self.cut, self.longest, self.moves = 100.0, 0, False, 0, 0
        clock = self

        def looked():
            looks = clock.looks
            while clock.looks < looks + 2 and not clock.cut:
                tp.time.sleep(0.001)

        class Reader(tp._Reader):
            def join(self, timeout=None):
                if timeout is None:  # only after a cut
                    clock.cut = True
                    return super().join()
                clock.looks += 1
                return super().join(min(timeout, 0.01))

            def scan(self, chunk):
                for piece in chunk.splitlines(keepends=True):
                    if move := re.fullmatch(rb"clock \+(\d+)\r?\n", piece):
                        looked()
                        clock.now += int(move[1])
                        looked()
                        clock.moves += 1
                        Path(folder, f"moved{clock.moves}").touch()
                    super().scan(piece)
                    clock.longest = max(clock.longest, len(self.line))
        self.reader = Reader


class UnitLimitTests(unittest.TestCase):
    """TESTLIMIT1: the limit of a unit counts from its last finished test, and a hard cap stands above it."""
    LIMIT = 100.0
    CHILD = ("import os, sys, time, unittest\n"
             "moves = []\n"
             "def clock(seconds):\n"
             "    moves.append(seconds)\n"
             "    sys.stderr.write(f'\\nclock +{seconds}\\n')\n"
             "    sys.stderr.flush()\n"
             "    while not os.path.exists(f'moved{len(moves)}'):\n"
             "        time.sleep(0.002)\n"
             "class T(unittest.TestCase):\n")

    def run_child(self, *bodies):
        """run_unit() over a real child whose test_a, test_b, ... have these bodies: (result, stdout, clock)."""
        out = io.StringIO()
        names = [f"test_{chr(97 + i)}" for i in range(len(bodies))]
        with tempfile.TemporaryDirectory(prefix="TESTLIMIT1-") as folder:
            clock = _ChildClock(folder)
            tests = Path(folder, "tests")
            tests.mkdir()
            (tests / "__init__.py").write_text("", encoding="utf-8")
            code = "".join(f"    def {name}(self):\n        {body}\n" for name, body in zip(names, bodies))
            (tests / "test_limit.py").write_text(self.CHILD + code, encoding="utf-8")
            unit = tp.Unit("test_limit", [""], [f"tests.test_limit.T.{name}" for name in names], None, False)
            with (mock.patch.object(tp, "ROOT", Path(folder)), mock.patch.object(tp, "_Reader", clock.reader),
                  mock.patch.object(tp, "unit_timeout", lambda u: self.LIMIT),
                  mock.patch.object(tp.time, "monotonic", lambda: clock.now), contextlib.redirect_stdout(out)):
                result = tp.run_unit(sys.executable, unit, dict(os.environ), None)
        return result, out.getvalue(), clock

    def assert_cut(self, result, printed, line):
        """Red, and the TIMEOUT line (a pattern) stands in the printed text and in the unit's output."""
        self.assertTrue(result.timed_out)
        self.assertFalse(result.ok)
        for text in (printed, result.output):
            self.assertRegex(text, f"(?m)^{line}$")

    def test_neg_a_hung_test_is_cut_after_the_silence_limit(self):
        result, printed, _ = self.run_child("clock(60)", "clock(99); clock(1); time.sleep(30)")
        self.assert_cut(result, printed, r"TIMEOUT: tests\.test_limit after 100s; last test line: test_b .*; "
                                         r"silence limit met: 100s without a finished test, 160s in all")

    def test_neg_a_unit_that_prints_but_finishes_no_test_is_cut(self):
        noise = ("[(print('working', i, file=sys.stderr), print('test_z (tests.x.T.test_z) ...', file=sys.stderr),"
                 " clock(40)) for i in range(3)]")
        result, printed, _ = self.run_child(noise + "; time.sleep(30)")
        self.assert_cut(result, printed, r"TIMEOUT: tests\.test_limit after 100s; .*; "
                                         r"silence limit met: 120s without a finished test, 120s in all")
        self.assertIn("working 2", result.output)

    def test_ok_on_stderr_is_no_result(self):
        say = "print('ok', file=sys.stderr)"
        with self.subTest("a hung test that writes ok"):
            result, printed, _ = self.run_child(f"clock(60); {say}; clock(60)")
            self.assert_cut(result, printed, r"TIMEOUT: tests\.test_limit after 100s; .*; "
                                             r"silence limit met: 120s without a finished test, 120s in all")
        for name, body in (("an early ok does not use up the test's end", f"{say}; clock(60)"),
                           ("text without a line end hides no end", "clock(60); sys.stderr.write('working')")):
            with self.subTest(name):
                result, printed, _ = self.run_child(body, "clock(60)")
                self.assertTrue(result.ok, result.output[-300:])
                self.assertEqual((result.timed_out, result.ran, result.wall), (False, 2, 120.0))
                self.assertNotIn("TIMEOUT", printed)

    def test_the_finished_file_is_looked_at_every_second(self):
        now = [0.0]
        with tempfile.TemporaryDirectory(prefix="PK4TOOLS1-") as folder:
            finished = Path(folder, "finished")

            def join(timeout):
                now[0] += timeout
                if now[0] >= 50 and not finished.exists():
                    finished.write_bytes(b".")
            reader = mock.Mock(is_alive=lambda: True, join=join, progress=0.0)
            with mock.patch.object(tp.time, "monotonic", lambda: now[0]):
                met = tp._limit_met(mock.Mock(), reader, reader, 0.0, 100.0, finished)
        self.assertEqual(met, (100.0, "silence limit met: 100s without a finished test, 150s in all"))

    def test_neg_the_hard_cap_cuts_an_endless_unit(self):
        result, printed, _ = self.run_child(*["clock(90)"] * 7, "time.sleep(30)")
        self.assert_cut(result, printed, r"TIMEOUT: tests\.test_limit after 600s; last test line: test_[gh] .*; "
                                         r"hard cap met: \d+s without a finished test, 630s in all")

    def test_neg_a_failed_test_stays_red(self):
        result, printed, _ = self.run_child("clock(90)", "clock(90); self.fail('boom')", "clock(90)")
        self.assertFalse(result.ok)
        self.assertFalse(result.timed_out)
        self.assertEqual((result.returncode, result.ran, result.failures), (1, 3, 1), result.output[-300:])
        self.assertIn("===== FAILED tests.test_limit", printed)

    def test_a_slow_unit_that_goes_on_is_not_cut(self):
        result, printed, clock = self.run_child(*["clock(90)"] * 5)
        self.assertEqual(clock.now, 550.0)
        self.assertTrue(result.ok, result.output[-300:])
        self.assertFalse(result.timed_out)
        self.assertEqual((result.ran, result.wall), (5, 450.0))
        self.assertNotIn("TIMEOUT", printed)

    def test_long_output_without_a_line_end_does_not_block(self):
        size = 4 << 20
        result, _, clock = self.run_child(f"sys.stderr.write('e' * {size}); print('o' * {size})")
        self.assertTrue(result.ok, result.output[-300:])
        self.assertTrue(result.output.startswith("o" * size + "\ntest_a (tests.test_limit.T.test_a) ... " + "e" * size))
        self.assertLessEqual(clock.longest, 2 * tp._LINE_EDGE)

    def test_the_timeout_line_names_the_limit_and_the_last_test(self):
        result, printed, _ = self.run_child("clock(90)", "clock(100); time.sleep(30)")
        line = ("TIMEOUT: tests.test_limit after 100s; last test line: test_b (tests.test_limit.T.test_b) ...; "
                "silence limit met: 100s without a finished test, 190s in all")
        self.assertIn(line, printed.splitlines())
        self.assertIn(line, result.output.splitlines())

    def test_hard_cap_is_six_limits_at_most_45_minutes_and_never_under_the_limit(self):
        for limit, cap in ((1.0, 6.0), (120.0, 720.0), (449.0, 2694.0), (600.0, 2700.0), (2700.0, 2700.0), (5000.0, 5000.0)):
            with self.subTest(limit=limit):
                self.assertEqual(tp.hard_cap(limit), cap)

    def read(self, *parts):
        """A reader that has read these byte strings, each one second (from 1.0) and one read() of its own."""
        clock = iter(range(1, 100))
        pipe = mock.MagicMock()
        now = [0]

        def read1(size):
            now[0] = next(clock)
            return parts[now[0] - 1] if now[0] <= len(parts) else b""
        pipe.read1 = read1
        reader = tp._Reader(pipe, 0)
        with mock.patch.object(tp.time, "monotonic", lambda: now[0]):
            reader.run()
        return reader

    def test_only_a_newly_finished_test_is_progress(self):
        name = b"test_a (tests.m.T.test_a)"
        for end in (b"ok", b"FAIL", b"ERROR", b"expected failure", b"unexpected success", b"skipped 'no'"):
            for parts in ((name + b" ... " + end + b"\r\n",), (name + b" ... noise\n" + end + b"\n",),
                          (name + b"\nWhat it does. ... " + end + b"\n",), (name + b" .", b".. " + end + b"\n")):
                with self.subTest(parts):
                    self.assertEqual(self.read(*parts).progress, len(parts))
        done = name + b" ... ok\n"
        for parts in ((name + b" ... ",), (name + b" ... \n",), (b"ok\n",), (b"setUpClass (tests.m.T) ... ERROR\n",),
                      (name + b" ... it is ok\n",), (name + b" ... ok",)):
            with self.subTest(parts):
                self.assertEqual(self.read(*parts).progress, 0)
        self.assertEqual(self.read(done, done, b"ok\n", done).progress, 1)
        self.assertEqual(self.read(done, done.replace(b"test_a", b"test_b")).progress, 2)

    def test_a_very_long_line_keeps_its_two_ends_only(self):
        name, long = b"test_a (tests.m.T.test_a) ... ", b"-" * 50_000
        self.assertEqual(self.read(long, long, name, b"ok\n").progress, 4)
        self.assertEqual(self.read(name, long, long, b" ... ok\n").progress, 4)
        self.assertEqual(len(self.read(name, long, long).line), 2 * tp._LINE_EDGE)

    def test_the_text_is_what_text_mode_gives(self):
        raw = "ı\r\nb\rc\n".encode("utf-8") + b"\xff\r\n\r"
        with tempfile.TemporaryDirectory(prefix="TESTLIMIT1-") as folder:
            path = Path(folder, "out")
            path.write_bytes(raw)
            expected = path.read_text(encoding="utf-8", errors="replace")
        self.assertEqual(self.read(*(raw[i:i + 1] for i in range(len(raw)))).text, expected)

    def test_a_unit_that_has_ended_is_not_cut_by_a_late_look(self):
        ended = mock.Mock(poll=lambda: 0)
        reader = tp._Reader(io.BytesIO(), 0.0)  # never started: read to its end
        with mock.patch.object(tp.time, "monotonic", lambda: 9999.0):
            self.assertIsNone(tp._limit_met(ended, reader, reader, 0.0, 100.0))
            ended.poll = lambda: None
            self.assertEqual(tp._limit_met(ended, reader, reader, 0.0, 100.0)[0], 100.0)


class WaitsLineTests(unittest.TestCase):
    """UILOCKLOG1: one line per run in waits.jsonl. The clock is a number that only the polls and the units move."""

    OTHER = 999991
    KEYS = ["time", "lane", "train", "ui_wait_s", "ui_held_s", "pool_wait_s", "ui_units", "exit", "ui_yields"]
    GREEN, RED = RedUnitLineTests.GREEN, RedUnitLineTests.RED

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="jarvis-waits-")) / "locks"
        self.addCleanup(shutil.rmtree, self.dir.parent, True)
        self.dir.mkdir()
        self.log = self.dir / "waits.jsonl"
        self.now, self.polls = 100.0, 0
        self.patch("pid_alive", lambda pid: pid in (os.getpid(), self.OTHER))
        self.patch("is_train", lambda folder: False)
        env = mock.patch.dict(os.environ, {"CONV_LANE": "LANEX"})
        env.start()
        self.addCleanup(env.stop)

    def patch(self, name, value, target=tp):
        patch = mock.patch.object(target, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def run_main(self, outputs, **options):
        return RedUnitLineTests().run_units(outputs, locks=self.dir, clock=lambda: self.now, **options)

    def rows(self):
        return [json.loads(line) for line in self.log.read_text(encoding="ascii").split("\n")[:-1]]

    def spend(self, seconds):
        """on_end: the unit takes ``seconds``, however often its child is asked."""
        left = [seconds]

        def on_end(name):
            if left:
                self.now += left.pop()
        return on_end

    def other_run_holds(self, pool_polls, ui_polls):
        """Another run holds every token, then the UI lock; each goes free after that many polls of ours."""
        (self.dir / "pool.json").write_text(json.dumps({str(self.OTHER): tp.POOL_TOKENS}), encoding="utf-8")
        (self.dir / "ui.json").write_text(json.dumps({"pid": self.OTHER, "lane": "O", "created": None}), encoding="utf-8")

        def sleep(seconds):
            if seconds < 1:
                return
            self.now += seconds
            self.polls += 1
            if self.polls == pool_polls:
                (self.dir / "pool.json").write_text("{}", encoding="utf-8")
            if self.polls == pool_polls + ui_polls:
                (self.dir / "ui.json").write_text("", encoding="utf-8")
        self.patch("sleep", sleep, tp.time)

    def test_neg_a_line_that_cannot_be_written_changes_nothing(self):
        clean = [self.run_main({"test_a": text}) for text in (self.GREEN, self.RED)]
        self.assertEqual([0, 1], [code for code, _ in clean])
        self.log.unlink()
        self.log.mkdir()  # no file can be opened there
        self.assertEqual(clean, [self.run_main({"test_a": text}) for text in (self.GREEN, self.RED)])
        self.log.rmdir()
        for error in (OSError("disk full"), ValueError("x")):
            with self.subTest(error=error), mock.patch.object(tp, "_add_wait", side_effect=error) as add:
                self.assertEqual(clean[0], self.run_main({"test_a": self.GREEN}))
                add.assert_called_once()

    def test_neg_a_log_that_stays_locked_is_given_up(self):
        class Forever(BaseException):
            pass
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) > 1000:
                raise Forever
        self.log.write_bytes(b"old\n")
        fd = os.open(self.log, os.O_RDWR)
        try:
            self.assertTrue(tp._waits_lock(fd))
            with mock.patch.object(tp.time, "sleep", sleep):
                tp._add_wait(self.log, b"new\n")
            tp._waits_unlock(fd)
        finally:
            os.close(fd)
        self.assertEqual(tp.WAITS_TRIES, len(sleeps))
        self.assertLessEqual(sum(sleeps), 5.01)
        self.assertEqual(b"old\n", self.log.read_bytes())

    def test_neg_two_runs_at_once_lose_no_line(self):
        """The first run stops between its read and its write until a second one reads too (under the lock: none)."""
        self.patch("WAITS_LINES", 3)
        self.log.write_bytes(b"1\n2\n3\n")
        tail, entered, second = tp._waits_tail, [], threading.Event()

        def slow(fd):
            entered.append(fd)
            got = tail(fd)
            if len(entered) == 1:
                second.wait(1)  # a pause, never a verdict
            else:
                second.set()
            return got
        self.patch("_waits_tail", slow)
        runs = [threading.Thread(target=tp._add_wait, args=(self.log, line)) for line in (b"a\n", b"b\n")]
        for run in runs:
            run.start()
        for run in runs:
            run.join()
        self.assertEqual([b"3", b"a", b"b"], sorted(self.log.read_bytes().split(b"\n")[:-1]))

    def test_neg_no_line_under_ci(self):
        with mock.patch.object(tp, "_add_wait") as add, mock.patch.object(tp, "_now") as now:
            tp.log_waits(None, None, 1, 0)
        add.assert_not_called()
        now.assert_not_called()  # left at once, not through an error that log_waits hides

    def test_neg_a_long_name_is_cut_to_200_bytes(self):
        with mock.patch.dict(os.environ, {"CONV_LANE": "\u015f\n" * 5000}):
            self.assertEqual(0, self.run_main({"test_a": self.GREEN})[0])
        self.assertEqual("_" * 200, self.rows()[0]["lane"])
        self.assertLess(self.log.stat().st_size, tp.WAITS_BYTES // tp.WAITS_LINES)

    def test_a_run_that_waited_writes_its_seconds(self):
        self.other_run_holds(pool_polls=2, ui_polls=3)
        self.patch("_now", lambda: tp.datetime(2027, 1, 1, 9, 0, tzinfo=tp.timezone.utc))
        code, text = self.run_main({"test_u": self.GREEN}, ui=["test_u"], on_end=self.spend(7.0))
        self.assertEqual(0, code, text)
        row, = self.rows()
        self.assertEqual(self.KEYS, list(row))
        self.assertEqual({"time": "2027-01-01T09:00:00+00:00", "lane": "LANEX", "train": False, "ui_wait_s": 6.0,
                          "ui_held_s": 7.0, "pool_wait_s": 4.0, "ui_units": 1, "exit": 0, "ui_yields": 0}, row)

    def test_a_run_cut_while_it_waited_writes_the_wait_and_no_exit_code(self):
        self.other_run_holds(pool_polls=1, ui_polls=99)

        def wait(lock):
            self.now += 5.0
            raise KeyboardInterrupt
        self.patch("wait", wait, tp.UiLock)
        with self.assertRaises(KeyboardInterrupt):
            self.run_main({"test_u": self.GREEN}, ui=["test_u"])
        row, = self.rows()
        self.assertEqual((5.0, 0, None), (row["ui_wait_s"], row["ui_held_s"], row["exit"]))

    def train_joins_twice(self, cut_at=0):
        """A train joins the line in the first two UI units. Each of our polls costs 5 s: the train takes the
        lock in the first one and is done in the second. ``cut_at``: our run is cut in that poll."""
        train = tp.UiLock(self.dir, "train")
        train.entry["prio"] = -1
        joins = [True, True]

        def on_end(name):
            self.now += 3.5  # a unit's child is asked twice
            if joins and not any(e["id"] == train.entry["id"] for e in self.line()):
                joins.pop()
                self.assertFalse(train.try_acquire())

        def wait(lock):
            self.now += 5.0
            self.polls += 1
            if self.polls == cut_at:
                raise KeyboardInterrupt
            if train.held:
                train.release()
            else:
                self.assertTrue(train.try_acquire())
        self.patch("wait", wait, tp.UiLock)
        return on_end

    def line(self):
        try:
            return json.loads((self.dir / "ui-queue.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return []

    def test_the_log_sums_the_pieces(self):
        units = {name: self.GREEN for name in ("test_u", "test_v", "test_w")}
        code, text = self.run_main(units, ui=list(units), on_end=self.train_joins_twice())
        self.assertEqual(0, code, text)
        row, = self.rows()
        self.assertEqual(self.KEYS, list(row))
        self.assertEqual((20.0, 3, 0, 2), tuple(row[k] for k in ("ui_wait_s", "ui_units", "exit", "ui_yields")))
        self.assertEqual(self.now - 100.0 - 20.0, row["ui_held_s"])  # every second that was no poll

    def test_a_run_cut_in_a_later_piece_writes_both_sums(self):
        units = {name: self.GREEN for name in ("test_u", "test_v", "test_w")}
        with self.assertRaises(KeyboardInterrupt):
            self.run_main(units, ui=list(units), on_end=self.train_joins_twice(cut_at=3))
        row, = self.rows()
        self.assertEqual((15.0, None, 2), tuple(row[k] for k in ("ui_wait_s", "exit", "ui_yields")))
        self.assertEqual(self.now - 100.0 - 15.0, row["ui_held_s"])

    def test_a_run_without_ui_units_writes_zero(self):
        self.patch("is_train", lambda folder: True)
        (self.dir / "ui.json").write_text(json.dumps({"pid": self.OTHER, "lane": "O", "created": None}), encoding="utf-8")
        with mock.patch.object(tp.UiLock, "try_acquire", side_effect=AssertionError("asked for the UI lock")):
            code, text = self.run_main({"test_a": self.RED, "test_b": self.GREEN}, on_end=self.spend(7.0))
        self.assertEqual(1, code, text)
        row, = self.rows()
        self.assertEqual((0, 0, 0, 0), tuple(row[k] for k in ("ui_wait_s", "ui_held_s", "pool_wait_s", "ui_units")))
        self.assertEqual((True, 1), (row["train"], row["exit"]))

    def test_the_file_keeps_its_newest_lines(self):
        self.assertEqual(5000, tp.WAITS_LINES)
        self.log.write_bytes(b"".join(b"%d\n" % i for i in range(4999)))
        tp._add_wait(self.log, b"a\n")
        self.assertEqual([b"0", b"a"], self.log.read_bytes().split(b"\n")[:-1][::4999])
        tp._add_wait(self.log, b"b\n")
        rows = self.log.read_bytes().split(b"\n")
        self.assertEqual((5001, b"1", [b"4998", b"a", b"b", b""]), (len(rows), rows[0], rows[-4:]))

    def test_a_huge_file_is_read_and_kept_only_at_its_end(self):
        self.patch("WAITS_BYTES", 10)
        self.log.write_bytes(b"x" * 50 + b"\n111\n222\n")
        sizes, read = [], os.read
        with mock.patch.object(tp.os, "read", lambda fd, size: sizes.append(size) or read(fd, size)):
            tp._add_wait(self.log, b"new\n")
        self.assertEqual([10], sizes)
        self.assertEqual(b"111\n222\nnew\n", self.log.read_bytes())

    def test_a_line_that_was_cut_off_spoils_only_itself(self):
        self.log.write_bytes(b"1\n{\"ti")
        tp._add_wait(self.log, b"new\n")
        self.assertEqual(b"1\n{\"ti\nnew\n", self.log.read_bytes())


class UiYieldTests(unittest.TestCase):
    """UILOCKYIELD1: the UI lock is shared between two UI units. The units are calls in this process, the clock is a
    number that only they move, and the pause between two polls is an event or a step of the other run."""

    DEAD, ARGS = 999991, argparse.Namespace(write_durations="", report="", durations=0, python=sys.executable)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="jarvis-uiyield-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.now, self.events, self.polls, self.mutex = 100.0, [], 0, threading.RLock()
        self.in_unit = lambda name: None
        self.patch("pid_alive", lambda pid: pid == os.getpid())
        self.patch("is_train", lambda folder: False)
        self.patch("_say", lambda *args: None)
        self.patch("worker_env", lambda index, bases: {})
        self.patch("run_unit", self.run_unit)
        self.patch("monotonic", lambda: self.now, tp.time)
        # UILOCKBEAT1: the wall clock stands still, so a waiter that asks once in a test never counts as silent
        self.patch("_now", lambda: datetime(2026, 12, 31, 0, 1, 40, tzinfo=timezone.utc))

    def patch(self, name, value, target=tp):
        patch = mock.patch.object(target, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def run_unit(self, python, unit, env, durations):
        self.events.append(f"+{unit.module}")
        try:
            self.in_unit(unit.module)
        finally:
            self.events.append(f"-{unit.module}")
        return tp.Result(unit, [], 0, "", 0.0)

    def lock(self, lane="LANEX", prio=1, session=None):
        """A run of the session named as its lane, or of ``session``."""
        with mock.patch.dict(os.environ, {"CONV_LANE": lane, "CLAUDE_CODE_SESSION_ID": lane if session is None else session}):
            lock = tp.UiLock(self.dir, "test")
        lock.entry["prio"] = prio
        return lock

    def suite(self, session, age=0.0, **fields):
        """UILOCKYIELD1FIX: a suite.json of that session, its heartbeat ``age`` seconds old on the test's clock."""
        self.patch("_now", lambda: datetime(2026, 12, 31, tzinfo=timezone.utc) + timedelta(seconds=self.now))
        beat = (tp._now() - timedelta(seconds=age)).isoformat()
        (self.dir / "suite.json").write_text(json.dumps({"lane": "FULL", "session": session, "started_at": beat, "command": "x",
                                                         "heartbeat": beat, **fields}), encoding="utf-8")

    def units(self, names, ui=True):
        return [tp.Unit(name, [""], [f"tests.{name}.T.test"], 1.0, ui) for name in names]

    def execute(self, lock, units, ui_workers=1, workers=1):
        results, *_ = tp.execute(self.ARGS, units, ui_workers, workers, lock)
        return [r.unit.module for r in results]

    def pause(self):
        """Between two polls; a run that polls this often waits for something that never comes."""
        self.polls += 1
        if self.polls > 1000:
            raise AssertionError("waits for ever")
        threading.Event().wait(0.01)  # a pause, never a verdict

    def serve(self, lock, *others):
        """Each poll of ``lock`` is a full turn of the first other run that gets the lock."""
        def wait():
            with self.mutex:
                for other in others:
                    if other.asked is not None and other.try_acquire():
                        self.events.append(other.entry["lane"])
                        other.release()
                        return
            self.pause()
        lock.wait = wait

    def started(self):
        return [e.lstrip("+") for e in self.events if not e.startswith("-")]

    def holder(self):
        return (self.dir / "ui.json").read_text(encoding="utf-8")

    def line(self):
        return [e["lane"] for e in json.loads((self.dir / "ui-queue.json").read_text(encoding="utf-8"))]

    def test_neg_two_runs_never_hold_at_once_over_a_yield(self):
        """Two runs in two threads, units of 400 s: each gives the lock back after its second and fourth one."""
        locks = {"a": self.lock("A"), "b": self.lock("B")}
        b_waits, inside, clashes = threading.Event(), [], []
        for lock in locks.values():
            lock.wait = lambda lock=lock: (b_waits.set() if lock is locks["b"] else None, self.pause())

        def in_unit(name):
            inside.append(name)
            if name == "a1":
                self.assertTrue(b_waits.wait(10))
            threading.Event().wait(0.02)  # room for the other run to break in
            with self.mutex:
                self.now += 400.0
            if len(inside) != 1 or not locks[name[0]].held or locks["ab".replace(name[0], "")].held:
                clashes.append((name, list(inside)))
            inside.remove(name)
        self.in_unit = in_unit
        done = {}

        def run(key):
            done[key] = self.execute(locks[key], self.units([f"{key}{i}" for i in range(1, 6)]))
        threads = {key: threading.Thread(target=run, args=(key,), daemon=True) for key in locks}
        threads["a"].start()
        while "+a1" not in self.events and threads["a"].is_alive():
            threading.Event().wait(0.01)
        threads["b"].start()
        for thread in threads.values():
            thread.join(30)
        self.assertEqual([], clashes)
        self.assertEqual(["a1", "a2", "b1", "b2", "a3", "a4", "b3", "b4", "a5", "b5"], self.started())
        self.assertEqual({key: [f"{key}{i}" for i in range(1, 6)] for key in locks}, done)
        self.assertEqual((2, 2), (locks["a"].yields, locks["b"].yields))

    def test_neg_a_holder_that_dies_in_a_yield_blocks_nobody_and_lets_one_in(self):
        """Dead after it joined the line (the lock is still its own), or after the lock went free."""
        for freed in (False, True):
            with self.subTest(freed=freed):
                holder, first, second = self.lock("H"), self.lock("L1"), self.lock("L2")
                holder.entry["pid"] = self.DEAD
                holder.record = json.dumps({**json.loads(holder.record), "pid": self.DEAD})
                with mock.patch.object(tp, "pid_alive", lambda pid: True):
                    self.assertTrue(holder.try_acquire())
                    self.assertFalse(first.try_acquire())
                    self.assertFalse(second.try_acquire())
                    if freed:
                        holder.give_way()
                        self.assertEqual("", self.holder())
                    else:
                        with mock.patch.object(holder, "_free", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                            holder.give_way()
                        self.assertFalse(first.try_acquire())  # the lock is not free before the holder let go
                    self.assertEqual(["L1", "L2", "H"], self.line())
                self.assertFalse(second.try_acquire())
                self.assertTrue(first.try_acquire())
                self.assertFalse(second.try_acquire())
                first.release()
                self.assertTrue(second.try_acquire())
                second.release()
                self.assertEqual([], self.line())

    def test_neg_a_running_unit_is_never_cut(self):
        """Two UI processes: the train comes while u1 and u2 run, u1 ends first and u3 is not started."""
        lock, train = self.lock(), self.lock("TRAIN", prio=-1)
        both, asked, early = threading.Barrier(2), threading.Event(), []

        def wait():
            with self.mutex:
                if train.asked is not None and train.try_acquire():
                    self.events.append("TRAIN")
                    train.release()
                elif train.asked is not None and not asked.is_set():
                    early.append((lock.held, self.holder() == lock.record))
                    asked.set()
            self.pause()
        lock.wait = wait

        def in_unit(name):
            if name in ("u1", "u2"):
                both.wait(10)
            if name == "u2":
                with self.mutex:
                    self.assertFalse(train.try_acquire())
                both.wait(10)
                self.assertTrue(asked.wait(10))  # u1 has ended and its process asked for the next unit
            elif name == "u1":
                both.wait(10)
        self.in_unit = in_unit
        self.assertEqual(["u1", "u2", "u3", "u4"], sorted(self.execute(lock, self.units(["u1", "u2", "u3", "u4"]), ui_workers=2)))
        self.assertEqual([(True, True)], early)  # the lock was ours as long as u2 ran
        self.assertEqual(["-u1", "-u2", "TRAIN"], self.events[2:5])
        self.assertEqual((1, 1), (lock.yields, self.events.count("TRAIN")))

    def test_neg_nobody_waits_nobody_yields(self):
        """Units of 700 s, and a line that is empty, holds only the dead or us, or is garbage."""
        lock = self.lock()
        lock.wait = lock.give_way = mock.Mock(side_effect=AssertionError("let go"))
        entry = {**self.lock("L").entry, "prio": -1}
        dead, own = {**entry, "pid": self.DEAD}, {**entry, "id": lock.entry["id"]}
        no_prio = {k: v for k, v in entry.items() if k != "prio"}
        texts = ["", "[]", "{", "7", "null", "[7]", "\x00\xff", json.dumps([dead]), json.dumps([own]), json.dumps([no_prio]),
                 json.dumps([{**entry, "prio": float("inf")}]), json.dumps([{**entry, "prio": "x"}])]
        records = []

        def in_unit(name):
            self.now += 700.0
            records.append(self.holder())
            (self.dir / "ui-queue.json").write_text(texts[int(name[1:])], encoding="utf-8")
        self.in_unit = in_unit
        names = [f"u{i:02}" for i in range(len(texts))]
        self.assertEqual(names, self.execute(lock, self.units(names)))
        self.assertEqual([lock.record] * len(texts), records)
        self.assertEqual((0, ""), (lock.yields, self.holder()))
        (self.dir / "ui-queue.json").write_text("[" * 60000, encoding="utf-8")
        self.assertFalse(lock.due())

    def test_neg_a_run_of_no_better_prio_waits_ten_minutes(self):
        for ours, theirs, due in ((1, 1, False), (0, 1, False), (-1, -1, False), (-1, 1, False), (1, 0, True), (0, -1, True)):
            with self.subTest(ours=ours, theirs=theirs):
                lock, other = self.lock(prio=ours), self.lock("L", prio=theirs)
                self.assertTrue(lock.try_acquire())
                self.assertFalse(other.try_acquire())
                self.now += 599.9
                self.assertEqual(due, lock.due())
                self.now += 0.2
                self.assertTrue(lock.due())
                other.release()
                lock.release()

    def test_neg_a_run_with_one_ui_unit_never_looks_at_the_line(self):
        lock, train = self.lock(), self.lock("TRAIN", prio=-1)
        lock.due = mock.Mock(side_effect=AssertionError("looked"))

        def in_unit(name):
            if name == "u1":
                self.now += 900.0
                self.assertFalse(train.try_acquire())
        self.in_unit = in_unit
        self.assertEqual(["p1", "u1"], sorted(self.execute(lock, self.units(["u1"]) + self.units(["p1"], ui=False))))
        self.assertEqual((0, 900.0), (lock.yields, lock.held_for))

    def test_neg_the_lock_is_not_taken_again_for_the_last_unit(self):
        """Two UI processes want the one UI unit at the same moment: the second finds none left and ends."""
        lock, both, asks = self.lock(), threading.Barrier(2), []
        self.patch("worker_env", lambda index, bases: both.wait(10) and {} or {})
        take = lock.try_acquire

        def try_acquire():
            asks.append(1)
            threading.Event().wait(0.2)  # the other process comes to the same point meanwhile
            return take()
        lock.try_acquire = try_acquire
        self.assertEqual(["u1"], self.execute(lock, self.units(["u1"]), ui_workers=2, workers=0))
        self.assertEqual(([1], False, ""), (asks, lock.held, self.holder()))

    def test_neg_a_unit_that_raises_does_not_stop_the_other_process(self):
        lock, train = self.lock(), self.lock("TRAIN", prio=-1)
        both = threading.Barrier(2)
        self.serve(lock, train)

        def in_unit(name):
            if name in ("u1", "u2"):
                both.wait(10)
            if name == "u1":
                with self.mutex:
                    self.assertFalse(train.try_acquire())
                both.wait(10)
                raise OSError("no child")
            if name == "u2":
                both.wait(10)  # the train is in line
        self.in_unit = in_unit
        with self.assertRaisesRegex(OSError, "no child"):
            self.execute(lock, self.units(["u1", "u2", "u3"]), ui_workers=2)
        self.assertEqual(["TRAIN", "u3"], self.started()[2:])

    def test_neg_without_a_lock_every_unit_runs_and_no_file_is_made(self):
        names = ["u1", "u2", "u3"]
        self.in_unit = lambda name: setattr(self, "now", self.now + 700.0)
        for ui_workers in (1, 2):
            with self.subTest(ui_workers=ui_workers):
                ran = self.execute(None, self.units(names) + self.units(["p1"], ui=False), ui_workers=ui_workers)
                self.assertEqual(["p1", *names], sorted(ran))
        self.assertEqual([], list(self.dir.iterdir()))

    def test_a_train_gets_the_lock_after_the_running_unit(self):
        """The lane that stood in line first goes after the train, and we go after both."""
        lock, lane, train = self.lock(), self.lock("LANE"), self.lock("TRAIN", prio=-1)
        self.serve(lock, lane, train)
        places = []
        give_way = lock.give_way
        lock.give_way = lambda: (give_way(), places.append(self.line()))

        def in_unit(name):
            self.now += 1.0
            if name == "u2":
                self.assertFalse(lane.try_acquire())
                self.assertFalse(train.try_acquire())
        self.in_unit = in_unit
        self.assertEqual(["u1", "u2", "u3", "u4"], self.execute(lock, self.units(["u1", "u2", "u3", "u4"])))
        self.assertEqual(["u1", "u2", "TRAIN", "LANE", "u3", "u4"], self.started())
        self.assertEqual([["LANE", "TRAIN", "LANEX"]], places)
        self.assertEqual((1, 1), (lock.yields, lock.entry["prio"]))

    def test_a_long_run_shares_after_ten_minutes(self):
        """Units of 300 s; a lane waits from the first one on, and again in the second piece, which counts anew."""
        self.assertEqual(600.0, tp.UI_SHARE_S)
        lock, lane = self.lock(), self.lock("LANE")
        self.serve(lock, lane)

        def in_unit(name):
            self.now += 300.0
            if name in ("u1", "u3"):
                self.assertFalse(lane.try_acquire())
        self.in_unit = in_unit
        names = [f"u{i}" for i in range(1, 8)]
        self.assertEqual(names, self.execute(lock, self.units(names)))
        self.assertEqual(["u1", "u2", "LANE", "u3", "u4", "LANE", "u5", "u6", "u7"], self.started())
        self.assertEqual((2, 2100.0), (lock.yields, lock.held_for))

    def test_every_unit_runs_exactly_once_over_three_yields(self):
        names, plain = [f"u{i}" for i in range(8)], ["p1", "p2", "p3"]
        for ui_workers in (1, 2):
            with self.subTest(ui_workers=ui_workers):
                self.events.clear()
                lock, train = self.lock(), self.lock("TRAIN", prio=-1)
                self.serve(lock, train)
                step = threading.Barrier(ui_workers)  # two processes: always two units at a time

                def in_unit(name):
                    if name in plain:
                        return
                    step.wait(10)
                    if name in ("u1", "u3", "u5"):
                        with self.mutex:
                            self.assertFalse(train.try_acquire())
                    step.wait(10)
                self.in_unit = in_unit
                ran = self.execute(lock, self.units(names) + self.units(plain, ui=False), ui_workers=ui_workers)
                self.assertEqual(sorted(names + plain), sorted(ran))
                self.assertEqual(sorted(names + plain + ["TRAIN"] * 3), sorted(self.started()))
                if ui_workers == 1:
                    self.assertEqual(names, [name for name in ran if name in names])
                self.assertEqual((3, False, ""), (lock.yields, lock.held, self.holder()))
                self.assertEqual([], self.line())

    def four_units(self, lock, waiter, seconds):
        """Four units of that length, the waiter in line from the first one on; what ran, in its order."""
        self.events.clear()
        self.serve(lock, waiter)

        def in_unit(name):
            self.now += seconds
            if name == "u1" or waiter.asked is not None:  # UILOCKBEAT1: as long as it waits, it asks
                self.assertFalse(waiter.try_acquire())
        self.in_unit = in_unit
        self.assertEqual(["u1", "u2", "u3", "u4"], self.execute(lock, self.units(["u1", "u2", "u3", "u4"])))
        waiter.release()
        return self.started()

    def test_neg_a_run_of_its_sessions_full_suite_keeps_the_lock(self):
        """UILOCKYIELD1FIX F1: the live suite.json of our session refuses every waiter, so neither reason to yield counts."""
        for prio, seconds in ((1, 700.0), (0, 1.0), (-1, 1.0), (-1, 700.0)):
            with self.subTest(prio=prio, seconds=seconds):
                self.suite("OURS")
                lock = self.lock(session="OURS")
                self.assertEqual(["u1", "u2", "u3", "u4"], self.four_units(lock, self.lock("W", prio=prio), seconds))
                self.assertEqual((0, ""), (lock.yields, self.holder()))

    def test_neg_a_waiter_that_another_sessions_suite_refuses_gets_no_yield(self):
        """The suite of a third session: the waiter could not take the lock, and neither could we again."""
        for prio, session in ((1, "W"), (-1, "W"), (-1, "")):
            with self.subTest(prio=prio, session=session):
                lock, waiter = self.lock(), self.lock("W", prio=prio, session=session)
                (self.dir / "suite.json").unlink(missing_ok=True)
                self.assertTrue(lock.try_acquire())
                self.suite("THIRD")
                self.assertFalse(waiter.try_acquire())
                self.now += 700.0
                self.assertFalse(waiter.try_acquire())  # UILOCKBEAT1: it still asks
                self.assertFalse(lock.due())
                suite_run = self.lock("FULL", session="THIRD")
                self.assertFalse(suite_run.try_acquire())
                self.assertTrue(lock.due())  # that one may take it
                lock.give_way()
                self.assertFalse(waiter.try_acquire())
                self.assertFalse(lock.try_acquire())
                self.assertTrue(suite_run.try_acquire())  # though the waiter stands before it
                for run in (suite_run, waiter, lock):
                    run.release()

    def test_neg_a_suite_run_keeps_the_lock_from_its_own_session_too(self):
        """A second run of the same suite may take the lock, but the suite's runs go one after the other."""
        self.suite("OURS")
        lock, second = self.lock(session="OURS"), self.lock("SECOND", prio=-1, session="OURS")
        self.assertEqual(["u1", "u2", "u3", "u4"], self.four_units(lock, second, 1.0))
        self.assertEqual(0, lock.yields)

    def test_neg_a_suite_without_a_session_is_nobodys(self):
        """Two runs without a session are not one session: that suite refuses both, so no yield and no way in."""
        lock, waiter = self.lock(session=""), self.lock("W", prio=-1, session="")
        self.assertTrue(lock.try_acquire())
        self.suite("")
        self.assertFalse(waiter.try_acquire())
        self.assertFalse(lock.due())
        lock.release()
        self.assertFalse(waiter.try_acquire())
        waiter.release()

    def test_a_waiter_with_older_code_still_counts_beside_another_sessions_suite(self):
        """Its entry names no session: it may be the suite's own run."""
        lock, waiter = self.lock(), self.lock("OLD", prio=-1)
        del waiter.entry["session"]
        self.assertTrue(lock.try_acquire())
        self.suite("THIRD")
        self.assertFalse(waiter.try_acquire())
        self.assertTrue(lock.due())
        waiter.release()
        lock.release()

    def test_neg_a_suite_run_passes_the_waiters_it_refuses(self):
        """They stood in line before its first turn, or its suite.json came between the look at the line and the yield."""
        for late in (False, True):
            with self.subTest(late=late):
                (self.dir / "suite.json").unlink(missing_ok=True)
                lock, train, second = self.lock(session="OURS"), self.lock("TRAIN", prio=-1), self.lock("SECOND", session="OURS")
                if late:
                    self.assertTrue(lock.try_acquire())
                    self.assertFalse(train.try_acquire())
                    self.assertTrue(lock.due())
                    self.suite("OURS")
                    lock.give_way()
                else:
                    self.suite("OURS")
                    self.assertFalse(train.try_acquire())
                self.assertFalse(train.try_acquire())
                self.assertTrue(lock.try_acquire())
                self.assertFalse(second.try_acquire())  # of the same suite, but the lock is held
                self.assertEqual(lock.record, self.holder())
                self.assertEqual(["TRAIN", "SECOND"], self.line())
                lock.release()
                self.assertTrue(second.try_acquire())
                second.release()
                (self.dir / "suite.json").write_text("", encoding="utf-8")
                self.assertTrue(train.try_acquire())
                train.release()

    def test_neg_a_suite_record_that_is_not_live_changes_nothing(self):
        """Ended, old, from the future, of no session, damaged or too long: the lock is given back as without it."""
        self.suite("OURS")
        live = (self.dir / "suite.json").read_bytes()
        rec = json.loads(live)
        texts = {"gone": None, "empty": b"", "cut": live[:-9], "not utf-8": live.replace(b"FULL", b"\xff"), "list": b"[7]",
                 "deep": b"[" * 60000, "no heartbeat": json.dumps({**rec, "heartbeat": None}).encode(),
                 "no date": json.dumps({**rec, "heartbeat": "soon"}).encode(),
                 "first year": json.dumps({**rec, "heartbeat": "0001-01-01T00:00:00+23:59"}).encode(),
                 "too long": live + b" " * tp._SUITE_BYTES,
                 "old": json.dumps({**rec, "heartbeat": "2026-12-30T23:00:00+00:00"}).encode(),
                 "future": json.dumps({**rec, "heartbeat": "2026-12-31T09:00:00+00:00"}).encode()}
        for name, data in texts.items():
            with self.subTest(name):
                self.now = 100.0
                (self.dir / "suite.json").unlink(missing_ok=True)
                if data is not None:
                    (self.dir / "suite.json").write_bytes(data)
                lock = self.lock(session="OURS")
                self.assertEqual(["u1", "TRAIN", "u2", "u3", "u4"], self.four_units(lock, self.lock("TRAIN", prio=-1), 1.0))

    def test_a_suite_that_ends_lets_the_waiter_in(self):
        """A live suite of ours for two units, then its file is emptied; and one whose heartbeat stops."""
        for emptied in (True, False):
            with self.subTest(emptied=emptied):
                self.now = 100.0
                self.events.clear()
                self.suite("OURS")
                lock, lane = self.lock(session="OURS"), self.lock("LANE")
                self.serve(lock, lane)

                def in_unit(name):
                    self.now += 1000.0
                    if name == "u1" or lane.asked is not None:  # UILOCKBEAT1: as long as it waits, it asks
                        self.assertFalse(lane.try_acquire())
                    if name == "u2" and emptied:
                        (self.dir / "suite.json").write_text("", encoding="utf-8")
                self.in_unit = in_unit
                names = ["u1", "u2", "u3", "u4"]
                self.assertEqual(names, self.execute(lock, self.units(names)))
                names.insert(2 if emptied else 3, "LANE")  # 3000 s without a heartbeat are more than 45 minutes
                self.assertEqual(names, self.started())


class UiBeatTests(unittest.TestCase):
    """UILOCKBEAT1: a run that hangs, as waiter or as holder, blocks nobody although its process lives. Both clocks are
    one number that only the test moves; every run is of this process, so each one counts as alive."""

    ARGS, FIRST = argparse.Namespace(write_durations="", report="", durations=0, python=sys.executable), 100.0
    DAY = datetime(2026, 12, 31, tzinfo=timezone.utc)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="jarvis-uibeat-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.now, self.said, self.started = self.FIRST, [], []
        self.in_unit = lambda name: None
        self.patch("pid_alive", lambda pid: pid == os.getpid())
        self.patch("is_train", lambda folder: False)
        self.patch("_say", self.said.append)
        self.patch("worker_env", lambda index, bases: {})
        self.patch("run_unit", self.run_unit)
        self.patch("monotonic", lambda: self.now, tp.time)
        self.patch("_now", self.wall)

    def patch(self, name, value, target=tp):
        patch = mock.patch.object(target, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def wall(self, ago=0.0):
        return self.DAY + timedelta(seconds=self.now - ago)

    def run_unit(self, python, unit, env, durations):
        self.started.append(unit.module)
        self.in_unit(unit.module)
        return tp.Result(unit, [], 0, "", 0.0)

    def execute(self, lock, names, plain=(), **workers):
        units = [tp.Unit(name, [""], [f"tests.{name}.T.test"], 1.0, name not in plain) for name in [*names, *plain]]
        tp.execute(self.ARGS, units, **{"ui_workers": 1, "workers": 1, **workers}, ui_lock=lock)

    def lock(self, lane, prio=1):
        with mock.patch.dict(os.environ, {"CONV_LANE": lane, "CLAUDE_CODE_SESSION_ID": lane}):
            lock = tp.UiLock(self.dir, "test")
        lock.entry["prio"] = prio
        return lock

    def holder(self):
        return (self.dir / "ui.json").read_text(encoding="utf-8")

    def line(self):
        return [e["lane"] for e in json.loads((self.dir / "ui-queue.json").read_text(encoding="utf-8"))]

    def passed(self):
        return [line for line in self.said if line.startswith("passed over")]

    def rewrite(self, name, **fields):
        """The one record of that file with other fields (None = the field is taken out)."""
        path = self.dir / name
        data = json.loads(path.read_text(encoding="utf-8"))
        rec = data[0] if isinstance(data, list) else data
        rec.update(fields)
        for key in [key for key, value in rec.items() if value is None]:
            del rec[key]
        path.write_text(json.dumps(data), encoding="utf-8")

    def waiting(self, *locks):
        """A holder took the lock, these runs came after it and it let go: the first one of them is first in line."""
        holder = self.lock("HOLDER")
        self.assertTrue(holder.try_acquire())
        for lock in locks:
            self.assertFalse(lock.try_acquire())
        holder.release()
        self.said.clear()

    def test_neg_a_waiter_that_stopped_asking_does_not_block_the_line(self):
        """1 January: the first in line lives and never asks again. Whoever drops it says so, and only that one."""
        for prio in (1, -1):
            with self.subTest(prio=prio):
                hung, second, third = self.lock("HUNG", prio=prio), self.lock("L2"), self.lock("L3")
                self.waiting(hung, second, third)
                for _ in range(6):
                    self.now += 10.0
                    self.assertFalse(second.try_acquire())
                    self.assertFalse(third.try_acquire())
                self.assertEqual([], self.passed())
                self.now += 1.0
                self.assertFalse(third.try_acquire())  # it drops the hung one, and L2 is still before it
                self.assertEqual(["L2", "L3"], self.line())
                self.assertTrue(second.try_acquire())
                self.assertFalse(third.try_acquire())
                self.assertEqual([f"passed over HUNG/{os.getpid()} in the line for the UI test lock: it has not asked for 61 s"],
                                 self.passed())
                second.release()
                third.release()

    def test_neg_a_slow_poll_under_the_limit_keeps_its_place(self):
        """Each poll comes 60 s after the last one: that is slow, not silent."""
        self.assertEqual(60.0, tp.UI_WAITER_S)
        slow, second = self.lock("SLOW"), self.lock("L2")
        self.waiting(slow, second)
        holder = self.lock("TRAIN", prio=-1)
        self.assertTrue(holder.try_acquire())
        for _ in range(5):
            self.now += 60.0
            self.assertFalse(second.try_acquire())
            self.assertFalse(slow.try_acquire())
        holder.release()
        self.assertFalse(second.try_acquire())
        self.assertEqual((["SLOW", "L2"], []), (self.line(), self.passed()))
        self.assertTrue(slow.try_acquire())
        slow.release()
        second.release()

    def test_neg_a_living_holder_with_a_long_unit_keeps_the_lock(self):
        """Four units of 50 min, 200 min in all: each start and each end is a sign of life, so the waiter never gets in."""
        self.assertEqual((3000.0, 2700.0), (tp.UI_HOLDER_S, tp.hard_cap(tp.HARD_CAP_S)))
        lock, lane, beats = self.lock("LONG"), self.lock("LANE"), []
        lock.due = lambda: False  # it gives nothing back, so only the heartbeat speaks for it

        def in_unit(name):
            start = self.now
            beats.append(json.loads(self.holder())["heartbeat"] == self.wall().isoformat(timespec="seconds"))
            for step in (1.0, 1499.0, 1500.0):
                self.now = self.now + step
                self.assertFalse(lane.try_acquire())
            self.assertEqual(3000.0, self.now - start)
        self.in_unit = in_unit
        self.execute(lock, ["u1", "u2", "u3", "u4"])
        self.assertEqual(([True] * 4, [], ""), (beats, self.passed(), self.holder()))
        self.assertTrue(lane.try_acquire())
        lane.release()

    def test_neg_the_end_of_a_unit_is_a_sign_of_life_too(self):
        """Two UI processes: u1 ends while u2 runs on, and no unit starts after it."""
        lock, lane, seen = self.lock("LONG"), self.lock("LANE"), []
        both, ended = threading.Barrier(2), threading.Event()
        beat = lock.beat

        def spy():
            beat()
            if self.now > self.FIRST:
                ended.set()
        lock.beat = spy

        def in_unit(name):
            both.wait(10)
            if name == "u1":
                self.now += 2000.0
                return
            self.assertTrue(ended.wait(10))
            self.now += 2000.0
            seen.append(lane.try_acquire())
        self.in_unit = in_unit
        self.execute(lock, ["u1", "u2"], ui_workers=2, workers=0)
        self.assertEqual(([False], []), (seen, self.passed()))
        lane.release()

    def test_neg_the_start_of_a_unit_is_a_sign_of_life_too(self):
        """The time between two units does not count against the one that starts after it."""
        lock, lane, seen = self.lock("LONG"), self.lock("LANE"), []

        def due():
            self.now += 2000.0
            return False
        lock.due = due

        def in_unit(name):
            if name == "u2":
                self.now += 2000.0
                seen.append(lane.try_acquire())
        self.in_unit = in_unit
        self.execute(lock, ["u1", "u2"], workers=0)
        self.assertEqual(([False], []), (seen, self.passed()))
        lane.release()

    def test_neg_an_entry_of_older_code_is_judged_as_before(self):
        """No time, or none that can be read: its process alone is asked. So is a holder whose heartbeat, as in older
        code, was written once and is never renewed."""
        for polled in (None, 7, True, float("nan"), float("inf"), -1, [], {}, "", "soon", "NaN", "2026-13-01T00:00:00+00:00"):
            with self.subTest(polled=polled):
                old, lane = self.lock("OLD"), self.lock("LANE")
                self.waiting(old)
                self.rewrite("ui-queue.json", polled=polled)
                self.now += 9000.0
                self.assertFalse(lane.try_acquire())
                self.assertEqual(["OLD", "LANE"], self.line())
                self.rewrite("ui-queue.json", pid=999991)
                self.assertTrue(lane.try_acquire())
                lane.release()
        for fields in ({"beats": None}, {"beats": 1}, {"beats": "yes"}, {"heartbeat": None}, {"heartbeat": 7},
                       {"heartbeat": float("nan")}, {"heartbeat": ["x"]}, {"heartbeat": "soon"}):
            with self.subTest(fields=fields):
                old, lane = self.lock("OLD"), self.lock("LANE")
                self.assertTrue(old.try_acquire())
                self.rewrite("ui.json", **fields)
                self.now += 9000.0
                self.assertFalse(lane.try_acquire())
                self.rewrite("ui.json", pid=999991)
                self.assertTrue(lane.try_acquire())
                lane.release()
        self.assertEqual([], self.passed())

    def test_neg_a_time_of_a_clock_that_was_set_back_blocks_nobody(self):
        """A time a little ahead is a clock that differs; one far ahead would count as fresh for ever. Without a zone it is UTC."""
        for ahead, waits in ((60.0, True), (61.0, False), (-60.0, True), (-61.0, False)):
            for zone in (timezone.utc, None):
                with self.subTest(ahead=ahead, zone=zone):
                    hung, lane = self.lock("HUNG"), self.lock("LANE")
                    self.waiting(hung)
                    self.rewrite("ui-queue.json", polled=self.wall(-ahead).replace(tzinfo=zone).isoformat())
                    self.assertEqual(not waits, lane.try_acquire())
                    hung.release()
                    lane.release()

    def test_neg_a_holder_does_not_give_way_to_a_waiter_that_hangs(self):
        lock, hung = self.lock("LONG"), self.lock("HUNG", prio=-1)
        self.assertTrue(lock.try_acquire())
        self.assertFalse(hung.try_acquire())
        self.now += 60.0
        self.assertTrue(lock.due())
        self.now += 1.0
        self.assertFalse(lock.due())
        lock.release()

    def test_neg_a_run_that_waits_beside_its_own_long_unit_keeps_its_place(self):
        """WHAT 2: its plain unit runs for 30 min in the other process. The idle UI process asks all the time, so the lane
        that came later stays behind it."""
        first, lane, other = self.lock("FIRST"), self.lock("LANE"), self.lock("OTHER")
        self.assertTrue(other.try_acquire())
        taken, done = threading.Event(), threading.Event()

        def wait():  # between two polls of FIRST, while p1 runs: 30 s by the clock
            if done.is_set():
                return
            self.now += 30.0
            self.assertFalse(lane.try_acquire())
            self.assertEqual(["FIRST", "LANE"], self.line())
            if self.now >= self.FIRST + 1800.0:
                other.release()
                done.set()
        first.wait = wait

        def in_unit(name):
            if name == "p1":
                taken.set()
                self.assertTrue(done.wait(30))
        self.in_unit = in_unit
        # the UI process starts once the other one has p1, else it might take p1 itself and ask for nothing
        self.patch("worker_env", lambda index, bases: {"late": taken.wait(10)} if index == 1 else {})
        self.execute(first, ["u1"], plain=["p1"])
        self.assertEqual(({"p1", "u1"}, []), (set(self.started), self.passed()))
        self.assertTrue(lane.try_acquire())
        lane.release()

    def test_neg_a_run_that_was_passed_over_asks_again_before_its_next_unit(self):
        """It hung in u1, LANE took the lock, and then it goes on: u2 waits for LANE, whose record stays as it is."""
        lock, lane, records = self.lock("HUNG"), self.lock("LANE"), []

        def in_unit(name):
            if name == "u1":
                self.now += 3001.0
                self.assertTrue(lane.try_acquire())
            records.append((name, lock.held, lane.held))

        def wait():
            records.append(("wait", lock.held, self.holder() == lane.record))
            lane.release()
        self.in_unit, lock.wait = in_unit, wait
        self.execute(lock, ["u1", "u2"])
        self.assertEqual([("u1", True, True), ("wait", False, True), ("u2", True, False)], records)
        self.assertEqual(("", False), (self.holder(), lock.held))

    def test_neg_a_renewed_heartbeat_never_shows_the_lock_as_free(self):
        """Who reads ui.json without the byte lock (the board) must not find it empty between two units."""
        lock, seen, write = self.lock("LONG"), [], os.write
        self.assertTrue(lock.try_acquire())
        self.now += 5.0
        with mock.patch.object(os, "write", lambda fd, data: (seen.append(os.fstat(fd).st_size), write(fd, data))[1]):
            lock.beat()
        self.assertEqual(([len(lock.record)], lock.record), (seen, self.holder()))
        self.assertEqual(self.wall().isoformat(timespec="seconds"), json.loads(lock.record)["heartbeat"])
        lock.release()
        self.assertEqual("", self.holder())

    def test_neg_a_beat_without_the_lock_writes_nothing(self):
        lock, lane = self.lock("A"), self.lock("B")
        lock.beat()
        self.assertEqual([], list(self.dir.iterdir()))
        self.assertTrue(lane.try_acquire())
        lock.beat()
        self.assertEqual((lane.record, False, 0.0), (self.holder(), lock.held, lock.held_for))
        self.now += 3001.0
        self.assertTrue(lock.try_acquire())
        lane.beat()  # it held the lock and was passed over: the record is another's now
        self.assertEqual((lock.record, False), (self.holder(), lane.held))
        lock.release()

    def test_a_waiter_that_comes_back_joins_at_the_end(self):
        """At the end of its class: behind the lanes, before a run of a lower one. Dropped by another, or still in the line."""
        for dropped in (True, False):
            with self.subTest(dropped=dropped):
                back, second, last = self.lock("BACK"), self.lock("L2"), self.lock("LAST", prio=2)
                self.waiting(back, second, last)
                self.now += 61.0
                self.rewrite_all_but("BACK")
                if dropped:
                    self.assertFalse(last.try_acquire())
                    self.assertEqual(["L2", "LAST"], self.line())
                self.assertFalse(back.try_acquire())
                self.assertEqual(["L2", "LAST", "BACK"], self.line())
                self.assertTrue(second.try_acquire())
                second.release()
                self.assertFalse(last.try_acquire())
                self.assertTrue(back.try_acquire())
                back.release()
                last.release()

    def rewrite_all_but(self, lane):
        """The others asked just now."""
        path = self.dir / "ui-queue.json"
        line = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps([e if e["lane"] == lane else {**e, "polled": self.wall().isoformat()} for e in line]),
                        encoding="utf-8")

    def test_a_holder_that_hangs_loses_the_lock_after_the_cap(self):
        """50 min after its last sign of life, and not a second before. Its process is not touched."""
        hung, lane, other = self.lock("HUNG"), self.lock("LANE"), self.lock("OTHER")
        self.assertTrue(hung.try_acquire())
        for _ in range(50):
            self.now += 60.0
            self.assertFalse(lane.try_acquire())
        self.assertEqual([], self.passed())
        self.now += 1.0
        with mock.patch.object(os, "kill", side_effect=AssertionError("killed")):
            self.assertTrue(lane.try_acquire())
        self.assertFalse(other.try_acquire())
        self.assertEqual([f"passed over HUNG/{os.getpid()}, which holds the UI test lock: no UI unit of it started or ended for 3001 s"],
                         self.passed())
        hung.release()  # it wakes up and ends: the lock of LANE stays
        self.assertEqual(lane.record, self.holder())
        lane.release()
        other.release()


class HiddenProgramsTest(unittest.TestCase):
    """CIPROG1: a unit sees PATH as CI has it: without codex and claude."""

    PATHEXT = ".COM;.EXE;.BAT;.CMD"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bases = []
        self.addCleanup(lambda: [shutil.rmtree(base, ignore_errors=True) for base in self.bases])
        switch = mock.patch.object(tp, "WITH_PROGRAMS", False)
        switch.start()
        self.addCleanup(switch.stop)

    def folder(self, name, *files):
        folder = self.root / name
        folder.mkdir()
        for file in files:
            (folder / file).write_text("exit 3\n", encoding="utf-8")
            (folder / file).chmod(0o755)
        return str(folder)

    def on_path(self, *entries):
        return mock.patch.dict(os.environ, {"PATH": os.pathsep.join(entries), "PATHEXT": self.PATHEXT})

    def unit_path(self, *entries):
        with self.on_path(*entries):
            return tp.worker_env(0, self.bases)["PATH"].split(os.pathsep)

    def run_main(self, *argv):
        """main() up to the units: (what it printed, the PATH of two units and of the rule D rerun)."""
        class Stop(Exception):
            pass
        paths, stream = [], io.TextIOWrapper(io.BytesIO(), encoding="utf-8")

        def execute(*_args, **_kwargs):
            paths.extend(tp.worker_env(index, self.bases)["PATH"].split(os.pathsep) for index in (0, 1, 99))
            raise Stop
        discovery = {"tests": {"test_g": ["tests.test_g.X.test_a"]}, "serial": [], "errors": []}
        unit = mock.Mock(ids=["tests.test_g.X.test_a"], ui=False)
        with (mock.patch.object(tp, "discover", lambda selected: ["test_g"]),
              mock.patch.object(tp, "ui_modules", lambda found: set()),
              mock.patch.object(tp, "discover_tests", lambda python, found, serial: discovery),
              mock.patch.object(tp, "discovered_ids", lambda found: tp.collections.Counter(unit.ids)),
              mock.patch.object(tp, "load_durations", lambda path=None, key="classes": {}),
              mock.patch.object(tp, "build_units", lambda *a: [unit]),
              mock.patch.object(tp, "missing_records_message", lambda units: ""),
              mock.patch.object(tp, "pool_for", lambda *a: (None, 0, 1)),
              mock.patch.object(tp, "ui_lock_for", lambda *a: None),
              mock.patch.object(tp, "log_waits", lambda *a: None),
              mock.patch.object(tp, "execute", execute),
              contextlib.redirect_stdout(stream), self.assertRaises(Stop)):
            tp.main([*argv, "test_g"])
        stream.flush()
        return stream.buffer.getvalue().decode("utf-8"), paths

    def test_neg_a_unit_does_not_see_codex_or_claude(self):
        for number, file in enumerate(("codex", "claude", "codex.cmd", "claude.exe", "codex.bat", "claude.com")):
            if os.name != "nt" and "." in file:
                continue  # an ending is part of the search on Windows only
            with self.subTest(file):
                folder, other = self.folder(f"p{number}", file), self.folder(f"o{number}", "tool")
                with self.on_path(other, folder):
                    env = tp.worker_env(0, self.bases)
                found = subprocess.run(
                    [sys.executable, "-c", "import shutil; print(shutil.which('codex'), shutil.which('claude'))"],
                    env=env, capture_output=True, text=True, timeout=120)
                self.assertEqual("None None", found.stdout.strip(), found.stderr)
                self.assertEqual([other], env["PATH"].split(os.pathsep))

    def test_neg_odd_path_entries(self):
        """A quoted entry, a doubled one and one with a slash at its end go; empty, missing and look-alikes stay."""
        folder = self.folder("with space", "claude")
        like = self.folder("like", "codex.txt", "claude-notes", "mycodex")
        (Path(self.folder("sub")) / "codex").mkdir()  # a folder of that name is no program
        keep = ["", str(self.root / "missing"), like, str(self.root / "sub"), ""]
        self.assertEqual(keep, self.unit_path(f'"{folder}"', *keep[:2], folder, folder + os.sep, *keep[2:], folder))

    def test_neg_an_empty_entry_is_not_the_current_directory(self):
        here = self.folder("here", "codex")
        with contextlib.chdir(here):
            self.assertEqual(["", ""], self.unit_path("", ""))

    def test_neg_pathext_missing_or_with_empty_parts(self):
        gone, both = self.folder("gone", "codex.cmd"), self.folder("both", "claude", "git")
        with self.on_path(gone, both):
            del os.environ["PATHEXT"]
            self.assertEqual(both, tp.worker_env(0, self.bases)["PATH"])
        self.assertEqual((both, [], {both: ["git"]}), tp.hide_programs(both, ";.EXE; ;"))

    def test_neg_a_directory_that_also_holds_git_or_python_stays_and_is_named(self):
        for needed in ("git", "python", "python3", "py", "node"):
            with self.subTest(needed):
                both = self.folder(f"both-{needed}", "codex", needed)
                gone = self.folder(f"gone-{needed}", "claude")
                with self.on_path(both, gone):
                    text, paths = self.run_main()
                self.assertEqual([[both]] * 3, paths)
                lines = [line for line in text.splitlines() if "codex or claude" in line]
                self.assertEqual([f"PATH directories with codex or claude: taken out: {gone}; "
                                  f"stays, it also holds {needed}: {both}"], lines)

    def test_neg_the_programs_are_never_started(self):
        folder = self.folder("p", "codex", "claude", "codex.cmd")
        refuse = mock.Mock(side_effect=AssertionError("a program was started"))
        with (self.on_path(folder), mock.patch.object(subprocess, "Popen", refuse), mock.patch.object(os, "system", refuse),
              mock.patch.object(os, "startfile", refuse, create=True)):
            text, paths = self.run_main()
        self.assertIn(folder, text)
        self.assertEqual([[""]] * 3, paths)
        refuse.assert_not_called()

    def test_the_other_path_entries_keep_their_order(self):
        z, a, m = (self.folder(name, "tool") for name in "zam")
        gone = [self.folder("p1", "codex"), self.folder("p2", "claude")]
        self.assertEqual([z, a, z, m], self.unit_path(z, gone[0], a, z, gone[1], m))
        with self.on_path(z, gone[0], a, gone[1], gone[0]):
            text, _paths = self.run_main()
        self.assertEqual(1, text.count(gone[0]), text)
        self.assertIn(f"taken out: {gone[0]}, {gone[1]}\n", text.replace("\r\n", "\n"))

    def test_the_switch_keeps_them(self):
        entries = [self.folder("p", "codex"), self.folder("o", "tool")]
        with self.on_path(*entries):
            text, paths = self.run_main("--with-programs")
            self.assertEqual([entries] * 3, paths)
            self.assertNotIn("codex", text)
            _text, paths = self.run_main()  # the switch does not stay on for the next call
        self.assertEqual([entries[1:]] * 3, paths)

    def test_nothing_changes_without_the_programs(self):
        entries = [self.folder("b", "git"), "", self.folder("a", "tool"), str(self.root / "missing"), '"quoted"']
        with self.on_path(*entries):
            text, paths = self.run_main()
        self.assertEqual([entries] * 3, paths)
        self.assertNotIn("PATH", text)
        with self.on_path():
            del os.environ["PATH"]
            self.assertNotIn("PATH", tp.worker_env(0, self.bases))


if __name__ == "__main__":
    unittest.main()
