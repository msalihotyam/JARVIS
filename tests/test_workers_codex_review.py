import ast
import importlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis.codex import CODEX_DISABLED_FEATURES
from jarvis.work_checks import CheckResult
from jarvis.work_regress import RegressionVerdict
from jarvis.work_review import ARGUMENTS_REFUSED, review_slice
from jarvis.workers import codex_review as cr
from jarvis.workers.base import AgentProfile, Worker, WorkerResult

GREEN = CheckResult(("python", "-m", "unittest"), "unittest", 0, 1.0, "OK", "", False, False)
PASSED = RegressionVerdict(True, frozenset(), ())
REVIEW = json.dumps({"verdict": "PASS", "findings": []})
JARVIS = Path(cr.__file__).resolve().parents[1]
REFUSAL = "Error: unknown configuration field `web_search_mode` for -c/--config"


def message(text):
    return json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                      ensure_ascii=False)


def codex_builders(source):
    """Functions of ``source`` that build a codex command: a list or tuple with "exec" right before an option,
    or right after a name or call such as ``exe`` (the options may be added later). Comparing with one builds none."""
    found, tree = [], ast.parse(source)
    compared = {id(side) for node in ast.walk(tree) if isinstance(node, ast.Compare)
                for side in (node.left, *node.comparators)}
    for function in ast.walk(tree):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(function):
                if isinstance(node, (ast.List, ast.Tuple)):
                    words = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
                    split = id(node) not in compared and any(
                        not isinstance(a, ast.Constant) and b == "exec" for a, b in zip(node.elts, words[1:]))
                    if split or any(a == "exec" and type(b) is str and b.startswith("-")
                                    for a, b in zip(words, words[1:])):
                        found.append(function)
                        break
    return found


def web_search_settings(function, names):
    """Every ``web_search...`` text the function writes itself or takes from a name of its module."""
    texts = set()
    for node in ast.walk(function):
        value = node.value if isinstance(node, ast.Constant) else names.get(node.id) if isinstance(node, ast.Name) else None
        texts.update(v for v in (value if isinstance(value, tuple) else (value,)) if type(v) is str)
    return {text for text in texts if text.startswith("web_search")}


def link(target, path):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(path))
    else:
        os.symlink(target, path)


def forms(path):
    """Other Windows texts for ``path``; the first five are read by Windows as the same place."""
    text = str(path)
    share = "localhost\\" + text[0] + "$" + text[2:]
    return {"verbatim": "\\\\?\\" + text, "device": "\\\\.\\" + text, "unc": "\\\\" + share,
            "verbatim unc": "\\\\?\\UNC\\" + share, "verbatim slashes": "//?/" + text.replace("\\", "/"),
            "nt object": "\\??\\" + text, "no drive": text[2:], "drive relative": text[:2] + text[3:],
            "stream": text + "::$INDEX_ALLOCATION"}


def short(path):
    """The 8.3 text of an existing ``path``; the same text where the volume keeps none."""
    import ctypes
    buffer = ctypes.create_unicode_buffer(1024)
    return buffer.value if ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, 1024) else str(path)


class FakeRunner:
    """Starts nothing; like the real runner it calls verify_cwd() first."""

    def __init__(self):
        self.starts, self.kills, self.codes, self.out, self.seen = [], [], {}, {}, []
        self.before_spawn = None
        self.next_code, self.next_out = None, ""
        self.dying = 0  # polls that still say "running" after a kill

    def start(self, argv, cwd, env, stdin, verify_cwd):
        if self.before_spawn:
            self.before_spawn(Path(cwd))
        verify_cwd()
        self.seen.append(os.listdir(cwd))
        handle = len(self.starts)
        self.starts.append((argv, cwd, env, stdin))
        self.codes[handle], self.out[handle] = self.next_code, self.next_out
        return handle

    def poll(self, handle):
        if handle in self.kills and self.dying:
            self.dying -= 1
            return None
        return self.codes[handle]

    def kill(self, handle):
        self.kills.append(handle)
        self.codes[handle] = 1

    def output(self, handle):
        return self.out[handle]


def profile(tools=("Read", "Grep"), network=False, budget=2):
    return AgentProfile("reviewer", frozenset(tools), frozenset({"."}), network, 5, budget)


class CodexReviewWorkerTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="AC2LIVEREVW1-")).resolve()
        self.addCleanup(shutil.rmtree, self.base, True)
        self.stage, self.root, self.home = (self.base / n for n in ("stage", "work", "home"))
        for path in (self.stage, self.root, self.home):
            path.mkdir()
        (self.stage / "app.py").write_text("x = 1\n", encoding="utf-8")
        self.file = self.base / "file.txt"
        self.file.write_text("x", encoding="utf-8")
        self.exe = str(self.base / "codex.exe")
        self.environ = {"SYSTEMROOT": r"C:\Windows", "TEMP": str(self.stage), "Tmp": str(self.stage),
                        "UV_CACHE_DIR": str(self.stage)}
        self.runner = FakeRunner()
        self.sleeps = []

    def worker(self, prof=None, **kw):
        kw = {"stage": self.stage, "work_root": self.root, "runner": self.runner, "exe": self.exe,
              "home": self.home, "environ": self.environ, "sleep": self.sleeps.append, **kw}
        return cr.CodexReviewWorker(profile() if prof is None else prof, kw.pop("stage"), kw.pop("work_root"), **kw)

    def refused(self, code, fn, *args, **kw):
        with self.assertRaises(cr.WorkerRefused) as cm:
            fn(*args, **kw)
        self.assertEqual(cm.exception.code, code)

    def start_refused(self, code, **kw):
        self.refused(code, self.worker(**kw).start, "review")
        self.assertEqual(self.runner.starts, [])
        self.assertEqual(os.listdir(self.root), [])

    def finish(self, output, code=0, **kw):
        self.runner.next_code, self.runner.next_out = code, output
        worker = self.worker(**kw)
        return worker.collect(worker.start("review"))

    # --- refusals

    def test_write_tool_in_profile_refused(self):
        for tool in ("Write", "Edit", "Bash", "read"):
            with self.subTest(tool=tool):
                self.refused("profile_tools", self.worker, profile(tools=("Read", tool)))

    def test_network_in_profile_refused(self):
        self.refused("profile_network", self.worker, profile(network=True))

    def test_relative_program_refused(self):
        for exe in ("codex.exe", "bin/codex.exe", "", None, 7, b"C:\\codex.exe", self.exe + "\0"):
            with self.subTest(exe=exe):
                self.refused("command_not_absolute", self.worker, exe=exe)

    def test_profile_of_other_type_refused(self):
        self.refused("profile_invalid", self.worker, {"tools": []})

    def test_environ_of_other_type_refused(self):
        self.refused("environ_invalid", self.worker, environ=["TEMP"])

    def test_relative_or_odd_paths_refused(self):
        for name, code in (("stage", "stage_not_absolute"), ("work_root", "work_root_not_absolute"),
                           ("home", "home_not_absolute")):
            for value in ("some/dir", "", None, 3):
                with self.subTest(name=name, value=value):
                    self.refused(code, self.worker, **{name: value})

    def test_empty_task_refused(self):
        for task in ("", " \n", None, 5, b"x"):
            with self.subTest(task=task):
                self.refused("task_empty", self.worker().start, task)

    def test_session_budget_is_kept(self):
        worker = self.worker(profile(budget=1))
        worker.start("review")
        self.refused("budget_sessions_exhausted", worker.start, "review")

    def test_two_runs_do_not_mix(self):
        # The second start comes while the first one is still in the runner.
        worker, inner = self.worker(profile(budget=2)), []

        def second(_folder):
            self.runner.before_spawn = None
            self.runner.next_code, self.runner.next_out = 0, message("second")
            inner.append(worker.start("two"))
            self.refused("budget_sessions_exhausted", worker.start, "three")
            self.runner.next_out = message("first")
        self.runner.before_spawn = second
        outer = worker.start("one")
        self.assertNotEqual(outer, inner[0])
        self.assertEqual([worker.collect(r).summary for r in (outer, inner[0])], ["first", "second"])
        self.assertEqual([s[3] for s in self.runner.starts], ["two", "one"])
        self.assertEqual(len({s[1] for s in self.runner.starts}), 2)

    def test_runs_are_counted_under_the_lock(self):
        worker, held = self.worker(), []

        class Runs(dict):
            def __len__(self):
                held.append(worker._lock.locked())
                return super().__len__()
        worker._runs = Runs()
        worker.start("review")
        self.assertEqual(held, [True, True])

    def test_failed_start_gives_its_place_back(self):
        worker = self.worker(profile(budget=1))
        with mock.patch.object(self.runner, "start", side_effect=OSError("x")):
            for _ in range(2):
                self.refused("start_failed", worker.start, "review")
        self.assertEqual(worker._runs, {})
        self.assertEqual(worker.status(worker.start("review")), "running")

    def test_duplicate_key_is_refused(self):
        bad, good = json.dumps({"verdict": "FAIL", "findings": []}), message(REVIEW)
        item = '"item": {"type": "agent_message", "text": %s}'
        one, two = item % json.dumps(bad), item % json.dumps(REVIEW)
        lines = {"item twice": '{"type": "item.completed", %s, %s}' % (one, two),
                 "text twice": '{"type": "item.completed", "item": {"type": "agent_message", "text": "a", "text": "b"}}',
                 "type twice": '{"type": "turn.failed", "type": "turn.completed"}',
                 "escaped key": '{"type": "turn.failed", "t\\u0079pe": "turn.completed"}',
                 "deep, in another event": '{"type": "x", "a": [{"b": 1, "b": 1}]}'}
        for name, line in lines.items():
            for output in (line, line + "\n" + good, good + "\n" + line):
                with self.subTest(name=name, output=output[:40]):
                    self.assertEqual(self.finish(output).status, "failed")

    def test_doubled_key_in_the_verdict_is_still_refused(self):
        good = message(REVIEW)
        item = '"item": {"type": "agent_message", "text": "a"}'
        lines = {"item": '{"type": "item.completed", %s, %s}' % (item, item),
                 "text": '{"type": "item.completed", "item": {"type": "agent_message", "text": "a", "text": "b"}}',
                 "item type": '{"type": "item.completed", "item": {"type": "reasoning", "type": "agent_message", "text": "a"}}',
                 "failure": '{"type": "turn.failed", "a": 1, "a": 1}',
                 "error": '{"type": "error", "a": 1, "a": 1}',
                 "noise and verdict": '{"type": "turn.started", "type": "item.completed", %s}' % item,
                 "noise twice": '{"type": "turn.started", "type": "turn.started"}',
                 "escaped type": '{"type": "turn.started", "t\\u0079pe": "item.completed", %s}' % item,
                 "unknown event": '{"type": "x", "a": 1, "a": 1}',
                 "no type": '{"a": 1, "a": 1}',
                 "type is no text": '{"type": ["turn.started"], "a": 1, "a": 1}',
                 "type only deeper": '{"b": {"type": "turn.started"}, "a": 1, "a": 1}',
                 "a list": '[["type", "turn.started"], {"a": 1, "a": 1}]',
                 "cut off": '{"type": "turn.started", "a": {"b": 1, "b": 1}',
                 "too deep": '{"type": "turn.started", "a": {"b": 1, "b": 1}, "c": ' + "[" * 200_000}
        for name, line in lines.items():
            for output in (line, line + "\n" + good, good + "\n" + line):
                with self.subTest(name=name, output=output[:40]):
                    self.assertEqual(self.finish(output).status, "failed")

    def test_doubled_key_in_a_noise_line_is_skipped(self):
        good = message(REVIEW)
        self.assertEqual({"thread.started", "turn.started", "turn.completed", "item.started", "item.updated"},
                         cr.NOISE_EVENTS)  # a closed list: none of them is read as an answer or a failure
        for kind in sorted(cr.NOISE_EVENTS):
            for line in ('{"type": "%s", "a": 1, "a": 2}' % kind, '{"type": "%s", "a": [{"b": 1, "b": 1}]}' % kind):
                for output in (line + "\n" + good, good + "\n" + line, line + "\n" + good + "\n" + line):
                    with self.subTest(kind=kind, output=output[:40]):
                        result = self.finish(output)
                        self.assertEqual(("completed", REVIEW), (result.status, result.summary))
                with self.subTest(kind=kind, alone=line[:40]):  # read like the event without the doubled key
                    alone, plain = self.finish(line), self.finish('{"type": "%s"}' % kind)
                    self.assertEqual((plain.status, plain.summary), (alone.status, alone.summary))
                    self.assertEqual("", alone.summary)

    def test_missing_work_root_refused(self):
        self.start_refused("work_root_missing", work_root=self.base / "absent")
        self.start_refused("work_root_missing", work_root=self.file)

    def test_linked_work_root_refused(self):
        link(self.root, self.base / "alias")
        self.start_refused("work_root_escape", work_root=self.base / "alias")

    def test_uncreatable_work_folder_refused(self):
        with mock.patch.object(cr.tempfile, "mkdtemp", side_effect=PermissionError("x")):
            self.start_refused("work_folder_failed")

    def test_work_root_in_stage_refused(self):
        (self.stage / "sub").mkdir()
        for root in (self.stage, self.stage / "sub"):
            with self.subTest(root=root):
                self.start_refused("work_root_in_stage", work_root=root)

    def test_program_in_stage_refused(self):
        self.start_refused("exe_in_stage", exe=str(self.stage / "codex.exe"))

    def test_codex_home_in_stage_refused(self):
        self.start_refused("codex_home_in_stage", environ={"CODEX_HOME": str(self.stage / "ch")})
        self.start_refused("codex_home_in_stage", home=self.stage)

    def test_work_root_in_codex_home_refused(self):
        self.start_refused("work_root_in_codex_home", environ={"CODEX_HOME": str(self.root)})

    @unittest.skipUnless(os.name == "nt", "Windows path forms")
    def test_other_windows_path_forms_refused(self):
        inside = self.stage / "codex.exe"
        inside.write_text("x", encoding="utf-8")
        for name, code, path in (("exe", "command_not_absolute", inside), ("stage", "stage_not_absolute", self.stage),
                                 ("work_root", "work_root_not_absolute", self.stage),
                                 ("home", "home_not_absolute", self.stage)):
            for form, text in forms(path).items():
                with self.subTest(name=name, form=form):
                    self.refused(code, self.worker, **{name: text})

    @unittest.skipUnless(os.name == "nt", "Windows path forms")
    def test_other_windows_forms_of_codex_home_refused(self):
        for form, text in forms(self.stage).items():
            with self.subTest(form=form):
                self.start_refused("codex_home_not_absolute", environ={"CODEX_HOME": text})

    @unittest.skipUnless(os.name == "nt", "Windows path forms")
    def test_link_that_leads_out_of_the_drive_form_refused(self):
        real = os.path.realpath
        for name, code in (("exe", "command_not_absolute"), ("stage", "stage_not_absolute"),
                           ("work_root", "work_root_not_absolute"), ("home", "codex_home_not_absolute")):
            path = str(self.base / f"link-{name}")
            with self.subTest(name=name), mock.patch.object(
                    cr.os.path, "realpath",
                    lambda p, path=path, **kw: r"\\server\share\x" if str(p).startswith(path) else real(p, **kw)):
                self.start_refused(code, **{name: path})

    @unittest.skipUnless(os.name == "nt", "Windows path forms")
    def test_drive_forms_of_a_stage_program_are_seen_as_inside(self):
        (self.stage / "codex.exe").write_text("x", encoding="utf-8")
        link(self.stage, self.base / "alias")
        stage = str(self.stage)
        for text in (stage.upper() + "\\CODEX.EXE", stage.replace("\\", "/") + "/codex.exe",
                     str(self.base) + "\\work\\..\\stage\\codex.exe", stage + ".\\codex.exe", stage + "\\codex.exe. ",
                     str(self.base / "alias" / "codex.exe")):
            with self.subTest(text=text[len(str(self.base)):]):
                self.start_refused("exe_in_stage", exe=text)

    # exe, work root and CODEX_HOME: refusal code for a form, refusal code for the stage
    INPUTS = {"exe": ("command_not_absolute", "exe_in_stage"),
              "work_root": ("work_root_not_absolute", "work_root_in_stage"),
              "CODEX_HOME": ("codex_home_not_absolute", "codex_home_in_stage")}

    def given(self, name, text):
        return {"environ": {name: str(text)}} if name == "CODEX_HOME" else {name: str(text)}

    def way_refused(self, code, name, text):
        """Refused by the constructor or by start(), with nothing started or left behind."""
        self.refused(code, lambda: self.worker(**self.given(name, text)).start("review"))
        self.assertEqual((self.runner.starts, os.listdir(self.root)), ([], []))

    def test_every_way_that_touches_the_stage_is_refused(self):
        out = self.base / "outside"
        for folder in (out / "place", self.stage / "longfoldername" / "place"):
            folder.mkdir(parents=True)
        sub = self.stage / "longfoldername"
        link(out, self.stage / "lnk")                      # in the stage, leads out
        link(self.stage, self.base / "to-stage")           # outside, leads into the stage
        link(sub, self.base / "to-sub")
        link(out, sub / "lnk")
        link(self.stage / "lnk", self.base / "to-lnk")     # outside, through the stage, out again
        link(self.base / "to-lnk", self.base / "to-to-lnk")
        ways = {"plain": sub / "place", "stage itself": self.stage, "missing tail": self.stage / "no" / "place",
                "link in the stage leads out": self.stage / "lnk" / "place",
                "link in the stage as last part": self.stage / "lnk",
                "link leads into the stage": self.base / "to-stage" / "longfoldername" / "place",
                "link into the stage, then out": self.base / "to-stage" / "lnk" / "place",
                "link below the stage, then out": self.base / "to-sub" / "lnk" / "place",
                "link to a link in the stage": self.base / "to-lnk" / "place",
                "two links to a link in the stage": self.base / "to-to-lnk" / "place",
                "dots": f"{self.root}{os.sep}..{os.sep}stage{os.sep}lnk{os.sep}place"}
        if os.name == "nt":
            ways["letter case"] = str(sub / "place").swapcase()
            ways["letter case, link leads out"] = str(self.stage / "lnk" / "place").swapcase()
            ways["short name"] = short(sub / "place")
            ways["short name, link leads out"] = short(sub) + "\\lnk\\place"
        for name, (form_code, stage_code) in self.INPUTS.items():
            for way, text in ways.items():
                with self.subTest(name=name, way=way):
                    self.way_refused(stage_code, name, text)
            closed = {"relative": os.path.join("..", "stage", "place")}
            if os.name == "nt":
                for way in ("plain", "link in the stage leads out"):
                    closed.update({f"{way}, {form}": text for form, text in forms(ways[way]).items()})
            for way, text in closed.items():
                with self.subTest(name=name, way=way):
                    self.way_refused(form_code, name, text)

    def test_volume_guid_path_is_refused(self):
        out, alias = self.base / "outside", self.base / "alias"
        (out / "place").mkdir(parents=True)
        link(out, alias)
        guid = "Volume{0b1c2d3e-0000-0000-0000-100000000000}\\outside"
        targets = ["\\\\?\\" + guid, "\\??\\" + guid, "\\\\?\\UNC\\server\\share", "\\\\?\\GLOBALROOT\\Device\\x",
                   "\\\\?\\C:outside", "\\\\?\\C:\\outside:stream", "\\\\?\\"]
        real = os.readlink
        for target in targets:
            for name, (form_code, _stage_code) in self.INPUTS.items():
                with self.subTest(target=target, name=name), mock.patch.object(
                        cr.os, "readlink", lambda p, target=target: target if str(p) == str(alias) else real(p)):
                    self.way_refused(form_code, name, alias / "place")

    def test_unreadable_part_of_the_way_refused(self):
        place = self.base / "locked" / "place"
        place.mkdir(parents=True)
        real = {"samefile": os.path.samefile, "lstat": os.lstat}
        for call, owner in (("samefile", cr.os.path), ("lstat", cr.os)):
            def denied(path, *args, call=call, **kw):
                if str(path) == str(place.parent):
                    raise PermissionError("x")
                return real[call](path, *args, **kw)
            for name, (_form, code) in self.INPUTS.items():
                with self.subTest(call=call, name=name), \
                        mock.patch.object(cr.os.path, "realpath", os.path.abspath), \
                        mock.patch.object(owner, call, denied):
                    self.way_refused(code, name, place)

    def test_path_error_is_a_named_failure(self):
        real, folder = os.path.realpath, self.base / "way"
        place, turn = folder / "target", folder / "turn"
        place.mkdir(parents=True)
        link(place, turn)
        # The folder is met first as a step of the way, then as the folder that the link stands in.
        for at, given, owner, count in (("the path", place, place, 1), ("the link", turn, folder, 2)):
            for error in (OSError("x"), ValueError("x")):
                for name, (form, _code) in self.INPUTS.items():
                    calls = []

                    def broken(path, *args, owner=owner, count=count, error=error, calls=calls, **kw):
                        if str(path) == str(owner):
                            calls.append(path)
                            if len(calls) == count:
                                raise error
                        return real(path, *args, **kw)
                    with self.subTest(at=at, name=name, error=type(error).__name__), \
                            mock.patch.object(cr.os.path, "realpath", broken):
                        self.way_refused(form, name, given)
                        self.assertEqual(count, len(calls))

    def test_stage_is_known_by_the_file_system_too(self):
        # As with a mapped drive: no text says that this folder is the stage.
        place = self.base / "mapped" / "place"
        place.mkdir(parents=True)
        real = os.path.samefile
        for name, (_form, code) in self.INPUTS.items():
            with self.subTest(name=name), mock.patch.object(
                    cr.os.path, "samefile", lambda a, b: str(a) == str(place.parent) or real(a, b)):
                self.way_refused(code, name, place)

    def test_drive_mapped_below_the_stage_refused(self):
        # As with subst: no folder on the way is the stage itself or a link, only the resolved text tells.
        mapped, sub = self.base / "mapped", self.stage / "sub"
        for folder in (mapped / "place", sub / "place"):
            folder.mkdir(parents=True)
        real = os.path.realpath

        def resolved(path, **kw):
            return real(str(path).replace(str(mapped), str(sub)), **kw)
        for name, (_form, code) in self.INPUTS.items():
            with self.subTest(name=name), mock.patch.object(cr.os.path, "realpath", resolved):
                self.way_refused(code, name, mapped / "place")

    def test_missing_stage_refused(self):
        for stage in (self.base / "absent", self.file):
            with self.subTest(stage=stage.name):
                self.start_refused("stage_missing", stage=stage)

    def test_program_gets_the_resolved_paths_also_when_a_link_is_turned(self):
        good, bad, alias = self.base / "good", self.base / "bad", self.base / "alias"
        good.mkdir()
        bad.mkdir()
        link(good, alias)

        def turn(_folder):
            alias.rmdir() if os.name == "nt" else alias.unlink()
            link(bad, alias)

        self.runner.before_spawn = turn
        self.worker(exe=str(alias / "codex.exe"), environ={"CODEX_HOME": str(alias)}).start("review")
        argv, cwd, env, _stdin = self.runner.starts[0]
        self.assertEqual((argv[0], env["CODEX_HOME"]), (str(good / "codex.exe"), str(good)))
        self.assertEqual((os.path.dirname(cwd), argv[argv.index("-C") + 1]), (str(self.root), cwd))

    def test_codex_home_is_found_in_any_key_case(self):
        for key in ("Codex_Home", "codex_home", "CODEX_HOMe"):
            with self.subTest(key=key):
                self.start_refused("codex_home_in_stage", environ={key: str(self.stage / "ch")})
                self.start_refused("work_root_in_codex_home", environ={key: str(self.root)})

    def test_two_spellings_of_codex_home_refused(self):
        for first in (str(self.home), ""):
            with self.subTest(first=first):
                self.start_refused("codex_home_repeated",
                                   environ={"CODEX_HOME": first, "Codex_Home": str(self.home)})

    def test_codex_home_that_is_not_absolute_refused(self):
        for value in (r"..\..\stage\ch", "../../stage/ch", "ch", ".", " ", "~/.codex", str(self.home) + "\0"):
            with self.subTest(value=value):
                self.start_refused("codex_home_not_absolute", environ={"CODEX_HOME": value})

    def test_program_gets_exactly_the_checked_codex_home(self):
        default = str(self.home / ".codex")
        link(self.home, self.base / "alias")
        for environ, want in (({}, default), ({"CODEX_HOME": ""}, default),
                              ({"Codex_Home": str(self.home)}, str(self.home)),
                              ({"CODEX_HOME": str(self.base / "alias")}, str(self.home))):
            with self.subTest(environ=list(environ)):
                self.worker(environ=environ).start("review")
                env = self.runner.starts[-1][2]
                self.assertEqual([(k, v) for k, v in env.items() if k.upper() == "CODEX_HOME"],
                                 [("CODEX_HOME", want)])

    def test_profile_tools_of_other_type_refused(self):
        for tools in (["Read"], ("Read",), "Read", None, 3, {"Read": 1}):
            with self.subTest(tools=tools):
                self.refused("profile_tools", self.worker,
                             AgentProfile("reviewer", tools, frozenset({"."}), False, 5, 2))
        self.worker(AgentProfile("reviewer", {"Read"}, frozenset({"."}), False, 5, 2))

    def test_folder_changed_before_spawn_refused(self):
        other = self.base / "other"
        other.mkdir()

        def swap(folder):
            folder.rmdir()
            link(other, folder)

        for name, change in (("file", lambda f: (f / "AGENTS.md").write_text("x", encoding="utf-8")),
                             ("gone", lambda f: f.rmdir())):
            with self.subTest(name=name):
                self.runner.before_spawn = change
                self.start_refused("work_folder_changed")
        self.runner.before_spawn = swap
        self.refused("work_folder_changed", self.worker().start, "review")
        self.assertEqual(self.runner.starts, [])

    def test_runner_error_is_a_typed_refusal(self):
        self.runner.before_spawn = mock.Mock(side_effect=OSError("secret path"))
        self.start_refused("start_failed")

    def test_unknown_run_refused(self):
        worker = self.worker()
        for fn in (worker.status, worker.stop, worker.collect):
            for run_id in ("codex-reviewer-1", None, []):
                with self.subTest(fn=fn.__name__, run_id=run_id):
                    self.refused("unknown_run", fn, run_id)

    def test_collect_while_running_refused(self):
        worker = self.worker()
        run_id = worker.start("review")
        self.assertEqual(worker.status(run_id), "running")
        self.refused("run_still_running", worker.collect, run_id)
        self.assertTrue(os.path.isdir(self.runner.starts[0][1]))

    # --- command, folder, environment

    def test_command_is_read_only_and_never_asks(self):
        prompt = "--dangerously-bypass-approvals-and-sandbox\nreview"
        self.worker().start(prompt)
        argv, cwd, _env, stdin = self.runner.starts[0]
        self.assertEqual(stdin, prompt)
        features = [t for f in CODEX_DISABLED_FEATURES for t in ("--disable", f)]
        self.assertEqual(argv, [
            self.exe, "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
            "--skip-git-repo-check", "-s", "read-only", "-C", cwd, "-m", "gpt-6.2-sol",
            "-c", "approval_policy=never", "-c", "forced_login_method=chatgpt", "-c", "web_search=disabled",
            "-c", "windows.sandbox=mxc", "-c", "model_reasoning_effort=medium", *features, "-"])

    def test_every_shell_feature_is_disabled(self):
        self.worker().start("review")
        argv = self.runner.starts[0][0]
        disabled = [argv[i + 1] for i, token in enumerate(argv) if token == "--disable"]
        self.assertEqual(disabled, list(CODEX_DISABLED_FEATURES))
        self.assertLessEqual({"shell_tool", "unified_exec"}, set(disabled))
        self.assertNotIn("--enable", argv)

    def test_work_folder_is_empty_and_not_the_stage(self):
        worker = self.worker()
        worker.start("one")
        worker.start("two")
        folders = [Path(start[1]) for start in self.runner.starts]
        self.assertEqual(self.runner.seen, [[], []])
        self.assertNotEqual(*folders)
        for folder in folders:
            self.assertEqual(folder.parent, self.root)
            self.assertFalse(folder.is_relative_to(self.stage))
        self.assertEqual(os.listdir(self.stage), ["app.py"])

    def test_work_folder_is_removed_after_the_run(self):
        self.finish(message(REVIEW))
        self.assertEqual(os.listdir(self.root), [])

    def test_environment_has_no_keys(self):
        secrets = {"OPENAI_API_KEY": "sk-1", "codex_api_key": "sk-2", "ANTHROPIC_API_KEY": "sk-3",
                   "OPENAI_BASE_URL": "sk-4", "GITHUB_TOKEN": "sk-5", "HTTPS_PROXY": "sk-6", "NODE_OPTIONS": "sk-7"}
        self.worker(environ={**self.environ, **secrets}).start("review")
        _argv, cwd, env, _stdin = self.runner.starts[0]
        self.assertFalse({k.upper() for k in secrets} & {k.upper() for k in env})
        self.assertFalse([v for v in env.values() if "sk-" in v or str(self.stage) in v])
        self.assertEqual([env[k] for k in ("TEMP", "TMP", "TMPDIR")], [cwd] * 3)

    # --- result

    def test_output_cap(self):
        line = message(REVIEW)
        at_cap = self.finish("x" * (cr.OUTPUT_LIMIT - len(line) - 1) + "\n" + line)
        self.assertEqual((at_cap.status, at_cap.summary), ("completed", REVIEW))
        over = self.finish("x" * (cr.OUTPUT_LIMIT - len(line)) + "\n" + line)
        self.assertEqual((over.status, over.summary), ("failed", "worker output is over the cap"))

    def test_long_answer_is_not_cut(self):
        text = "r" * 50_000
        self.assertEqual(self.finish(message(text)).summary, text)

    def test_stop_ends_program(self):
        worker = self.worker()
        run_id = worker.start("review")
        self.runner.out[0] = message(REVIEW)
        worker.stop(run_id)
        self.assertEqual(self.runner.kills, [0])
        self.assertEqual(worker.status(run_id), "stopped")
        self.runner.codes[0] = 0  # a clean exit code does not turn a stopped run into a review
        result = worker.collect(run_id)
        self.assertEqual((result.status, result.summary), ("failed", "worker was stopped before it finished"))
        self.assertEqual(os.listdir(self.root), [])

    def test_stop_kills_once_and_only_a_running_program(self):
        worker = self.worker()
        run_id = worker.start("review")
        worker.stop(run_id)
        self.runner.codes[0] = None  # still dying
        worker.stop(run_id)
        self.assertEqual(self.runner.kills, [0])
        self.runner.next_code = 0
        worker.stop(worker.start("review"))
        self.assertEqual(self.runner.kills, [0])

    def test_stop_waits_for_the_end_and_removes_the_folder(self):
        worker = self.worker()
        run_id = worker.start("review")
        self.runner.dying = 3
        worker.stop(run_id)
        self.assertEqual(self.sleeps, [cr.STOP_POLL_S] * 3)
        self.assertEqual(os.listdir(self.root), [])
        self.assertEqual(worker.collect(run_id).status, "failed")

    def test_stop_wait_is_bounded_and_a_later_call_cleans(self):
        for later in ("stop", "collect"):
            with self.subTest(later=later):
                self.sleeps.clear()
                worker = self.worker()
                run_id = worker.start("review")
                self.runner.dying = cr.STOP_POLLS + 1
                worker.stop(run_id)
                self.assertEqual(len(self.sleeps), cr.STOP_POLLS)
                self.refused("run_still_running", worker.collect, run_id)
                self.assertEqual(len(os.listdir(self.root)), 1)
                getattr(worker, later)(run_id)
                self.assertEqual(os.listdir(self.root), [])

    def test_bad_exit_or_failure_event_fails(self):
        self.assertEqual(self.finish(message(REVIEW), code=1).status, "failed")
        for kind in ("turn.failed", "error"):
            with self.subTest(kind=kind):
                self.assertEqual(self.finish(message(REVIEW) + "\n" + json.dumps({"type": kind})).status, "failed")

    def test_neg_too_deep_line_is_a_failed_review(self):
        for deep in ("[" * 100_000, '{"type":"turn.failed","a":' * 100_000):
            for output in (deep, deep + "\n" + message(REVIEW), message(REVIEW) + "\n" + deep):
                with self.subTest(start=output[:30], end=output[-10:]):
                    self.assertEqual(self.finish(output).status, "failed")

    def test_neg_failed_then_good_stays_failed(self):
        noise = '{"type":"%s","a":1,"a":2}' % sorted(cr.NOISE_EVENTS)[0]
        self.assertEqual(self.finish(noise + "\n" + message(REVIEW)).status, "completed")  # noise alone is no failure
        for bad in ('{"type":"turn.failed"}', '{"type":"error"}', '{"type":"item.completed","a":1,"a":2}', "[" * 100_000):
            for later in (message(REVIEW), noise + "\n" + message(REVIEW)):
                with self.subTest(bad=bad[:40], later=later[:30]):
                    self.assertEqual(self.finish(bad + "\n" + later).status, "failed")

    def test_neg_a_failed_review_stays_failed_after_a_plain_or_blank_line(self):
        for bad in ('{"type":"turn.failed"}', '{"type":"error"}', '{"type":"item.completed","a":1,"a":2}', "[" * 100_000,
                    "9" * 5000, "[]", "warning: {", '{"type":"turn.failed\ufffd"}'):
            for later in ("not json", "", " \t ", "\r"):
                for output in (f"{bad}\n{later}\n{message(REVIEW)}", f"{message(REVIEW)}\n{bad}\n{later}"):
                    with self.subTest(bad=bad[:40], later=later, start=output[:30]):
                        self.assertEqual(self.finish(output).status, "failed")

    def test_neg_an_unreadable_event_line_is_a_failed_review(self):
        event = '{"type":"turn.failed"}'
        bad = {"long number": '{"type":"turn.failed","n":' + "9" * 5000 + "}", "cut": '{"type":"turn.failed","error":{"mess',
               "brace only": "{", "two on a line": event + event, "two with a return": event + "\r" + message(REVIEW),
               "text behind": event + " end", "single quotes": "{'type':'turn.failed'}", "last comma": '{"type":"turn.failed",}',
               "raw control": '{"type":"turn.failed","m":"a\x01b"}'}
        for mark in ("\ufeff", "\ufffd", "\x00", "\x1e", "\u200b", "\xa0", " \t\ufeff "):
            bad[f"mark {mark!a}"] = mark + event
        for mark in ("\x1b[0m", "\x1b[1;31m", "\x9b0m", "\x1b(B", "\x1b]0;title\x07", "\x1b]0;title\x1b\\", "\ufeff\x1b[2K "):
            bad[f"sequence {mark!a}"] = mark + event
            bad[f"sequence {mark!a}, brace only"] = mark + "{"
        for text in ("warning: ", "\x1b[33mwarning:\x1b[0m ", "\u8b66\u544a ", "2027-01-01T00:00:00Z ERROR ", "data:", "[", "x\x1b[",
                     "\x1b]0;", "{} ", "a { b "):
            bad[f"text {text!a}"] = text + event
        bad |= {"text, other key first": 'warning: {"n":1,"type":"turn.failed"}', "text, cut": 'warning: {"type":"turn.fa',
                "text, single quotes": "warning: {'type':'turn.failed'}", "text, blank in the brace": 'warning: { \t"type":"error"}',
                "text, colour in the brace": 'warning: {\x1b[34m"type"\x1b[0m:"error"}', "text, escaped": "warning: " + json.dumps(event),
                "text, escape before the quote": 'warning: {\x1b"type":"error"}'}
        for name, line in bad.items():
            for output in (line, line + "\n" + message(REVIEW), message(REVIEW) + "\r\n" + line):
                with self.subTest(name=name, end=output[-10:]):
                    self.assertEqual(self.finish(output).status, "failed")
                    self.assertEqual(self.gate(self.worker()).outcome, "review_failed")
            with self.subTest(name=name, code=1):  # it got as far as an event, so its arguments were fine
                self.assertNotIn(ARGUMENTS_REFUSED, self.finish(line, code=1).evidence)

    def test_neg_a_readable_list_or_string_that_holds_an_event_is_a_failed_review(self):
        event = '{"type":"turn.failed"}'
        for line in (f"[{event}]", f"[1, [{event}]]", json.dumps(event)):
            for output in (line + "\n" + message(REVIEW), message(REVIEW) + "\n" + line):
                with self.subTest(line=line, end=output[-10:]):
                    self.assertEqual(self.finish(output).status, "failed")

    def never_a_pass(self, lines):
        for name, line in lines.items():
            for output in (line + "\n" + message(REVIEW), message(REVIEW) + "\r\n" + line):
                with self.subTest(name=name, start=output[:30]):
                    self.assertEqual(self.finish(output).status, "failed")
                    self.assertEqual(self.gate(self.worker()).outcome, "review_failed")

    def test_neg_no_line_of_the_review_rounds_is_ever_a_pass(self):
        event, hidden = '{"type":"turn.failed"}', r'"\u007b\u0022type\u0022:\u0022error\u0022}"'
        self.never_a_pass({
            "1 long number": '{"type":"turn.failed","n":' + "9" * 5000 + "}", "1 cut": '{"type":"turn.failed","error":{"mess',
            "1 BOM": "\ufeff" + event, "2 colour": "\x1b[0m" + event, "2 text": "warning: " + event, "2 script": "\u8b66\u544a {",
            "F1 U+034F": 'warning: {\u034f"type":"turn.failed"}', "F1 U+FE0F": 'warning: {\ufe0f"type":"turn.failed"}',
            "F2 quote in CSI": 'warning: {\x1b[1"q"type":"error"}', "F2 lone escape": 'x {\x1b["type":"turn.failed"}',
            "F3 broken first": 'warning: {broken:1,"type":"turn.failed"}',
            "F4 string": hidden, "F4 list": f"[1, [{hidden}]]", "F4 text": "warning: " + hidden, "F5 glyph": "\ue0b0 {"})

    def test_neg_a_text_line_with_a_brace_fails(self):
        self.never_a_pass({line: line for line in (
            "warning: {", "{", "a } b {", 'set {name} to "x"', "\xe7\u0131kt\u0131 {x}", "\ufeffnot json {", "\x1b[33m\u8b66\u544a\x1b[0m {",
            "\u0443\u0432\u0430\u0433\u0430 {")})

    def test_neg_a_text_line_with_an_escape_or_undecodable_text_fails(self):
        self.never_a_pass({line: line for line in (
            r"warning: \u007b", r"\x7b", r"a \u", r"a \x", "warning \ufffd", "\ufffd", b"caf\xe9".decode("utf-8", "replace"))})

    def test_neg_json_that_is_no_object_fails(self):
        self.never_a_pass({line[:20]: line for line in (
            "[]", "[1]", '"text"', '""', "7", "-1.5e3", "true", "false", "null", " null ", "NaN", "9" * 5000, "[" + "9" * 5000 + "]")})

    def undecodable(self, *lines):
        """Each line as the runner hands it over, one bad byte or more in it; never a pass."""
        decoded = {repr(line): line.decode("utf-8", "replace") for line in lines}
        for line in decoded.values():
            self.assertIn("\ufffd", line)
            self.assertIs(type(json.loads(line)), dict)
        self.never_a_pass(decoded)

    def test_neg_a_bad_byte_in_the_type_value_fails(self):
        self.undecodable(b'{"type":"turn.fail\xffed"}', b'{"type":"\xfferror"}', b'{"type":"error\xc3"}', b'{"type":"turn.started\xff"}',
                         b'{"type":["turn.failed\xff"]}', b'{"type":"turn.started\xff","a":1,"a":2}')

    def test_neg_a_bad_byte_in_a_key_fails(self):
        self.undecodable(
            b'{"ty\xffpe":"turn.failed"}', b'{"type\xff":"turn.failed","type":"turn.started"}',
            b'{"type":"item.completed","it\xffem":{"type":"agent_message","text":"no"}}',
            b'{"type":"item.completed","item":{"ty\xffpe":"agent_message","text":"no"}}',
            b'{"type":"item.completed","item":{"type":"agent_message","te\xffxt":"no"}}',
            b'{"type":"item.completed","item":{"type":"reasoning","a":[1,[{"b":{"\xff":1}}]]}}',
            b'{"type":"turn.completed","usage":[{"\xff":1}]}',
            b'{"ty\xffpe":"turn.failed","type":"turn.started","a":1,"a":2}', b'{"type":"turn.started","a":{"\xff":1},"a":2}')

    def test_neg_a_bad_byte_in_the_item_type_fails(self):
        self.undecodable(
            b'{"type":"item.completed","item":{"type":"agent_mess\xffage","text":"no"}}', b'{"type":"item.started","item":{"type":"\xff"}}',
            b'{"type":"item.completed","item":{"type":["err\xffor"]}}',
            b'{"type":"item.started","item":{"type":"err\xffor"},"item":{"type":"reasoning"}}')

    def test_neg_an_unknown_event_with_a_bad_byte_fails(self):
        self.undecodable(b'{"type":"turn.aborted","message":"caf\xe9"}', b'{"message":"caf\xe9"}', b'{"type":null,"message":"caf\xe9"}',
                         b'{"type":7,"message":"caf\xe9"}', b'{"type":{"type":"error"},"message":"caf\xe9"}',
                         b'{"type":"Turn.started","message":"caf\xe9"}', b'{"type":"item.completed ","message":"caf\xe9"}')
        self.assertTrue(cr._bad_name('{"type":"turn.started","text":"\ufffd"'))  # a line it cannot read is not trusted

    def test_an_answer_that_quotes_the_replacement_character_passes(self):
        answer = REVIEW + " \ufffd"
        quoting = json.dumps({"type": "item.completed", "item": {"id": "\ufffd", "type": "agent_message", "text": answer}},
                             ensure_ascii=False)
        self.assertIn("\ufffd", quoting)
        others = [json.dumps({"type": kind, "item": {"type": "reasoning", "text": "\ufffd", "list": ["\ufffd", {"type": "\ufffd"}]}},
                             ensure_ascii=False) for kind in (*sorted(cr.NOISE_EVENTS), "item.completed")]
        others += ['{"type":"turn.started","a":"\ufffd","a":2}', '{"type":"item.completed","item":"\ufffd"}',
                   '{"type":"new.event","text":"a clean line"}']
        for other in others:
            with self.subTest(other=other):
                result = self.finish(f"{other}\n{quoting}\n{other}")
                self.assertEqual((result.status, result.summary), ("completed", answer))

    def test_a_plain_text_line_without_a_brace_is_skipped(self):
        for line in ("", " \t ", "\r", "\xa0", "not json", "Reading prompt from stdin...", "\u8b66\u544a", "a } b", "[1, 2", "null and more",
                     r"C:\temp\new", "\ufeff", "\x1b[0m", "\x1b[0mtext", "\ue0b0 prompt"):
            for output in (line + "\n" + message(REVIEW), message(REVIEW) + "\n" + line):
                with self.subTest(line=line, start=output[:30]):
                    result = self.finish(output)
                    self.assertEqual((result.status, result.summary), ("completed", REVIEW))

    def test_odd_events_are_skipped(self):
        for line in ("{}", '{"type":"item.completed","item":3}', '{"type":"item.completed","item":{"type":"agent_message","text":5}}',
                     '{"type":"item.completed","item":{"type":"reasoning","text":"no"}}',
                     '{"type":"item.started","item":{"type":"agent_message","text":"no"}}'):
            with self.subTest(line=line[:40]):
                result = self.finish(message(REVIEW) + "\n" + line)
                self.assertEqual((result.status, result.summary), ("completed", REVIEW))

    def test_a_good_review_still_passes(self):
        text = REVIEW + " \ufffd { \\u007b \\x7b \x1b[0m"  # inside an event these are only text
        for answer in (REVIEW, text):
            events = ['{"type":"thread.started","thread_id":"t"}', '{"type":"turn.started"}', message(answer),
                      '{"type":"turn.completed","usage":{"input_tokens":1}}', ""]
            for end in ("\n", "\r\n"):
                with self.subTest(answer=answer[-10:], end=end):
                    result = self.finish(end.join(events))
                    self.assertEqual((result.status, result.summary), ("completed", answer))

    def test_last_answer_wins_also_with_a_unicode_line_separator(self):
        last = "b\u2028c\x85d"
        self.assertEqual(self.finish(message("a") + "\r\n" + message(last)).summary, last)

    # --- the gate that will use it

    def gate(self, worker):
        return review_slice(writer="claude", reviewer="codex", worker=worker, checks=[GREEN], regression=PASSED,
                            brief="brief", spec="spec", diff="diff --git a/a.py b/a.py\n+x = 1\n", revisions=0,
                            sessions_used=0, session_cap=10, max_polls=3, sleep=lambda s: None)

    def test_review_slice_accepts_this_worker(self):
        worker = self.worker()
        self.assertIsInstance(worker, Worker)
        self.runner.next_code, self.runner.next_out = 0, message(REVIEW)
        accepted = self.gate(worker)
        self.assertEqual(accepted.outcome, "accepted")
        self.assertIn("+x = 1", self.runner.starts[0][3])
        self.runner.next_code = None  # never ends: the gate stops it and gets no review
        self.assertEqual(self.gate(worker).outcome, "review_failed")
        self.assertEqual(self.runner.kills, [1])
        self.assertEqual(os.listdir(self.root), [])

    def test_gate_leaves_no_folder_when_the_program_dies_slowly(self):
        for dying in (5, cr.STOP_POLLS + 5):  # ends in the first stop, or only in the gate's second one
            with self.subTest(dying=dying):
                self.runner.dying = dying
                self.assertEqual(self.gate(self.worker()).outcome, "review_failed")
                self.assertEqual(os.listdir(self.root), [])

    # --- a program that refuses its arguments

    def test_neg_web_search_is_disabled_in_every_codex_command(self):
        settings = {}
        for path in sorted(JARVIS.rglob("*.py")):
            for function in codex_builders(path.read_text(encoding="utf-8")):
                name = path.relative_to(JARVIS.parent).with_suffix("").as_posix().replace("/", ".")
                settings[f"{name}.{function.name}"] = web_search_settings(function, vars(importlib.import_module(name)))
        self.assertLessEqual({"jarvis.codex._complete", "jarvis.workers.codex.build_argv",
                              "jarvis.workers.codex_review.build_argv"}, set(settings))
        for name, found in settings.items():
            self.assertEqual(found, {"web_search=disabled"}, name)

    def test_the_source_reader_finds_a_command_without_the_setting(self):
        source = 'def new(exe):\n    return [exe, "exec", "--json", "-c", {}]\n'
        for text, found in (('"x=1"', set()), ('"web_search=live"', {"web_search=live"}), ("OFF", {"web_search=disabled"})):
            with self.subTest(text=text):
                functions = codex_builders(source.format(text))
                self.assertEqual([f.name for f in functions], ["new"])
                self.assertEqual(web_search_settings(functions[0], {"OFF": "web_search=disabled"}), found)
        self.assertEqual(codex_builders('def other():\n    return ("auto", "exec")\n'), [])

    def test_the_source_reader_finds_a_split_command(self):
        for body in ('argv = [exe, "exec"]\n    argv += ["--json"]\n    return argv', 'return [exe, "exec"] + OPTIONS',
                     'return (find(), "exec")', 'return [exe, "exec", *OPTIONS]', 'return [exe, "exec", JSON]'):
            with self.subTest(body=body):
                self.assertEqual([f.name for f in codex_builders(f"def new(exe):\n    {body}\n")], ["new"])
        for body in ('return argv[:2] != [exe, "exec"]', 'return [exe, "exec"] == argv[:2]', 'return [exe, "execute"]'):
            with self.subTest(body=body):
                self.assertEqual(codex_builders(f"def other(exe, argv):\n    {body}\n"), [])

    def test_the_old_key_is_nowhere_in_jarvis(self):
        files = [p for p in JARVIS.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
        self.assertIn(Path(cr.__file__).resolve(), files)
        self.assertEqual([str(p) for p in files if b"web_search_mode" in p.read_bytes()], [])

    def test_neg_a_refused_argument_never_counts_as_a_review(self):
        for output in ("", REFUSAL, REVIEW.replace("{", " [", 1), "[" + message(REVIEW) + "]"):
            for code in (1, 2, -1):
                with self.subTest(output=output[:40], code=code):
                    self.runner.next_code, self.runner.next_out = code, output
                    decision = self.gate(self.worker())
                    self.assertEqual((decision.outcome, decision.reason), ("review_failed", ARGUMENTS_REFUSED))
                    self.assertEqual((decision.blocking, decision.logged, decision.sessions_used), ((), (), 1))
        self.assertEqual(os.listdir(self.root), [])

    def test_neg_no_second_start_with_fewer_switches(self):
        self.runner.next_code, self.runner.next_out = 1, REFUSAL
        self.gate(self.worker())
        self.assertEqual(len(self.runner.starts), 1)
        argv, folder = self.runner.starts[0][:2]
        self.assertEqual(argv, cr.build_argv(self.exe, folder))
        self.assertEqual([b for a, b in zip(argv, argv[1:]) if a == "--disable"], list(CODEX_DISABLED_FEATURES))
        self.assertIn("web_search=disabled", argv)

    def test_a_program_that_refuses_its_arguments_has_its_own_word(self):
        self.assertEqual(ARGUMENTS_REFUSED, "reviewer_arguments_refused")
        result = self.finish(REFUSAL, code=1)
        self.assertEqual((result.status, result.summary), ("failed", ""))
        self.assertEqual(result.evidence, ("exit_code=1", cr.UNVERIFIED, ARGUMENTS_REFUSED))
        decision = self.gate(self.worker())  # the program's own text goes nowhere
        self.assertEqual(decision.reason, ARGUMENTS_REFUSED)
        self.assertNotIn("web_search_mode", repr((result, decision)))

    def test_neg_the_word_is_not_given_when_the_program_got_further(self):
        for code, output in ((0, ""), (0, REFUSAL), (0, '[{"a":1,"a":2}]'), (1, '{"type":"thread.started"}'),
                             (1, REFUSAL + "\r\n  {\"type"),
                             (1, '{"type":"error","type":"x"}'), (1, message(REVIEW)), (1, "{}")):
            with self.subTest(code=code, output=output[:40]):
                self.assertEqual(self.finish(output, code=code).evidence, (f"exit_code={code}", cr.UNVERIFIED))
                self.assertNotEqual(self.gate(self.worker()).reason, ARGUMENTS_REFUSED)

    def test_neg_a_stopped_or_too_long_run_does_not_get_the_word(self):
        self.runner.next_code, self.runner.next_out = None, ""
        self.assertEqual(self.gate(self.worker()).reason, "reviewer_failed")
        self.assertEqual(self.runner.kills, [0])
        with mock.patch.object(cr, "OUTPUT_LIMIT", 10):
            self.assertNotIn(ARGUMENTS_REFUSED, self.finish(REFUSAL, code=1).evidence)

    def test_neg_the_gate_takes_the_word_only_from_a_failed_result(self):
        cases = (("completed", REVIEW, (ARGUMENTS_REFUSED,), ("accepted", "")),
                 ("partial", "", (ARGUMENTS_REFUSED,), ("review_failed", "reviewer_partial")),
                 ("failed", "", ("exit_code=1",), ("review_failed", "reviewer_failed")),
                 ("failed", "", None, ("review_failed", "reviewer_failed")),
                 ("failed", "", ARGUMENTS_REFUSED + " and more", ("review_failed", "reviewer_failed")))
        for status, summary, evidence, expected in cases:
            with self.subTest(status=status, evidence=evidence):
                self.runner.next_code, self.runner.next_out = 0, ""
                worker = self.worker()
                result = WorkerResult(status=status, summary=summary, changed_files=(), evidence=evidence)
                with mock.patch.object(worker, "collect", return_value=result):
                    decision = self.gate(worker)
                self.assertEqual((decision.outcome, decision.reason), expected)


if __name__ == "__main__":
    unittest.main()
