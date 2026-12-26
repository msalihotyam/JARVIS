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
from jarvis.work_review import review_slice
from jarvis.workers import codex_review as cr
from jarvis.workers.base import AgentProfile, Worker

GREEN = CheckResult(("python", "-m", "unittest"), "unittest", 0, 1.0, "OK", "", False, False)
PASSED = RegressionVerdict(True, frozenset(), ())
REVIEW = json.dumps({"verdict": "PASS", "findings": []})


def message(text):
    return json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                      ensure_ascii=False)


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
            "-c", "approval_policy=never", "-c", "forced_login_method=chatgpt", "-c", "web_search_mode=disabled",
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

    def test_odd_output_lines_are_skipped(self):
        odd = ["", "not json", "[" * 100_000, "[1]", "null", '{"type":"item.completed","item":3}',
               '{"type":"item.completed","item":{"type":"agent_message","text":5}}',
               '{"type":"item.completed","item":{"type":"reasoning","text":"no"}}',
               '{"type":"item.started","item":{"type":"agent_message","text":"no"}}']
        for line in odd:
            with self.subTest(line=line[:40]):
                result = self.finish(message(REVIEW) + "\n" + line)
                self.assertEqual((result.status, result.summary), ("completed", REVIEW))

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


if __name__ == "__main__":
    unittest.main()
