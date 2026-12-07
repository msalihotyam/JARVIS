"""PANOBOARD1: scripts/conveyor_board.py against a fake build/conveyor tree in a temp dir.

Never reads the real build/, data/ or the user's .claude folder; the clock is always fixed.
"""
import ast
import builtins
import copy
import datetime as dt
import hashlib
import importlib.util
import io
import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from tests import adversarial
from tests.adversarial import HOSTILE_JSON

_SPEC = importlib.util.spec_from_file_location(
    "conveyor_board", Path(__file__).resolve().parents[1] / "scripts" / "conveyor_board.py")
board_mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(board_mod)

NOW_ISO = "2026-12-03T12:00:00+03:00"
NOW = board_mod.parse_time(NOW_ISO)
DIRTY = ("fix C:\\Users\\someone\\notes\\plan.txt via https://example.com/x?y=1 "
         "sk-ant-abcdefghijklmnopqrstuvwxyz0123456789ABCDEF /home/someone/.ssh/id_rsa "
         "ref Zq9xY8wV7uT6sR5qP4oN3mL2kJ1iH0gF9eD8")
LEAKS = ("C:\\Users", "someone", "example.com", "sk-ant", "/home/", "id_rsa", "abcdefghijklmnop",
         "Zq9xY8wV7uT6sR5qP4oN3mL2kJ1iH0gF9eD8")
SETTINGS = ("pager.json", "push.settings.json", "lanes.settings.json")
EVENTS = [
    {"event": "dispatch", "lane": "RUN1", "model": "opus", "effort": "high", "ts": "2026-12-03T11:00:00"},
    "this line is not json {",
    {"event": "finish", "lane": "DONE1", "status": "PASS", "ts": "2026-12-03T09:00:00"},
    {"event": "error", "message": DIRTY, "ts": "2026-12-03T11:30:00"},
    {"event": "pace", "usage_pct": 38, "ts": "2026-12-03T08:00:00"},
]


def make_tree(root):
    """A small but full fake build/conveyor tree under root."""
    conv = Path(root, "build", "conveyor")
    conv.mkdir(parents=True)
    Path(root, "build", "reports").mkdir()
    Path(root, "build", "pano").mkdir()  # so a sample write would land, and the no-write tests can see it
    put =lambda name, obj: (conv / name).write_text(json.dumps(obj), encoding="utf-8")  # noqa: E731
    put("status.json", {"updated_at": "2026-12-03T11:59:00", "paused": False, "usage_pct": 40, "last_error": DIRTY,
                        "pace": {"max_lanes": 3}, "memory": {"free_gb": 8.5, "commit_pct": 60},
                        "attention": [{"id": "ATT1", "reason": "blocked", "since": "2026-12-03T10:00:00"}]})
    put("lanes.json", {"RUN1": {"started_at": "2026-12-03T11:00:00", "model": "opus", "effort": "high",
                                "files": ["scripts/a.py"]},
                       "DONE1": {"finished": True, "finished_ts": "2026-12-03T09:00:00", "status": "PASS"}})
    put("backlog.json", {"slices": [
        {"id": "RUN1", "title": "run one", "tier": "T1"},
        {"id": "Q1", "title": DIRTY, "approved": True, "model": "sonnet", "effort": "low", "tier": "T1",
         "files": ["scripts/b.py"]},
        {"id": "Q2", "title": "q two", "approved": True, "depends_on": ["Q1"]},
        {"id": "INT9", "title": "int nine", "approved": True, "depends_on": ["RUN1", "DONE1"]},
    ]})
    put("pace.json", {"min_lanes": 1, "max_commit_pct": 85, "min_free_mem_gb": 4, "test_pool_tokens": 6,
                      "mode": "paced", "days": 7, "window_start": "2026-11-27T22:00:00"})
    for name in SETTINGS:
        put(name, {"token": "must-never-be-read"})
    lines = [e if isinstance(e, str) else json.dumps(e) for e in EVENTS]
    (conv / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    Path(root, "build", "reports", "DONE1.md").write_text("STATUS: PASS\n", encoding="utf-8")
    return conv


def snapshot(root):
    return {p: p.read_bytes() for p in Path(root).rglob("*") if p.is_file()}


class _Frozen(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


FROZEN_DT = types.SimpleNamespace(**{**vars(dt), "datetime": _Frozen})


class TreeCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.conv = make_tree(self.root)
        home = Path(self.root, "home")
        home.mkdir()
        env = mock.patch.dict(os.environ, {"USERPROFILE": str(home), "HOME": str(home)})
        env.start()
        self.addCleanup(env.stop)

    def run_main(self, argv):
        out, err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8"), io.StringIO()
        with mock.patch.object(board_mod.sys, "stdout", out), mock.patch.object(board_mod.sys, "stderr", err):
            code = board_mod.main(argv)
            out.flush()
        return code, out.buffer.getvalue().decode("utf-8"), err.getvalue()

    def cli_board(self, *extra):
        code, out, err = self.run_main([self.root, "--now", NOW_ISO, *extra])
        self.assertEqual(code, 0, err)
        return json.loads(out)


NONE = type(None)
STR_N, NUM_N, INT_N = (str, NONE), (int, float, NONE), (int, NONE)
# CONVBOARDMAP1 section 4: fields present on every write, with the types its field table documents.
SECTION4 = {
    "conveyor": {"alive": (bool,), "paused": (bool,), "error": STR_N, "band": (str,), "lanes_max": INT_N,
                 "lanes_min": INT_N, "seen": STR_N},
    "usage": {"pct": NUM_N, "measured_at": STR_N, "measured_by": STR_N, "plan_pct": NUM_N, "reset_at": (str,),
              "hours_to_reset": NUM_N, "rate_pct_per_h": NUM_N, "projected_pct_at_reset": NUM_N},
    "memory": {"free_gb": NUM_N, "commit_pct": NUM_N, "hold": (bool,), "limit_commit_pct": NUM_N,
               "min_free_gb": NUM_N, "seen": STR_N},
    "tests": {"pool_used": INT_N, "pool_total": INT_N, "ui_lock": STR_N},
    "today": {"finished": (int,), "passed": (int,)},
}
SECTION4_ITEMS = {
    "lanes": {"id": (str,), "title": (str,), "model": STR_N, "effort": STR_N, "tier": STR_N, "wave": STR_N,
              "started": (str,), "activity": (str,)},
    "queue": {"id": (str,), "title": (str,), "model": STR_N, "effort": STR_N, "tier": STR_N, "state": STR_N,
              "wait_on": (list,), "conflict": STR_N, "why": (str,)},
    "attention": {"id": (str,), "reason": (str,), "since": STR_N},
    "events": {"time": (str,), "lane": STR_N, "kind": (str,), "status": STR_N},
}
TOP_KEYS = ("v", "updated", "conveyor", "usage", "memory", "tests", "lanes", "queue", "waves", "attention",
            "events", "today")


class BuildTests(TreeCase):
    def board(self):
        return board_mod.build(self.root, NOW, write_samples=False)

    def assert_typed(self, obj, field, kinds, where):
        self.assertIn(field, obj, where)
        v = obj[field]
        self.assertIsInstance(v, kinds, f"{where}.{field}={v!r}")
        if bool not in kinds:
            self.assertNotIsInstance(v, bool, f"{where}.{field}")

    def test_build_output_passes_check(self):
        self.assertEqual(board_mod.check(self.board()), [])

    def test_cli_board_passes_check_and_has_jarvis(self):
        board = self.cli_board()
        self.assertEqual(board_mod.check(board), [])
        self.assertIsInstance(board["jarvis"]["open_ok"], bool)

    def test_top_keys_and_section4_types(self):
        board = self.board()
        for k in TOP_KEYS:
            self.assertIn(k, board)
        self.assertEqual(board["v"], board_mod.SCHEMA_VERSION)
        self.assert_typed(board, "updated", (str,), "board")
        for key, spec in SECTION4.items():
            for field, kinds in spec.items():
                with self.subTest(key=key, field=field):
                    self.assert_typed(board[key], field, kinds, key)
        for key, spec in SECTION4_ITEMS.items():
            self.assertTrue(board[key], f"{key} is empty in the fake tree")
            for i, item in enumerate(board[key]):
                for field, kinds in spec.items():
                    with self.subTest(key=key, i=i, field=field):
                        self.assert_typed(item, field, kinds, f"{key}[{i}]")
        self.assertTrue(board["updated"].endswith("+03:00"))
        for lane in board["lanes"]:
            self.assertIn(lane["activity"], board_mod.ACTIVITIES)
        for q in board["queue"]:
            self.assertIn(q["state"], (None, "ready", "waiting"))
            self.assertLessEqual(len(q["wait_on"]), 3)
        for e in board["events"]:
            self.assertIn(e["kind"], board_mod.KIND.values())
        reset = board_mod.parse_time(board["usage"]["reset_at"])
        self.assertEqual((reset.weekday(), reset.hour), (board_mod.RESET_WEEKDAY, board_mod.RESET_HOUR))

    def test_free_text_is_cleaned(self):
        board = self.board()
        text = board_mod.dumps(board)
        for leak in LEAKS:
            self.assertNotIn(leak, text)
        q1 = next(q for q in board["queue"] if q["id"] == "Q1")
        self.assertNotEqual(q1["title"], DIRTY)
        self.assertIn("…", q1["title"])
        self.assertIsNotNone(board["conveyor"]["error"])

    def test_clean_direct(self):
        self.assertEqual(board_mod.clean("see https://x.test/a now", 60), "see … now")
        self.assertIn("[gizli]", board_mod.clean("password=hunter2", 60))
        self.assertNotIn("C:\\", board_mod.clean("at C:\\Users\\a\\b.txt", 60))


class CliTests(TreeCase):
    def test_check_on_broken_files_exits_1(self):
        bad_json = Path(self.root, "bad.json")
        bad_json.write_text("{not json", encoding="utf-8")
        bad_shape = Path(self.root, "shape.json")
        bad_shape.write_text(json.dumps({"updated": "yesterday", "lanes": "x"}), encoding="utf-8")
        for path in (bad_json, bad_shape, Path(self.root, "missing.json")):
            with self.subTest(path=path.name):
                code, out, err = self.run_main(["--check", str(path)])
                self.assertEqual(code, 1)
                self.assertIn("BOARD CHECK FAILED", err)
                self.assertEqual(out, "")

    def test_check_on_good_file_exits_0(self):
        good = Path(self.root, "good.json")
        good.write_text(json.dumps(self.cli_board()), encoding="utf-8")
        code, _, err = self.run_main(["--check", str(good)])
        self.assertEqual(code, 0, err)

    def test_now_writes_nothing(self):
        before = snapshot(self.root)
        self.cli_board()
        self.assertEqual(snapshot(self.root), before)

    def test_no_samples_writes_nothing(self):
        before = snapshot(self.root)
        with mock.patch.object(board_mod, "dt", FROZEN_DT):
            code, out, err = self.run_main([self.root, "--no-samples"])
        self.assertEqual(code, 0, err)
        self.assertEqual(board_mod.check(json.loads(out)), [])
        self.assertEqual(snapshot(self.root), before)

    def test_without_flags_a_sample_is_written(self):
        # control: proves the two tests above would see a write
        with mock.patch.object(board_mod, "dt", FROZEN_DT):
            code, _, err = self.run_main([self.root])
        self.assertEqual(code, 0, err)
        self.assertTrue(Path(self.root, "build", "pano", "usage_samples.jsonl").is_file())


class NegativeTests(TreeCase):
    def write_events(self, lines):
        (self.conv / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_lanes_json_is_a_directory(self):
        lanes = self.conv / "lanes.json"
        lanes.unlink()
        lanes.mkdir()
        board = board_mod.build(self.root, NOW, write_samples=False)
        self.assertEqual(board_mod.check(board), [])
        self.assertEqual(board_mod.check(self.cli_board()), [])

    def test_non_json_event_line_is_skipped(self):
        with_bad = board_mod.build(self.root, NOW, write_samples=False)["events"]
        self.write_events([json.dumps(e) for e in EVENTS if not isinstance(e, str)])
        without_bad = board_mod.build(self.root, NOW, write_samples=False)["events"]
        self.assertTrue(without_bad)
        self.assertEqual(with_bad, without_bad)

    def test_hostile_event_lines(self):
        good = json.dumps(EVENTS[0])

        def one(line):
            self.write_events([line, good])
            board = board_mod.build(self.root, NOW, write_samples=False)
            self.assertEqual(board_mod.check(board), [])
            self.assertTrue(any(e["lane"] == "RUN1" for e in board["events"]))

        adversarial.each(self, HOSTILE_JSON + (adversarial.deep_json(),), one)

    def test_board_without_updated_fails_check(self):
        board = self.cli_board()
        del board["updated"]
        errors = board_mod.check(board)
        self.assertTrue(errors)
        self.assertTrue(any("updated" in e for e in errors), errors)
        path = Path(self.root, "no_updated.json")
        path.write_text(json.dumps(board), encoding="utf-8")
        code, _, err = self.run_main(["--check", str(path)])
        self.assertEqual(code, 1)
        self.assertIn("updated", err)

    def test_settings_files_are_never_opened(self):
        seen = []
        real_open, real_os_open = builtins.open, os.open

        def spy(real):
            def wrapped(file, *a, **k):
                if isinstance(file, (str, bytes, os.PathLike)):
                    seen.append(os.path.basename(os.fsdecode(file)))
                return real(file, *a, **k)
            return wrapped

        with mock.patch.object(builtins, "open", spy(real_open)), mock.patch.object(io, "open", spy(real_open)), \
                mock.patch.object(os, "open", spy(real_os_open)), mock.patch.object(board_mod, "dt", FROZEN_DT):
            self.cli_board()
            code, _, err = self.run_main([self.root])
        self.assertEqual(code, 0, err)
        self.assertIn("status.json", seen)  # the spy does see the module's reads
        for name in SETTINGS:
            self.assertNotIn(name, seen)


class AdversarialTests(TreeCase):
    """PANOBOARD1-PSFIX: hostile file content never raises and never yields a board check() rejects."""

    def put(self, name, obj):
        (self.conv / name).write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")

    def assert_board_ok(self):
        board = board_mod.build(self.root, NOW, write_samples=False)
        self.assertEqual(board_mod.check(board), [])
        board_mod.dumps(board).encode("utf-8")  # a lone surrogate would raise here
        self.assertEqual(board_mod.check(self.cli_board()), [])
        return board

    def test_deep_json_in_any_state_file(self):
        def one(name):
            make = self.conv / name
            keep = make.read_text(encoding="utf-8")
            self.put(name, adversarial.deep_json())
            try:
                self.assert_board_ok()
            finally:
                make.write_text(keep, encoding="utf-8")
        adversarial.each(self, ("status.json", "lanes.json", "backlog.json", "pace.json"), one)

    def test_lone_surrogates_in_last_error_and_finish_status(self):
        status = json.loads((self.conv / "status.json").read_text(encoding="utf-8"))
        self.put("status.json", {**status, "last_error": "boom \ud800 here"})
        self.put("events.jsonl", json.dumps({"event": "finish", "lane": "DONE1", "status": "PASS\udfff",
                                             "ts": "2026-12-03T09:00:00"}) + "\n")
        board = self.assert_board_ok()
        self.assertNotIn("\ud800", board_mod.dumps(board))

    def test_out_of_range_times(self):
        status = json.loads((self.conv / "status.json").read_text(encoding="utf-8"))
        self.put("status.json", {**status, "updated_at": "9999-12-31T23:59:59Z"})
        self.put("events.jsonl", json.dumps({"event": "finish", "lane": "DONE1", "status": "PASS",
                                             "ts": "0001-01-01T00:00:00+14:00"}) + "\n")
        self.assert_board_ok()
        self.assertIsNone(board_mod.parse_time("0001-01-01T00:00:00+14:00"))

    def test_huge_pace_numbers(self):
        def one(text):
            self.put("pace.json", '{"days": %s, "max_commit_pct": %s, "min_lanes": 1}' % (text, text))
            self.assert_board_ok()
        adversarial.each(self, ("1" + "0" * 400, "-1" + "0" * 400, "1e400"), one)

    def test_unhashable_status_on_finished_lane(self):
        def one(status):
            self.put("lanes.json", {"DONE1": {"finished": True, "finished_ts": "2026-12-03T09:00:00",
                                              "status": status}})
            board = self.assert_board_ok()
            self.assertEqual(board["today"], {"finished": 1, "passed": 0})
        adversarial.each(self, (["PASS"], {"PASS": 1}, 5, None), one)

    def test_ids_check_would_reject_are_cleaned_at_intake(self):
        bad = ("A" * 32, "B" * 40, "NTFY1", "my-password-lane", "x_api_key_y")
        self.put("lanes.json", {i: {"started_at": "2026-12-03T11:00:00"} for i in bad})
        self.put("backlog.json", {"slices": [{"id": i, "title": "t", "approved": True} for i in bad]})
        text = board_mod.dumps(self.assert_board_ok())
        for i in bad:
            self.assertNotIn(i, text)

    def test_negative_transcript_tokens_are_clamped(self):
        live = Path(self.root, "home", ".claude", "projects", "c--dev-jarvis-x")
        live.mkdir(parents=True)
        lines = [{"type": "user", "sessionId": "s1", "message": {"content": "@jarvis lane=RUN1 go"}},
                 {"type": "assistant", "sessionId": "s1",
                  "message": {"id": "m1", "usage": {"input_tokens": -5, "output_tokens": -10 ** 6}}}]
        (live / "t.jsonl").write_text("\n".join(map(json.dumps, lines)) + "\n" + adversarial.deep_json() + "\n",
                                      encoding="utf-8")
        os.utime(live / "t.jsonl", (NOW.timestamp(), NOW.timestamp()))  # frozen clock: mtime pinned to NOW
        board = board_mod.build(self.root, NOW, write_samples=False)
        board_mod.lane_live(board, NOW)
        run1 = next(lane for lane in board["lanes"] if lane["id"] == "RUN1")
        self.assertEqual(run1["tokens"], {"out": 0, "total": 0, "tools": 0})
        self.assertEqual(board_mod.check(board), [])

    def test_report_ids_with_colon_or_non_str_are_refused(self):
        with mock.patch.object(builtins, "open", side_effect=AssertionError("opened")):
            for sid in ("D:x", "C:DONE1", "a:b", 5, None, ["DONE1"]):
                self.assertIsNone(board_mod.report_status(self.root, sid), sid)
        self.assertEqual(board_mod.report_status(self.root, "DONE1"), "PASS")  # positive control

    def test_main_backstop_is_a_typed_refusal(self):
        with mock.patch.object(board_mod, "build", side_effect=RecursionError("deep")):
            code, out, err = self.run_main([self.root, "--now", NOW_ISO])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("BOARD BUILD FAILED (nothing printed): RecursionError", err)
        self.assertNotIn("Traceback", err)

    def test_check_refuses_a_deep_board_file(self):
        path = Path(self.root, "deep.json")
        path.write_text(adversarial.deep_json(), encoding="utf-8")
        code, out, err = self.run_main(["--check", str(path)])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("BOARD CHECK FAILED", err)


REPO = Path(__file__).resolve().parents[1]
REAL_HOME = os.path.expanduser("~")  # read at import, before any test patches USERPROFILE/HOME
_PATH_FNS = {os: ("open", "listdir", "scandir", "walk", "stat", "lstat", "access", "replace", "rename", "remove",
                  "unlink", "mkdir", "makedirs"),
             os.path: ("exists", "isdir", "isfile", "getmtime"), builtins: ("open",), io: ("open",)}
_WRITE_FNS = {"replace", "rename", "remove", "unlink", "mkdir", "makedirs"}
_OS_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def outside(paths, root):
    """Paths that do not resolve under root (normalised, so '..', case and sibling prefixes cannot pass)."""
    base = os.path.normcase(os.path.abspath(root))
    return [p for p in paths if os.path.normcase(os.path.abspath(p)) != base
            and not os.path.normcase(os.path.abspath(p)).startswith(base + os.sep)]


def non_stdlib_imports(src):
    """Every import in src (any depth, any form) that is not a stdlib module."""
    import ast
    import sys
    bad = []
    for n in ast.walk(ast.parse(src, feature_version=(3, 11))):
        if isinstance(n, ast.Import):
            names = [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom):
            names = ["." * n.level + (n.module or "")]
        elif isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) in (
                "__import__", "import_module"):
            names = ["<dynamic import>"]
        else:
            continue
        bad += [m for m in names if m.split(".")[0] not in sys.stdlib_module_names]
    return bad


class ContainmentTests(TreeCase):
    """Acceptance 3: never reads real %USERPROFILE%\\.claude, real build/ or data/; never writes outside the temp dir."""

    def spy_run(self, argv):
        touched, written = [], []

        def spy(name, real):
            def wrapped(*a, **k):
                p = a[0] if a else None
                if isinstance(p, (str, bytes, os.PathLike)):
                    p = os.fsdecode(p)
                    touched.append(p)
                    mode = a[1] if len(a) > 1 else k.get("mode", k.get("flags", "r"))
                    if (name in _WRITE_FNS or (isinstance(mode, str) and set(mode) & set("wax+"))
                            or (isinstance(mode, int) and name == "open" and mode & _OS_WRITE_FLAGS)):
                        written.append(p)
                    if name in ("replace", "rename") and len(a) > 1:
                        written.append(os.fsdecode(a[1]))
                return real(*a, **k)
            return wrapped

        patches = [mock.patch.object(owner, fn, spy(fn, getattr(owner, fn)))
                   for owner, fns in _PATH_FNS.items() for fn in fns]
        patches.append(mock.patch.object(board_mod, "dt", FROZEN_DT))
        for p in patches:
            p.start()
        try:
            code, _, err = self.run_main(argv)
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(code, 0, err)
        return touched, written

    def test_reads_and_writes_stay_in_temp_dir(self):
        live = Path(self.root, "home", ".claude", "projects", "c--dev-jarvis-x")
        live.mkdir(parents=True)
        (live / "t.jsonl").write_text("{}\n", encoding="utf-8")
        for argv in ([self.root], [self.root, "--now", NOW_ISO], [self.root, "--no-samples"]):
            touched, written = self.spy_run(argv)
            self.assertIn(str(self.conv / "status.json"), touched)  # the spy sees the module's reads
            if "--now" not in argv:  # main() skips the transcript scan under --now
                self.assertTrue([p for p in touched if str(live) in p], "transcript scan not seen")
            self.assertEqual(outside(touched, self.root), [], argv)
            self.assertEqual(outside(written, os.path.join(self.root, "build", "pano")), [], argv)
            for real in (os.path.join(REAL_HOME, ".claude"), REPO / "build", REPO / "data"):
                self.assertEqual([p for p in touched if not outside([p], real)], [], (argv, str(real)))
            if len(argv) == 1:
                self.assertTrue(written, "the sample write was not seen")  # positive control for the write spy
            else:
                self.assertEqual(written, [], argv)

    def test_outside_catches_escapes(self):
        root = os.path.join(self.root, "build", "pano")
        self.assertEqual(outside([root, os.path.join(root, "usage_samples.jsonl"),
                                  root.upper() if os.name == "nt" else root], root), [])
        for bad in (os.path.join(root, "..", "x.json"), root + "x", os.path.join(self.root, "data", "jarvis.db"),
                    os.path.join(REAL_HOME, ".claude", "projects"), "relative.json"):
            self.assertEqual(outside([bad], root), [bad])


class StdlibOnlyTests(unittest.TestCase):
    """Acceptance 4: Python 3.11+ syntax, stdlib imports only."""

    def test_module_is_stdlib_only_and_parses_as_311(self):
        src = (REPO / "scripts" / "conveyor_board.py").read_text(encoding="utf-8")
        self.assertEqual(non_stdlib_imports(src), [])

    def test_checker_rejects_every_import_form(self):
        for snippet in ("import requests", "from yaml import safe_load", "import os, attr",
                        "def f():\n    import numpy", "from . import sibling", "from .x import y",
                        "__import__('requests')", "import importlib\nimportlib.import_module('os')"):
            self.assertTrue(non_stdlib_imports(snippet), snippet)
        self.assertEqual(non_stdlib_imports("import os.path\nfrom __future__ import annotations"), [])


class CtlReceiptTests(TreeCase):
    """CONVCTLAPPLY1-PS: control_receipts on the board, only enum actions, request ids pass check."""

    def test_control_receipts_build_and_check(self):
        recs = [{"id": "a" * 32, "action": "pause", "result": "applied", "reason": None, "at": "2026-12-03T09:00:00Z"},
                {"id": "b" * 32, "action": None, "result": "refused", "reason": "action", "at": "2026-12-03T09:00:01Z"},
                {"id": "c" * 32, "action": "push", "result": "refused", "reason": "action", "at": "2026-12-03T09:00:02Z"}]
        Path(self.conv, "ctl_seen.jsonl").write_bytes(
            b"not json\n" + b"".join(json.dumps(r).encode("utf-8") + b"\n" for r in recs))
        board = board_mod.build(self.root, NOW, write_samples=False)
        self.assertEqual(board["control_receipts"], [recs[0]])
        self.assertEqual(board_mod.check(board), [])
        board["control_receipts"][0]["reason"] = "d" * 32  # a long run anywhere but the id is still flagged
        self.assertTrue(any("control_receipts[0].reason" in e for e in board_mod.check(board)))
        board["control_receipts"][0].update(reason=None, id="A" * 32)  # the id exemption is lowercase hex only
        self.assertTrue(any("control_receipts[0].id" in e for e in board_mod.check(board)))

    def test_control_receipts_absent_is_empty(self):
        self.assertEqual(board_mod.build(self.root, NOW, write_samples=False)["control_receipts"], [])


class HardeningTests(TreeCase):
    """PANOBOARDHARD1: one bad value (blank dep id, overflowing pace, undecodable sample line) is dropped, the
    rest of the board is still written and passes check()."""

    SAMPLE_LINES = (b'{"t": "2026-12-03T10:00:00+03:00", "pct": 20}',
                    b'{"t": "2026-12-03T11:00:00+03:00", "pct": 30}')

    def board(self):
        board = board_mod.build(self.root, NOW, write_samples=False)
        self.assertEqual(board_mod.check(board), [])
        return board

    def put_backlog(self, slices):
        (self.conv / "backlog.json").write_text(json.dumps({"slices": slices}), encoding="utf-8")

    def put_samples(self, data):
        Path(self.root, "build", "pano", "usage_samples.jsonl").write_bytes(data)

    def test_blank_depends_on_is_dropped_in_queue_and_waves(self):
        def one(blank):
            self.put_backlog([{"id": "Q2", "title": "q two", "approved": True, "depends_on": [blank]},
                              {"id": "Q3", "title": "q three", "approved": True, "depends_on": ["A", blank, "B", "C"]},
                              {"id": "INT9", "title": "int nine", "approved": True,
                               "depends_on": [blank, "RUN1", blank, "DONE1"]}])
            board = self.board()
            queue = {q["id"]: q for q in board["queue"]}
            self.assertEqual(set(queue), {"Q2", "Q3", "INT9"})
            self.assertEqual(queue["Q2"]["wait_on"], [])
            self.assertEqual(queue["Q3"]["wait_on"], ["A", "B"])
            self.assertTrue(queue["Q3"]["why"].endswith("+2"), queue["Q3"]["why"])  # the blank is still counted
            self.assertEqual(queue["INT9"]["wait_on"], ["RUN1"])
            wave = next(w for w in board["waves"] if w["id"] == "INT9")
            self.assertEqual([m["id"] for m in wave["members"]], ["RUN1", "DONE1"])

        adversarial.each(self, ("", "  ", "\t"), one)

    def test_overflowing_pace_gives_no_rate_and_no_projection(self):
        span_h = (board_mod.parse_time("2026-12-03T11:59:30") - board_mod.parse_time("2026-12-03T10:00:00")
                  ).total_seconds() / 3600

        def one(case):
            lo, hi, rate = case
            pace = [{"event": "pace", "usage_pct": lo, "ts": "2026-12-03T10:00:00"},
                    {"event": "pace", "usage_pct": hi, "ts": "2026-12-03T11:59:30"}]
            (self.conv / "events.jsonl").write_text(
                "\n".join(json.dumps(e) for e in [*EVENTS[:1], *pace]) + "\n", encoding="utf-8")
            usage = self.board()["usage"]
            self.assertEqual(usage["rate_pct_per_h"], rate)   # BOARDPOL1 F10: rate and projection pinned per pair
            self.assertIsNone(usage["projected_pct_at_reset"])

        finite = round(1e308 / span_h, 2)   # the difference fits a float; only the projection overflows
        self.assertTrue(math.isfinite(finite))
        # PANOBOARDHARD1FIX: 309-digit JSON ints each fit a float but their difference does not
        adversarial.each(self, ((-1e308, 1e308, None), (0, 1e308, finite), (-1e308, 40, finite),
                                (-10**308, 10**308, None), (-10**308, 1e308, None), (-1e308, 10**308, None)), one)

    def test_overflowing_sample_pair_gives_no_rate(self):
        (self.conv / "events.jsonl").write_text("", encoding="utf-8")

        def one(pair):
            lo, hi = pair
            self.put_samples(json.dumps({"t": "2026-12-03T10:00:00+03:00", "pct": lo}).encode() + b"\n"
                             + json.dumps({"t": "2026-12-03T11:59:30+03:00", "pct": hi}).encode() + b"\n")
            usage = self.board()["usage"]
            self.assertIsNone(usage["rate_pct_per_h"])
            self.assertIsNone(usage["projected_pct_at_reset"])

        adversarial.each(self, ((-10**308, 10**308), (-17 * 10**307, 17 * 10**307)), one)

    def test_finite_pace_keeps_rate_and_projection(self):
        (self.conv / "events.jsonl").write_text(json.dumps(
            {"event": "pace", "usage_pct": 20, "ts": "2026-12-03T10:00:00"}) + "\n", encoding="utf-8")
        usage = self.board()["usage"]
        span_h = (board_mod.parse_time("2026-12-03T11:59:00") - board_mod.parse_time("2026-12-03T10:00:00")
                  ).total_seconds() / 3600
        rate = round(20 / span_h, 2)
        self.assertEqual(usage["rate_pct_per_h"], rate)
        self.assertEqual(usage["projected_pct_at_reset"], round(40 + rate * usage["hours_to_reset"]))

    def test_undecodable_sample_line_is_skipped(self):
        (self.conv / "events.jsonl").write_text("", encoding="utf-8")
        self.put_samples(b"\n".join(self.SAMPLE_LINES) + b"\n")
        want = self.board()["usage"]
        self.assertIsNotNone(want["rate_pct_per_h"])  # the two valid samples make the rate

        def one(bad):
            self.put_samples(self.SAMPLE_LINES[0] + b"\n" + bad + b"\n" + self.SAMPLE_LINES[1] + b"\n")
            self.assertEqual(self.board()["usage"], want)
            with mock.patch.object(board_mod, "dt", FROZEN_DT):
                code, out, err = self.run_main([self.root, "--no-samples"])
            self.assertEqual(code, 0, err)
            board = json.loads(out)
            self.assertEqual(board_mod.check(board), [])
            self.assertEqual(board["usage"]["rate_pct_per_h"], want["rate_pct_per_h"])

        # BOARDPOL1 F11: pct 5 after 20 reads as a quota reset, so admitting this record would change usage
        record = b'{"t": "2026-12-03T10:30:00+03:00", "pct": 5, "x": "%s"}'
        self.put_samples(self.SAMPLE_LINES[0] + b"\n" + record % b"\xc3\xa7" + b"\n" + self.SAMPLE_LINES[1] + b"\n")
        self.assertNotEqual(self.board()["usage"], want)   # positive control: the valid-UTF-8 twin is admitted
        adversarial.each(self, (b"\xff\xfe\xfd", record % b"\xc3", b"\xed\xa0\x80", b"\x80" * 70000), one)

    def test_samples_read_is_capped_to_the_tail(self):
        (self.conv / "events.jsonl").write_text("", encoding="utf-8")
        tail = b"\n".join(self.SAMPLE_LINES) + b"\n"
        self.put_samples(tail)
        want = self.board()["usage"]
        head = b'{"t": "2026-12-03T09:30:00+03:00", "pct": 0}\n' + b"x" * 1000 + b"\n"
        self.put_samples(head + tail)
        with mock.patch.object(board_mod, "SAMPLES_MAX_BYTES", len(tail) + 50):
            self.assertEqual(self.board()["usage"], want)  # the 09:30 head sample is past the cap, never read


class BoardPolishTests(TreeCase):
    """BOARDPOL1: the samples tail read stays bounded and line-aligned; wave rows count the right members."""

    TAIL = (b'{"t": "2026-12-03T10:00:00+03:00", "pct": 20}\n'
            b'{"t": "2026-12-03T11:00:00+03:00", "pct": 30}\n')
    RESET = b'{"t": "2026-12-03T10:30:00+03:00", "pct": 5}\n'   # after 20 this reads as a reset: changes usage

    def setUp(self):
        super().setUp()
        (self.conv / "events.jsonl").write_text("", encoding="utf-8")

    def usage(self, data):
        Path(self.root, "build", "pano", "usage_samples.jsonl").write_bytes(data)
        board = board_mod.build(self.root, NOW, write_samples=False)
        self.assertEqual(board_mod.check(board), [])
        return board["usage"]

    def test_append_during_read_stays_under_the_cap(self):
        want = self.usage(self.TAIL)
        path = Path(self.root, "build", "pano", "usage_samples.jsonl")
        real_open, reads = builtins.open, []

        class Growing:   # appends a usage-changing line right after the reader finds EOF
            def __init__(self, fh):
                self.fh = fh

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.fh.close()

            def seek(self, *args):
                pos = self.fh.seek(*args)
                if args == (0, 2):
                    with real_open(path, "ab") as w:
                        w.write(b'{"t": "2026-12-03T11:30:00+03:00", "pct": 90}\n' * 50)
                return pos

            def read(self, n=-1):
                data = self.fh.read(n)
                reads.append(len(data))
                return data

        def fake_open(file, *args, **kwargs):
            fh = real_open(file, *args, **kwargs)
            return Growing(fh) if isinstance(file, (str, os.PathLike)) and Path(file) == path else fh

        def one(head):
            reads.clear()
            path.write_bytes(head + self.TAIL)
            with mock.patch.object(board_mod, "SAMPLES_MAX_BYTES", len(self.TAIL)), \
                    mock.patch.object(board_mod, "open", fake_open, create=True):
                board = board_mod.build(self.root, NOW, write_samples=False)
            self.assertTrue(reads, "the samples file was not read through the proxy")
            self.assertLessEqual(max(reads), len(self.TAIL), reads)
            self.assertEqual(board["usage"], want)

        adversarial.each(self, (b"", b"\n", b'{"t": "2026-12-03T09:00:00+03:00", "pct": 0}\n'), one)

    def test_leading_partial_line_is_dropped_and_a_whole_line_is_kept(self):
        want = self.usage(self.TAIL)
        kept = self.usage(self.RESET + self.TAIL)
        self.assertNotEqual(kept, want)   # positive control: the reset line changes usage when it is read whole
        cap = len(self.RESET) + len(self.TAIL)
        with mock.patch.object(board_mod, "SAMPLES_MAX_BYTES", cap):
            # the cut lands on "{": the fragment is valid JSON but the line was cut, so it is dropped
            self.assertEqual(self.usage(b"xxxx" + self.RESET + self.TAIL), want)
            # the byte before the cut is a newline: the first line is whole and is kept
            self.assertEqual(self.usage(b"zz\n" + self.RESET + self.TAIL), kept)

    def put_wave(self, deps):
        (self.conv / "backlog.json").write_text(json.dumps({"slices": [
            {"id": "INT9", "title": "int nine", "approved": True, "depends_on": deps}]}), encoding="utf-8")
        board = board_mod.build(self.root, NOW, write_samples=False)
        self.assertEqual(board_mod.check(board), [])
        return next(w for w in board["waves"] if w["id"] == "INT9")

    def test_wave_dedup_compares_cleaned_ids(self):
        def one(deps):
            wave = self.put_wave(deps)
            self.assertEqual([m["id"] for m in wave["members"]], ["DONE1"])
            self.assertEqual(wave["total"], 1)

        adversarial.each(self, ([" DONE1 ", "DONE1"], ["DONE1", " DONE1 "], [" DONE1 ", " DONE1 "],
                                ["DONE1", "\tDONE1\t", "DONE1"]), one)

    def test_wave_ready_counts_hidden_and_blank_members(self):
        Path(self.root, "build", "reports", "D2.md").write_text("STATUS: PASS\n", encoding="utf-8")
        with mock.patch.object(board_mod, "MAX_MEMBERS", 2):
            wave = self.put_wave(["DONE1", "D2"])
            self.assertTrue(wave["ready"])   # positive control: all members done
            wave = self.put_wave(["DONE1", "D2", "RUN1"])   # RUN1 is past the display cap and still running
            self.assertEqual((wave["done"], wave["total"]), (2, 2))
            self.assertFalse(wave["ready"])

        def one(blank):
            wave = self.put_wave(["DONE1", blank])
            self.assertEqual([m["id"] for m in wave["members"]], ["DONE1"])
            self.assertFalse(wave["ready"])   # a blank dep is never done, as in the queue

        adversarial.each(self, ("", "  ", "\t"), one)


class BoardTailTests(TreeCase):
    """BOARDTAIL1: every tail read of an appended file is capped and drops a cut first line."""

    def rec(self, rid, action="pause"):
        return json.dumps({"id": rid, "action": action, "result": "applied"}).encode() + b"\n"

    def test_tail_bytes_stays_under_the_cap_when_the_file_grows(self):
        path, line = Path(self.root, "grow.jsonl"), self.rec("r1")
        real_open, reads = builtins.open, []

        class Growing:   # appends right after the reader finds EOF
            def __init__(self, fh):
                self.fh = fh

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.fh.close()

            def seek(self, *args):
                pos = self.fh.seek(*args)
                if args == (0, 2):
                    with real_open(path, "ab") as w:
                        w.write(self_rec * 50)
                return pos

            def read(self, n=-1):
                data = self.fh.read(n)
                reads.append(len(data))
                return data

        self_rec = self.rec("r9", "resume")

        def fake_open(file, *args, **kwargs):
            fh = real_open(file, *args, **kwargs)
            return Growing(fh) if Path(file) == path else fh

        def one(head):
            reads.clear()
            path.write_bytes(head + line)
            with mock.patch.object(board_mod, "open", fake_open, create=True):
                got = board_mod._tail_bytes(str(path), len(line))
            self.assertTrue(reads, "the file was not read through the proxy")
            self.assertLessEqual(max(reads), len(line), reads)
            self.assertEqual(got, line)

        adversarial.each(self, (b"", b"\n", b"x" * 5000 + b"\n", self.rec("r0")), one)

    def test_tail_bytes_edges(self):
        path = Path(self.root, "edge.jsonl")

        def one(case):
            data, cap, want = case
            path.write_bytes(data)
            self.assertEqual(board_mod._tail_bytes(str(path), cap), want)

        adversarial.each(self, ((b"", 10, b""), (b"abc", 10, b"abc"), (b"abcdef", 3, b""),
                                (b"ab\ncd\n", 3, b"cd\n"), (b"ab\ncd\n", 4, b"cd\n"),
                                (b"\xff\xfe\n\x00\n", 2, b"\x00\n")), one)
        self.assertEqual(board_mod._tail_bytes(str(Path(self.root, "missing.jsonl")), 10), b"")
        self.assertEqual(board_mod._tail_bytes(self.root, 10), b"")   # a directory is an OS error, not a raise

    def test_ctl_receipts_read_only_the_capped_tail(self):
        path, r1, r2 = Path(self.conv, "ctl_seen.jsonl"), self.rec("r1"), self.rec("r2", "resume")
        ids = lambda: [r["id"] for r in board_mod._ctl_receipts(self.root)]  # noqa: E731
        path.write_bytes(self.rec("r0") + r1 + r2)
        self.assertEqual(ids(), ["r0", "r1", "r2"])   # positive control: uncapped, all three
        path.write_bytes(r1 + b"[" * 200000 + b"\n" + r2)
        self.assertEqual(ids(), ["r1", "r2"])   # a too-deep line is skipped, not fatal to the rest
        with mock.patch.object(board_mod, "CTL_TAIL_BYTES", len(r1 + r2)):
            def one(case):
                head, want = case
                path.write_bytes(head + r1 + r2)
                self.assertEqual(ids(), want)

            adversarial.each(self, ((self.rec("r0"), ["r1", "r2"]), (b"zz\n", ["r1", "r2"]),
                                    (b"xxxx", ["r2"])), one)

    def test_ledger_drops_a_cut_first_line(self):
        Path(self.root, "build", "ledger").mkdir()
        path = Path(self.root, "build", "ledger", "slices.jsonl")
        row = b'{"end": "2026-12-03T11:00:00+03:00", "seven_day": {"end": 1}}\n'
        other = b'{"end": "2026-12-03T11:30:00+03:00"}\n'

        def usage(data):
            path.write_bytes(data)
            board = board_mod.build(self.root, NOW, write_samples=False)
            self.assertEqual(board_mod.check(board), [])
            return board["usage"]["measured_by"]

        self.assertIsNone(usage(other))
        with mock.patch.object(board_mod, "LEDGER_TAIL_BYTES", len(row + other)):
            self.assertEqual(usage(b"zz\n" + row + other), "hat bitişi")   # positive control: whole row is read
            adversarial.each(self, (b"xxxx", b'{"wrap": 1, "r": ', b"\xff"),
                             lambda head: self.assertIsNone(usage(head + row + other)))

    def test_live_tail_drops_a_cut_first_line(self):
        proj = Path(self.root, "projects", "c--dev-jarvis-x")
        proj.mkdir(parents=True)
        path = proj / "s1.jsonl"
        head = json.dumps({"type": "user", "sessionId": "S1", "message": {"content": "@jarvis lane=RUN1"}}) + "\n"
        read = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}]}}) + "\n"
        tail = json.dumps({"type": "user", "sessionId": "S1", "message": {"content": "ok"}}) + "\n"

        def doing(cut):
            path.write_bytes(head.encode() + cut + read.encode() + tail.encode())
            os.utime(path, (NOW.timestamp(), NOW.timestamp()))
            board = {"lanes": [{"id": "RUN1"}]}
            with mock.patch.object(board_mod, "_live_projects", lambda: str(Path(self.root, "projects"))), \
                    mock.patch.object(board_mod, "LIVE_TAIL_BYTES", len((read + tail).encode())):
                board_mod.lane_live(board, NOW)
            return board["lanes"][0].get("doing")

        self.assertEqual(doing(b"zz\n"), "okuyor: a.py")   # positive control: the whole line is read
        adversarial.each(self, (b"xxxx", b'{"x": ', b"\xc3"), lambda cut: self.assertIsNone(doing(cut)))


class BoardHardTests(TreeCase):
    """BOARDHARD2: blank ids/titles, overflowing rates and undecodable samples never raise or fail check()."""

    BLANKS = ("", "  ", "\t\n", "　", " ")

    def setUp(self):
        super().setUp()
        (self.conv / "events.jsonl").write_text("", encoding="utf-8")

    def put(self, name, obj):
        (self.conv / name).write_text(json.dumps(obj), encoding="utf-8")

    def built(self):
        board = board_mod.build(self.root, NOW, write_samples=False)
        self.assertEqual(board_mod.check(board), [])
        return board

    def queue_row(self, sid):
        return next(q for q in self.built()["queue"] if q["id"] == sid)

    def test_f1_blank_or_non_str_dep_is_skipped_and_counted(self):
        def one(case):
            dep, n_shown, why = case
            self.put("backlog.json", {"slices": [{"id": "Q1", "title": "q one", "approved": True},
                                                 {"id": "Q3", "title": "q", "approved": True,
                                                  "depends_on": ["Q1", dep]}]})
            q = self.queue_row("Q3")
            self.assertEqual((q["wait_on"][0], len(q["wait_on"])), ("Q1", n_shown))
            self.assertNotIn(None, q["wait_on"])
            self.assertNotIn("None", q["why"])
            if why:
                self.assertEqual(q["why"], why)

        cases = [(b, 1, "bekliyor: Q1 +1") for b in self.BLANKS]
        cases += [(v, 1, "bekliyor: Q1") for v in (None, 7, [], {})]   # non-str deps never count as open
        cases += [("sk-ant-x", 2, None), ("a" * 40, 2, None)]   # cleaned, never joined raw
        adversarial.each(self, cases, one)

    def usage(self, status_pct, samples):
        self.put("status.json", {"updated_at": "2026-12-03T11:59:00", "usage_pct": status_pct})
        Path(self.root, "build", "pano", "usage_samples.jsonl").write_bytes(
            b"".join(json.dumps({"t": t, "pct": p}).encode() + b"\n" for t, p in samples))
        return self.built()["usage"]

    def test_f2_overflowing_rate_or_projection_is_unknown(self):
        big = 1.7e308
        u = self.usage(big, [("2026-12-03T10:00:00+03:00", -big), ("2026-12-03T11:00:00+03:00", big)])
        self.assertEqual((u["rate_pct_per_h"], u["projected_pct_at_reset"]), (None, None))   # rate is inf
        u = self.usage(big, [("2026-12-03T10:00:00+03:00", 0), ("2026-12-03T11:00:00+03:00", 1e308)])
        self.assertIsNotNone(u["rate_pct_per_h"])   # positive control: a finite rate, only the projection is inf
        self.assertIsNone(u["projected_pct_at_reset"])
        u = self.usage(10 ** 400, [("2026-12-03T10:00:00+03:00", 10 ** 400), ("2026-12-03T11:00:00+03:00", 1)])
        self.assertIsNone(u["pct"])   # an int past float range is unknown
        adversarial.each(self, (1e308, -1e308, -big), lambda p: self.usage(
            p, [("2026-12-03T10:00:00+03:00", -p), ("2026-12-03T11:00:00+03:00", p)]))

    def test_f3_undecodable_sample_line_drops_only_that_line(self):
        tail = (b'{"t": "2026-12-03T10:00:00+03:00", "pct": 20}\n'
                b'{"t": "2026-12-03T11:00:00+03:00", "pct": 30}\n')
        bad = b'{"t": "2026-12-03T11:30:00+03:00", "pct": 90, "x": "%s"}\n'
        path = Path(self.root, "build", "pano", "usage_samples.jsonl")

        def usage(data):
            path.write_bytes(data)
            return self.built()["usage"]

        want = usage(tail)
        self.assertNotEqual(usage(tail + bad % b"ok"), want)   # positive control: the line is read when it decodes
        adversarial.each(self, (b"\xff", b"\xc3", b"\xed\xa0\x80", b"\xfe\xff"),
                         lambda junk: self.assertEqual(usage(tail + bad % junk), want))

    def test_f4_blank_title_falls_back_to_the_id(self):
        def one(title):
            self.put("backlog.json", {"slices": [{"id": "RUN1", "title": title},
                                                 {"id": "Q3", "title": title, "approved": True}]})
            board = self.built()
            self.assertEqual(self.queue_row("Q3")["title"], "Q3")
            self.assertEqual([(lane["id"], lane["title"]) for lane in board["lanes"]], [("RUN1", "RUN1")])

        adversarial.each(self, self.BLANKS + (None, 5), one)

    def test_f4_blank_slice_id_drops_only_that_row(self):
        def one(sid):
            self.put("backlog.json", {"slices": [{"id": sid, "title": "t", "approved": True},
                                                 {"id": "Q3", "title": "q", "approved": True}]})
            self.assertEqual([q["id"] for q in self.built()["queue"]], ["Q3"])

        adversarial.each(self, self.BLANKS[1:], one)   # "" is already filtered by as_str

    def test_f4_blank_lane_key_drops_only_that_row(self):
        def one(lid):
            self.put("lanes.json", {lid: {"started_at": "2026-12-03T10:00:00", "files": ["scripts/b.py"]},
                                    "RUN1": {"started_at": "2026-12-03T11:00:00"}})
            self.assertEqual([lane["id"] for lane in self.built()["lanes"]], ["RUN1"])

        adversarial.each(self, self.BLANKS, one)


# BOARDHARD2-PS: pinned from e09d89c (before BOARDHARD2) and ed1d382 (after); both give the same values.
# Literal, not read from board_mod, so a changed constant cannot move the expectation with it.
_ACTS = ("çalışıyor", "testte", "UI kilidi bekliyor", "boşta")
_KINDS = ("başladı", "bitti", "CI", "push", "düzeltme", "hata")
FIXTURE_BOARD_SHA256 = "37bb431397512fa2d5813ecd4e30f45462fd7673a03d2d34931010b87c8c0910"
CHECK_MESSAGES = [f"{k}: missing or not {kind}" for k, kind in (
    ("updated", "str"), ("conveyor", "dict"), ("usage", "dict"), ("memory", "dict"), ("tests", "dict"),
    ("lanes", "list"), ("queue", "list"), ("waves", "list"), ("attention", "list"), ("events", "list"),
    ("today", "dict"))] + [
    "conveyor.alive: not bool", "conveyor.paused: not bool", "conveyor.error: not a short string or null",
    "conveyor.band: missing or > 40 chars", "conveyor.lanes_max: not int/null", "conveyor.lanes_min: not int/null",
    "conveyor.seen: not ISO +03:00/null", "usage.pct: not number/null", "usage.reset_at: not ISO +03:00",
    "usage.hours_to_reset: not number/null", "usage.rate_pct_per_h: not number/null",
    "usage.projected_pct_at_reset: not number/null", "memory.free_gb: not number/null",
    "memory.commit_pct: not number/null", "memory.limit_commit_pct: not number/null",
    "memory.min_free_gb: not number/null", "memory.hold: not bool", "tests.pool_used: not int/null",
    "tests.pool_total: not int/null", "tests.ui_lock: not a lane id/null", "lanes[0].id",
    "lanes[0].title: missing or > 140", "lanes[0].model", "lanes[0].effort", "lanes[0].tier", "lanes[0].wave",
    "lanes[0].started: not ISO +03:00", f"lanes[0].activity: not one of {_ACTS}", "queue[0].id",
    "queue[0].title", "queue[0].why: missing or > 120", "queue[0].state", "queue[0].wait_on",
    "attention[0]: needs id and reason <= 120", "events[0].time", "events[0].lane",
    f"events[0].kind: not one of {_KINDS}", "events[0].status", "today.finished/passed"]
# every str field -> "x" * 1000, int -> -1, float -> nan (pins the length bounds and the secret guard too)
EDGE_MESSAGES = [
    "conveyor.error: not a short string or null", "conveyor.band: missing or > 40 chars",
    "conveyor.seen: not ISO +03:00/null", "usage.reset_at: not ISO +03:00", "lanes[0].id",
    "lanes[0].title: missing or > 140", "lanes[0].model", "lanes[0].effort", "lanes[0].tier", "lanes[0].wave",
    "lanes[0].started: not ISO +03:00", f"lanes[0].activity: not one of {_ACTS}", "queue[0].id",
    "queue[0].title", "queue[0].why: missing or > 120", "queue[0].state", "attention[0]: needs id and reason <= 120",
    "events[0].time", f"events[0].kind: not one of {_KINDS}", "events[0].status",
    "today.finished/passed"] + [f"secret guard: board.{p} has a 32+ char token-like run" for p in (
        "conveyor.error", "conveyor.band", "conveyor.seen", "usage.reset_at", "memory.seen", "lanes[0].id",
        "lanes[0].title", "lanes[0].model", "lanes[0].effort", "lanes[0].tier", "lanes[0].wave", "lanes[0].started",
        "lanes[0].activity", "queue[0].id", "queue[0].title", "queue[0].model", "queue[0].effort", "queue[0].tier",
        "queue[0].state", "queue[0].why", "attention[0].id", "attention[0].reason", "attention[0].since",
        "events[0].time", "events[0].kind", "events[0].status")]
NET_FNS = {socket: ("socket", "create_connection", "getaddrinfo", "gethostbyname", "gethostbyname_ex"),
           subprocess: ("Popen",), os: ("system", "startfile")}
# code paths that could reach scripts/conveyor.py without a plain import or a spied os/io call
BANNED_NAMES = {"runpy", "run_path", "run_module", "exec", "exec_module", "import_module", "__import__",
                "spec_from_file_location", "open_code", "Popen", "system"}


class BoardHardPsTests(TreeCase):
    """BOARDHARD2-PS: one named test per BOARDHARD2 acceptance / negative item the review found unmapped."""

    spy_run = ContainmentTests.spy_run

    def board(self):
        return board_mod.build(self.root, NOW, write_samples=False)

    def test_fixture_board_output_is_unchanged(self):
        board = self.board()
        self.assertEqual([(r["id"], r["title"], r["wave"]) for r in board["lanes"]], [("RUN1", "run one", "INT9")])
        self.assertEqual([(q["id"], q["state"], q["wait_on"], q["why"]) for q in board["queue"]],
                         [("Q1", "ready", [], "sırada"), ("Q2", "waiting", ["Q1"], "bekliyor: Q1"),
                          ("INT9", "waiting", ["RUN1"], "bekliyor: RUN1")])
        self.assertEqual([(w["id"], w["done"], w["total"], w["ready"]) for w in board["waves"]], [("INT9", 1, 2, False)])
        self.assertEqual(hashlib.sha256(board_mod.dumps(board).encode("utf-8")).hexdigest(), FIXTURE_BOARD_SHA256)

    def test_check_schema_is_unchanged(self):
        board = self.board()
        self.assertEqual((board_mod.SCHEMA_VERSION, board_mod.check(board)), (1, []))
        msgs = []
        for k in TOP_KEYS[1:]:
            b = copy.deepcopy(board)
            del b[k]
            msgs += board_mod.check(b)
        for key, spec in SECTION4.items():
            for f in spec:
                board[key][f] = [f]
        for key, spec in SECTION4_ITEMS.items():
            for f in spec:
                board[key][0][f] = {"x": 1} if f == "wait_on" else [f]
        self.assertEqual(msgs + board_mod.check(board), CHECK_MESSAGES)
        board = self.board()
        for key, spec in list(SECTION4.items()) + list(SECTION4_ITEMS.items()):
            tgt = board[key] if key in SECTION4 else board[key][0]
            for f in spec:
                v = tgt.get(f)
                if isinstance(v, str):
                    tgt[f] = "x" * 1000
                elif isinstance(v, int) and not isinstance(v, bool):
                    tgt[f] = -1
                elif isinstance(v, float):
                    tgt[f] = math.nan
        self.assertEqual(board_mod.check(board), EDGE_MESSAGES)

    def test_no_network_call(self):
        calls = []

        def refuse(name):
            def f(*a, **k):
                calls.append(name)   # recorded first: a mutation that swallows the raise is still seen
                raise OSError("network refused in test")
            return f

        patches = [mock.patch.object(owner, fn, refuse(fn)) for owner, fns in NET_FNS.items()
                   for fn in fns if hasattr(owner, fn)]
        for p in patches:
            p.start()
        try:
            with self.assertRaises(OSError):   # positive control: the patch trips and records
                socket.create_connection(("127.0.0.1", 9))
            self.assertEqual(calls, ["create_connection"])
            calls.clear()
            self.assertEqual(board_mod.check(self.board()), [])
            for argv in ([self.root, "--now", NOW_ISO], [self.root, "--no-samples"], [self.root]):
                self.assertEqual(self.run_main(argv)[0], 0, argv)
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(calls, [])

    def test_never_reads_real_build_or_conveyor_py(self):
        real_build, before = str(REPO / "build"), set(sys.modules)
        for argv in ([self.root], [self.root, "--now", NOW_ISO], [self.root, "--no-samples"]):
            touched, _ = self.spy_run(argv)
            # positive control: the spy does see the temp tree's build/conveyor reads
            self.assertTrue([p for p in touched if not outside([p], self.conv)], argv)
            self.assertEqual([p for p in touched if not outside([p], real_build)], [], argv)
            self.assertEqual([p for p in touched if os.path.basename(p).lower() == "conveyor.py"], [], argv)
        self.assertNotIn("conveyor", set(sys.modules) - before)
        src = Path(board_mod.__file__).read_text(encoding="utf-8")
        self.assertEqual(non_stdlib_imports(src), [])   # no `import conveyor`, no dynamic import
        tree = ast.parse(src)
        names = {getattr(n, "id", getattr(n, "attr", None)) for n in ast.walk(tree)} | {
            a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
            for a in n.names} | {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(names & BANNED_NAMES, set())
        self.assertEqual([n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
                          and isinstance(n.value, str) and "conveyor.py" in n.value.lower()], [])


if __name__ == "__main__":
    unittest.main()
