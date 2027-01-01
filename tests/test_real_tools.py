"""REALSEAM1: scripts/real_tools.py, with made-up programs; no test here starts a real one."""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import clarify, work_checks
from scripts import real_tools as rt
from tests.test_work_plan import example

NOW = 1_800_000_000.0
REAL_POPEN = subprocess.Popen  # every test replaces it
FIXTURES = rt.ROOT / "tests" / "fixtures" / "real_tools"
QUESTIONS = json.dumps({"questions": [{"slot": slot, "text": f"{slot} nedir?"} for slot in clarify.SLOTS]})
ANSWERS = json.dumps({"values": rt.VALUES})
REVIEW = '{"verdict":"PASS","findings":[]}'
_WATCH: list[list[str]] = []  # an audit hook cannot be taken away, so it is one, and idle


def _seen(event: str, given: tuple) -> None:
    if _WATCH and event in ("open", "os.listdir", "os.scandir", "os.mkdir", "sqlite3.connect") and given:
        if isinstance(given[0], (str, bytes, os.PathLike)):
            _WATCH[-1].append(os.path.normcase(os.path.abspath(os.fsdecode(given[0]))))


sys.addaudithook(_seen)


def envelope(text: str) -> str:
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text,
                       "duration_ms": 812, "num_turns": 1, "session_id": "s-1", "total_cost_usd": 0.01})


def codex_lines(text: str) -> str:
    return json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}) + "\n"


def plan_text(context: dict, classes: tuple[str, ...] = (), ahead: int = 86400) -> str:
    names = ["unit", "contract-1", "contract-2"]
    base = example()
    return json.dumps({
        **base, "goal": "kelime sayan", "project_root": context["project_root"], "targets": list(rt.TARGETS),
        "connector_classes": [], "operation_classes": list(classes), "expires_at": context["now_epoch"] + ahead,
        "child_count": 1, "checks": [{**base["checks"][0], "check_id": name} for name in names],
        "slices": [{"slice_id": "s1", "goal": "yaz", "targets": list(rt.TARGETS), "check_ids": names}]})


class Program:
    """A made-up claude and codex. ``instead`` maps a seam to (exit code, whole output)."""

    def __init__(self, **instead: tuple[int | None, str]) -> None:
        self.instead, self.started, self.killed, self.classes, self.files = instead, [], 0, (), dict(rt.FILES)
        self.ahead, self.dress = 86400, lambda text: text  # the end of the plan; a last change of the plan's text

    def start(self, argv, cwd, env, stdin, verify_cwd):
        verify_cwd()
        name, text = self._answer(argv, cwd, stdin)
        self.started.append(name)
        return self.instead.get(name, (0, text))

    def _answer(self, argv, cwd, stdin):
        if "codex" in argv[0]:
            return "review", codex_lines(REVIEW)
        try:
            context = json.loads(stdin.rpartition("\n")[2])
        except ValueError:
            for name, text in self.files.items():
                (Path(cwd) / name).parent.mkdir(exist_ok=True)
                (Path(cwd) / name).write_text(text, encoding="utf-8")
            return "writer", envelope("done")
        kind = context["context"].get("clarify_kind")
        if kind:
            return f"clarify_{kind}", envelope(QUESTIONS if kind == "questions" else ANSWERS)
        plan = plan_text({**context["context"], "now_epoch": context["now_epoch"]}, self.classes, self.ahead)
        return "plan", envelope(self.dress(plan))

    def poll(self, handle):
        return handle[0]

    def kill(self, handle):
        self.killed += 1

    def output(self, handle):
        return handle[1]


def check_result(**changed):
    return work_checks.CheckResult(**{"argv": rt.CHECK, "runner": "job", "exit_code": 0, "duration_s": 0.1,
                                      "stdout": "", "stderr": "OK", "truncated": False, "timed_out": False, **changed})


class Case(unittest.TestCase):
    def setUp(self) -> None:
        made = tempfile.TemporaryDirectory(prefix="real-tools-test-")
        self.addCleanup(made.cleanup)
        self.temp = Path(os.path.realpath(made.name))
        self.root = self.temp / "root"
        self.root.mkdir()
        self.program, self.time, self.tick = Program(), NOW, 0.0
        self.versions = {"claude": "2.1.0", "codex": "0.99.0", "python": "3.14.0"}
        self.world = rt.World(
            record=self.temp / "record" / "last.json", fixtures=self.temp / "fixtures", home=self.temp / "home",
            programs=lambda: {"claude": "C:\\fake\\claude.exe", "codex": "C:\\fake\\codex.exe",
                              "python": sys.executable},
            version=lambda program, _path: self.versions[program], runner=lambda: self.program,
            clock=self._clock, sleep=lambda _s: None, now=lambda: self.time)
        clean = {name: value for name, value in os.environ.items() if name not in rt.PAID_KEYS}
        for patch in (mock.patch.dict(os.environ, clean, clear=True),
                      mock.patch.object(work_checks, "run_check", self._run_check),
                      mock.patch.object(subprocess, "Popen", side_effect=AssertionError("a real program"))):
            patch.start()
            self.addCleanup(patch.stop)
        self.checked = check_result()

    def _clock(self) -> float:
        self.tick += 1.0
        return self.tick

    def _run_check(self, argv, **given):
        work_checks_spawn = work_checks._spawn_owned
        if work_checks_spawn.__name__ == "noted":  # the hash is being made
            work_checks_spawn(["python", *argv[1:], str(given["timeout_s"])], {}, given["stage"])
        return self.checked

    def main(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = rt.main(list(argv), world=self.world)
        return code, out.getvalue()

    def run_all(self, *more: str) -> tuple[int, str]:
        return self.main("--run", "--root", str(self.root), *more)

    def rows(self) -> dict:
        return json.loads(self.world.record.read_bytes())["seams"]

    def result(self, seam: str) -> str:
        self.run_all("--only", seam)
        return self.rows()[seam]["result"]

    def change(self, seam: str, **fields) -> None:
        whole = json.loads(self.world.record.read_bytes())
        whole["seams"][seam].update(fields)
        self.world.record.write_text(json.dumps(whole), encoding="utf-8")

    def stale(self) -> dict[str, str]:
        lines = self.main("--status")[1].splitlines()
        return dict(line[7:].split(": ", 1) for line in lines if line.startswith("stale"))


class TrialTests(Case):
    def test_neg_an_answer_the_reader_refuses_is_not_ok(self) -> None:
        wrong = json.dumps({"values": {**rt.VALUES, "outgoing_or_money": "Hayır"}})  # the fault of 31 December
        renamed = "Error: unknown configuration field `web_search_mode` for -c/--config"
        for seam, answer, want in (
                ("clarify_questions", (0, envelope("Sure, here are some questions")), "non_json_answer"),
                ("clarify_answers", (0, envelope(wrong)), "bad_value"),
                ("plan", (0, envelope("{}")), None),
                ("writer", (1, "boom"), "writer_failed"),
                ("review", (2, renamed), "reviewer_arguments_refused"),
                ("review", (0, codex_lines("Looks good to me")), "review_unreadable")):
            with self.subTest(seam=seam, want=want):
                self.program = Program(**{seam: answer})
                code, _out = self.run_all("--only", seam)
                got = self.rows()[seam]["result"]
                self.assertEqual(code, 1)
                self.assertNotEqual(got, "ok")
                self.assertRegex(got, r"\A[a-z][a-z0-9_]{0,39}\Z")
                if want:
                    self.assertEqual(got, want)
                self.assertIn("last run failed", self.stale()[seam])

    def test_neg_a_large_plan_is_not_ok(self) -> None:
        self.program.classes = ("stage_write", "check")  # what every real plan said on 31 December
        self.assertEqual(self.result("plan"), "plan_not_small")
        self.assertEqual(self.program.started, ["plan"])

    def test_neg_a_plan_with_an_end_the_product_refuses_is_not_ok(self) -> None:
        month = rt.work_intake.PLAN_MAX_S
        for ahead, want in ((1, "ok"), (month, "ok"), (0, "bad_expires_at"), (-86400, "bad_expires_at"),
                            (month + 1, "bad_expires_at"), (400 * 86400, "bad_expires_at"),
                            (1 - int(NOW), "bad_expires_at"), (10 ** 17, "bad_expires_at")):
            with self.subTest(ahead=ahead):
                self.program = Program()
                self.program.ahead = ahead
                self.assertEqual(self.result("plan"), want)
        self.assertIn("last run failed: bad_expires_at", self.stale()["plan"])

    def test_neg_the_end_is_judged_when_the_answer_is_there(self) -> None:
        self.program.ahead = 60
        poll = self.program.poll

        def late(handle):
            self.time = NOW + 61
            return poll(handle)
        self.program.poll = late
        self.assertEqual(self.result("plan"), "bad_expires_at")

    def test_neg_a_refused_plan_is_asked_for_once(self) -> None:
        self.program = Program(plan=(0, envelope(json.dumps({**example(), "project_root": "C:\\Elsewhere"}))))
        self.assertNotIn(self.result("plan"), ("ok", "asked_once", "unexpected_error", "unknown"))
        self.assertEqual(self.program.started, ["plan"])

    def test_neg_a_brief_with_a_hole_is_not_ok(self) -> None:
        values = {key: value for key, value in rt.VALUES.items() if key != "constraints"}
        self.program = Program(clarify_answers=(0, envelope(json.dumps({"values": values}))))
        self.assertEqual(self.result("clarify_answers"), "brief_incomplete")

    def test_neg_questions_the_brief_does_not_take_are_not_ok(self) -> None:
        with mock.patch.object(rt.clarify, "question_set", side_effect=ValueError), \
                mock.patch.object(rt, "_propose", return_value=[]):
            self.assertEqual(self.result("clarify_questions"), "questions_refused")
        with mock.patch.object(rt, "_propose", return_value={"nothing_known": "x"}):
            self.assertEqual(self.result("clarify_answers"), "answers_refused")

    def test_neg_a_missing_or_an_extra_file_is_not_ok(self) -> None:
        for files in ({"kelime_say.py": ""}, {**rt.FILES, "more.py": ""}):
            self.program = Program()
            self.program.files = files
            self.assertEqual(self.result("writer"), "files_wrong")

    def test_neg_a_red_test_or_one_that_ran_too_long_is_not_ok(self) -> None:
        self.checked = check_result(exit_code=1)
        self.assertEqual(self.result("check"), "test_not_green")
        self.checked = check_result(timed_out=True)
        self.assertEqual(self.result("check"), "time_limit")

    def test_neg_a_program_that_does_not_end_is_stopped_at_the_limit(self) -> None:
        for seam in ("writer", "review"):
            self.program = Program(**{seam: (None, "")})
            self.assertEqual(self.result(seam), "time_limit")
            self.assertEqual(self.program.killed, 1, seam)

    def test_neg_a_missing_program_and_an_unexpected_error_are_words_and_the_next_seam_runs(self) -> None:
        real = self.world.programs()
        self.world.programs = lambda: {**real, "claude": None}
        code, _out = self.run_all()
        self.assertEqual(code, 1)
        self.assertEqual({name: row["result"] for name, row in self.rows().items()},
                         {"clarify_questions": "program_missing", "clarify_answers": "program_missing",
                          "plan": "program_missing", "writer": "program_missing", "check": "ok", "review": "ok"})
        self.world.programs = lambda: real
        with mock.patch.object(rt, "_texts", side_effect=RuntimeError("C:\\secret path")):
            self.assertEqual(self.result("writer"), "unexpected_error")
        self.assertNotIn("secret path", self.world.record.read_text(encoding="ascii"))

    def test_a_good_run_writes_every_seam_in_order_and_nothing_is_stale(self) -> None:
        code, out = self.run_all()
        self.assertEqual(code, 0, out[-400:])
        self.assertEqual(self.program.started, ["clarify_questions", "clarify_answers", "plan", "writer", "review"])
        whole = json.loads(self.world.record.read_bytes())
        self.assertEqual((whole["claude"], whole["codex"]), ("2.1.0", "0.99.0"))
        self.assertEqual(whole["time"], "2027-01-15T08:00:00+00:00")
        for name, row in self.rows().items():
            self.assertEqual((row["result"], row["cut"], len(row["hash"])), ("ok", False, 64), name)
            self.assertGreater(row["seconds"], 0)
        self.assertEqual(self.rows()["review"]["answer"], codex_lines(REVIEW))
        self.assertEqual(self.main("--status")[0], 0)
        self.assertEqual(len(list(self.root.iterdir())), 1)  # one fresh folder, and it is left there
        self.run_all("--only", "check")
        self.assertEqual(len(list(self.root.iterdir())), 2)
        self.assertEqual(self.rows()["plan"]["result"], "ok")  # the other rows stay

    def test_a_long_answer_is_cut_and_says_so(self) -> None:
        lines = ("x" * 99 + "\n") * (rt.MAX_RAW // 100)
        for text, kept, cut in ((lines, lines, False), (lines + "y", lines, True), ("x" * 30 + lines, "x" * 30 + lines[:-100], True),
                                ("x" * (rt.MAX_RAW + 1), "", True)):  # back to the last whole line; one long line has none
            self.checked = check_result(stdout=text, stderr="")
            self.result("check")
            row = self.rows()["check"]
            self.assertEqual((row["answer"], row["cut"]), (kept, cut))

    def test_a_run_that_dies_leaves_no_old_good_row(self) -> None:
        self.run_all()
        with mock.patch.object(rt, "run_seam", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_all("--only", "plan")
        self.assertEqual(self.stale(), {"plan": "last run failed: not_finished"})


class GateTests(Case):
    def test_neg_a_paid_key_stops_the_run(self) -> None:
        self.assertLessEqual({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"}, set(rt.PAID_KEYS))
        for name in rt.PAID_KEYS:
            with self.subTest(name), mock.patch.dict(os.environ, {name: "made-up-value"}):
                for argv in (("--run", "--root", str(self.root)), ("--status",), ("--record",)):
                    code, out = self.main(*argv)
                    self.assertEqual(code, 2)
                    self.assertIn(name, out)
                    self.assertNotIn("made-up-value", out)
        self.assertEqual((self.program.started, list(self.root.iterdir()), self.world.record.exists()), ([], [], False))

    def his(self, touched: list[str]) -> list[str]:
        """Those of the touched paths that are his: data and talk of this and of the main checkout, and .jarvis."""
        main = rt._main_checkout() or rt.ROOT  # git names it; the depth of this folder says nothing
        folders = [os.path.normcase(str(path)) for path in (
            rt.ROOT / "data", rt.ROOT / "talk", main / "data", main / "talk",
            Path.home() / ".jarvis", self.world.home / ".jarvis")]
        return [path for path in touched if any(path == one or path.startswith(one + os.sep) for one in folders)]

    def test_neg_his_folders_are_watched_in_a_checkout_of_any_depth(self) -> None:
        main, code = self.worktree()
        one_deep = Path(self.temp.anchor) / "no-such-folder-of-real-tools"
        two_deep, far_down = one_deep / "JARVIS", self.temp / "a" / "b" / "c" / "d"  # C:/dev/JARVIS is two deep
        for root, checkouts in ((code, (code, main)), (main, (main,)), (one_deep, (one_deep,)),
                                (two_deep, (two_deep,)), (far_down, (far_down,))):
            with self.subTest(root=str(root)[-40:]), mock.patch.object(rt, "ROOT", root):
                want = [os.path.normcase(str(one / name)) for one in checkouts
                        for name in ("data", "talk", os.path.join("data", "jarvis.db"))]
                free = [os.path.normcase(str(one / name)) for one in checkouts for name in ("database", "build")]
                self.assertEqual(self.his([*want, *free]), want)

    def test_neg_no_path_of_his_data_is_opened(self) -> None:
        touched: list[str] = []
        _WATCH.append(touched)
        try:
            self.assertEqual(self.run_all()[0], 0)
            self.assertEqual(self.main("--status")[0], 0)
            self.assertEqual(self.main("--record")[0], 0)
        finally:
            _WATCH.pop()
        self.assertTrue(any(os.path.normcase(str(self.temp)) in path for path in touched))  # the watch works
        self.assertEqual([path[-80:] for path in self.his(touched)], [])

    def test_neg_a_root_that_is_not_his_to_give_is_refused(self) -> None:
        private = self.world.home / ".jarvis" / "deep"
        private.mkdir(parents=True)
        file = self.temp / "file"
        file.write_text("", encoding="ascii")
        for root, want in (("relative", "not_absolute"), (str(file), "not_a_folder"),
                           (str(self.temp / "nowhere"), "not_a_folder"), (str(private), "in_the_private_folder"),
                           (str(private.parent), "in_the_private_folder"),
                           (str(rt.ROOT / "tests"), "holds_or_is_in_the_jarvis_checkout"),
                           (str(rt.ROOT.parent), "holds_or_is_in_the_jarvis_checkout")):
            with self.subTest(want=want, root=root[-40:]):
                self.assertEqual(self.main("--run", "--root", root), (2, f"REFUSED: --root {want}\n"))
        with mock.patch.object(rt.work_planner, "checkout_relation", side_effect=OSError):
            self.assertEqual(self.run_all()[0], 2)
        self.assertEqual(self.program.started, [])

    def worktree(self, text: str | None = None) -> tuple[Path, Path]:
        """A made-up main checkout and a linked worktree of it, which is then the place of this code."""
        main = self.temp / "main"
        code, gitdir = main / ".claude" / "worktrees" / "one", main / ".git" / "worktrees" / "one"
        for folder in (code, gitdir, *(main / name for name in ("data", "talk", "build"))):
            folder.mkdir(parents=True, exist_ok=True)
        (code / ".git").write_bytes((f"gitdir: {gitdir.as_posix()}\n" if text is None else text).encode())
        patch = mock.patch.object(rt, "ROOT", code)
        patch.start()
        self.addCleanup(patch.stop)
        return main, code

    def test_neg_a_root_in_the_main_checkout_of_a_worktree_is_refused(self) -> None:
        main, code = self.worktree()
        for text in (None, "gitdir: ../../../.git/worktrees/one\r\n"):  # git can write a relative folder
            self.worktree(text)
            for root in (main, main / "data", main / "talk", main / "build", main.parent, code.parent,
                         str(main / "DATA").upper(), f"{main.as_posix()}/talk/"):
                with self.subTest(root=str(root)[-30:], relative=text is not None):
                    self.assertEqual(self.main("--run", "--root", str(root)),
                                     (2, "REFUSED: --root holds_or_is_in_the_jarvis_checkout\n"))
        self.assertEqual(self.main("--run", "--root", f"{main}\\build\\..\\talk")[0], 2)
        beside = self.temp / "main-two"
        beside.mkdir()
        self.assertEqual([rt._refused_root(str(root), self.world.home) for root in (self.root, beside)], ["", ""])
        self.assertEqual(self.program.started, [])

    def test_neg_a_worktree_whose_main_checkout_is_not_known_gives_no_root(self) -> None:
        main, code = self.worktree()
        good = (main / ".git" / "worktrees" / "one").as_posix()
        for text in ("", "gitdir: ", "gitdir:\n", good, f"gitdir: {good}\nmore\n", f"gitdir: {good}\0\n",
                     f"gitdir: {good}{' ' * rt.MAX_GIT_FILE}\n", f"gitdir: {good}-gone\n",
                     "gitdir: //server/share/.git/worktrees/one\n", f"gitdir: {main.as_posix()}/.git/modules/one\n",
                     f"gitdir: {main.as_posix()}/data\n"):
            with self.subTest(text=text[:20] + text[-20:]):
                self.worktree(text)
                self.assertEqual(self.run_all(), (2, "REFUSED: --root cannot_be_judged\n"))
        (code / ".git").write_bytes(b"gitdir: C:/\xff/.git/worktrees/one\n")
        self.assertEqual(self.run_all()[0], 2)
        (code / ".git").write_text("gitdir: //server/share/.git/worktrees/one\n", encoding="utf-8")
        with mock.patch.object(Path, "is_dir", return_value=True) as looked:  # a share that answers is not asked
            self.assertRaises(ValueError, rt._main_checkout)
        self.assertEqual(looked.call_count, 0)
        with mock.patch.object(rt.os, "lstat", side_effect=PermissionError(13, "no")):  # not seen is not absent
            self.assertRaises(PermissionError, rt._main_checkout)
        (code / ".git").unlink()  # a copy without git has no main checkout; a main checkout has a folder
        self.assertIsNone(rt._main_checkout())
        (code / ".git").mkdir()
        self.assertIsNone(rt._main_checkout())
        self.assertEqual(self.program.started, [])

    def test_neg_flags_that_do_not_belong_together_are_refused(self) -> None:
        root = str(self.root)
        for argv in ((), ("--run",), ("--run", "--status", "--root", root), ("--status", "--root", root),
                     ("--record", "--only", "plan"), ("--run", "--root", root, "--only", "nothing")):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as stopped:
                self.main(*argv)
            self.assertEqual(stopped.exception.code, 2)

    def test_neg_a_record_that_cannot_be_opened_stops_the_run_and_a_damaged_one_is_not_believed(self) -> None:
        self.run_all()
        with mock.patch.object(rt, "read_rows", side_effect=PermissionError):
            self.assertEqual(self.run_all()[0], 2)
            self.assertEqual(set(self.stale().values()), {"record unreadable"})
            self.assertEqual(self.main("--record")[0], 2)
        for damaged in (b"\xff", b"[]", b"{", b'{"version": 2, "seams": {}}', b'{"version": 1, "seams": []}',
                        b"[" * 100_000):
            self.world.record.write_bytes(damaged)
            self.assertEqual(set(self.stale().values()), {"record unreadable"}, damaged[:20])
            self.assertEqual(self.main("--record")[0], 2)
        self.assertEqual(self.run_all("--only", "check")[0], 0)
        self.assertEqual(list(self.rows()), ["check"])

    def test_neg_a_file_over_the_cap_is_not_read(self) -> None:
        big = self.temp / "big.json"
        big.write_bytes(b"[]")
        os.truncate(big, rt.MAX_FILE + 1)
        with self.assertRaisesRegex(ValueError, "too large"):
            rt._read_json(big)

    def test_neg_a_record_that_is_too_deep_is_a_bad_value(self) -> None:
        deep = self.temp / "deep.json"
        deep.write_bytes(b"[]")
        with mock.patch.object(rt.json, "loads", side_effect=RecursionError):
            with self.assertRaisesRegex(ValueError, "too deep"):
                rt._read_json(deep)

    def test_neg_a_row_with_a_wrong_field_is_unreadable_and_the_others_are_read(self) -> None:
        self.run_all()
        good = self.rows()["plan"]
        nan = float("nan")
        for field, values in {"time": (True, "1", -1, nan, float("inf"), 1e300, 99_999_999_999, rt.MAX_TIME),
                              "seconds": (None, -1, nan),
                              "version": (1,), "hash": (None,), "result": ("Not a word", "", 1, "a" * 41),
                              "answer": (1, "x" * (rt.MAX_RAW + 1)), "cut": (0,), "extra": (1,)}.items():
            for value in values:
                with self.subTest(field=field, value=str(value)[:20]):
                    self.assertTrue(rt._good_row(good))
                    self.assertFalse(rt._good_row({**good, field: value}))
        self.assertFalse(rt._good_row([]))
        self.change("plan", time=-1)
        whole = json.loads(self.world.record.read_bytes())
        whole["seams"]["unheard_of"] = good
        self.world.record.write_text(json.dumps(whole), encoding="utf-8")
        self.assertEqual(self.stale(), {"plan": "record unreadable"})
        self.assertNotIn("unheard_of", rt.read_rows(self.world.record))

    def test_neg_only_a_closed_word_is_a_result(self) -> None:
        for code in ("Free text", "", None, 5, "a" * 41, "word\n", "9a"):
            self.assertEqual(rt.word(code), "unknown", repr(code))
        self.assertEqual(rt.word("bad_value"), "bad_value")


class StatusTests(Case):
    def test_a_changed_prompt_makes_its_seam_stale(self) -> None:
        self.run_all()
        from jarvis import work_review
        real = work_review.review_prompt
        with mock.patch.object(work_review, "review_prompt", lambda *given: real(*given) + " And be kind."):
            self.assertEqual(self.stale(), {"review": "prompt or command changed"})
        with mock.patch.object(rt, "CHECK", ("python", "-m", "unittest", "tests.test_other")):
            self.assertIn("check", self.stale())
        self.assertEqual(self.stale(), {})

    def test_the_hash_does_not_change_with_the_clock(self) -> None:
        for seam in rt.SEAMS:
            made = set()
            for now in (1_800_000_000.0, 1_800_099_999.0):
                with mock.patch("time.time", return_value=now):
                    made.add(rt.fingerprint(seam, "C:\\fake\\tool.exe"))
            self.assertEqual((len(made), None in made), (1, False), seam.name)

    def test_the_hash_is_the_same_in_every_folder_and_for_every_seam_another(self) -> None:
        first = {seam.name: rt.fingerprint(seam, "C:\\fake\\tool.exe") for seam in rt.SEAMS}
        again = {seam.name: rt.fingerprint(seam, "D:\\other\\tool.exe") for seam in rt.SEAMS}
        self.assertEqual(first, again)
        self.assertNotIn(None, first.values())
        self.assertEqual(len(set(first.values())), len(rt.SEAMS))

    def test_neg_a_seam_that_builds_nothing_has_no_hash(self) -> None:
        for seam in rt.SEAMS:
            self.assertIsNone(rt.fingerprint(seam, None), seam.name)
        empty = dataclasses.replace(rt.SEAMS[0], act=lambda _trial: "ok")
        self.assertIsNone(rt.fingerprint(empty, "C:\\fake\\tool.exe"))

    def test_neg_the_hash_starts_no_program(self) -> None:
        silent = rt.Silent()
        with self.assertRaises(rt._NotStarted):
            silent.start(["claude"], "", {}, "text", None)
        real = work_checks._spawn_owned
        with rt._silent_check(silent):
            with self.assertRaises(work_checks.CheckRefused) as refused:
                work_checks._spawn_owned(["python"], {}, self.temp)
        self.assertEqual(refused.exception.code, "spawn_failed")
        self.assertIs(work_checks._spawn_owned, real)
        self.assertEqual([seen["argv"] for seen in silent.seen], [["claude"], ["python"]])

    def test_a_changed_version_makes_every_seam_of_that_program_stale(self) -> None:
        self.run_all()
        self.versions["claude"] = "2.2.0"
        self.assertEqual(self.stale(), dict.fromkeys(("clarify_questions", "clarify_answers", "plan", "writer"),
                                                     "version of claude changed"))
        self.versions.update(claude="2.1.0", codex="1.0.0")
        self.assertEqual(self.stale(), {"review": "version of codex changed"})
        self.versions["codex"] = ""
        self.assertEqual(self.stale(), {"review": "version of codex unreadable"})

    def test_neg_never_run_too_old_and_from_the_future_are_stale(self) -> None:
        self.assertEqual(self.stale(), dict.fromkeys(rt.BY_NAME, "never run"))
        self.assertEqual(self.main("--status")[0], 1)
        self.run_all()
        self.time = NOW + rt.MAX_AGE_S
        self.assertEqual(self.stale(), {})
        self.time += 1
        self.assertEqual(set(self.stale().values()), {"older than 36 hours"})
        self.time = NOW - 1
        self.assertEqual(set(self.stale().values()), {"time of the last run is in the future"})

    def test_neg_a_program_that_is_gone_is_stale(self) -> None:
        self.run_all()
        real = self.world.programs()
        self.world.programs = lambda: {**real, "codex": None}
        self.assertEqual(self.stale(), {"review": "command cannot be built"})

    def test_status_starts_no_trial(self) -> None:
        self.run_all()
        before = list(self.program.started)
        asked: list[str] = []
        self.world.version = lambda program, _path: asked.append(program) or self.versions[program]
        self.main("--status")
        self.assertEqual((self.program.started, sorted(asked)), (before, ["claude", "codex", "python"]))

    def test_a_version_is_read_from_a_good_short_answer_only(self) -> None:
        self.assertEqual(rt.version_of(0, b"2.1.198 (Claude Code)\n"), "2.1.198")
        self.assertEqual(rt.version_of(0, b"codex-cli 0.145.0-alpha.2\n"), "0.145.0-alpha.2")
        for code, answer in ((1, b"2.1.198"), (0, b""), (0, b"no version"), (0, b" " * 400 + b"2.1.198")):
            self.assertEqual(rt.version_of(code, answer), "", answer[:20])

    def test_neg_a_version_question_that_fails_is_no_version(self) -> None:
        for fault in (OSError, subprocess.TimeoutExpired("x", 1)):
            with mock.patch.object(rt.subprocess, "run", side_effect=fault):
                self.assertEqual(rt._version("codex", "C:\\fake\\codex.exe"), "")


class FixtureTests(Case):
    def replay(self, path: Path, seam: rt.Seam) -> tuple[dict, str]:
        found = rt.read_fixture(path, seam)
        wrap = {"raw": str, "text": codex_lines if seam.program == "codex" else envelope}[found["form"]]
        folder = Path(tempfile.mkdtemp(dir=self.temp)) / "one"  # another folder and another day than the run
        self.time = NOW + 200 * 86400
        self.program = Program(**{seam.name: (0, wrap(rt.replayed(found["answer"], folder, self.time)))})
        return found, rt.run_seam(seam, "C:\\fake\\tool.exe" if seam.program == "claude" else "C:\\fake\\codex.exe",
                                  folder, self.world)[0]

    def test_each_recorded_real_answer_is_read_by_the_product(self) -> None:
        paths = sorted(FIXTURES.iterdir())
        self.assertLessEqual({"clarify_answers", "review"}, {path.stem for path in paths})
        for path in paths:
            with self.subTest(path.name):
                found, result = self.replay(path, rt.BY_NAME[path.stem])
                self.assertEqual(result, found["expected"])

    def test_record_copies_the_good_answers_and_they_are_read_again(self) -> None:
        self.assertEqual(self.main("--record")[0], 2)
        self.run_all()
        self.assertIn("recorded answer: missing", self.main("--status")[1])
        self.assertEqual(self.main("--record")[0], 0)
        names = {seam.name for seam in rt.SEAMS if seam.program != "python"}
        self.assertEqual({path.stem for path in self.world.fixtures.iterdir()}, names)
        self.assertEqual(self.main("--status")[1].count("recorded answer: good"), 5)
        for name in names:
            found, result = self.replay(self.world.fixtures / f"{name}.json", rt.BY_NAME[name])
            self.assertEqual((result, found["source"][:18]), ("ok", "--run of 2027-01-1"))

    def recorded_plan(self) -> str:
        """The plan answer that --record writes; it is read again in a new folder first."""
        self.time = NOW
        self.assertEqual(self.result("plan"), "ok")
        self.main("--record")
        path = self.world.fixtures / "plan.json"
        self.assertEqual(self.replay(path, rt.BY_NAME["plan"])[1], "ok")
        return rt.read_fixture(path, rt.BY_NAME["plan"])["answer"]

    def test_a_recorded_plan_is_read_in_a_new_folder_in_every_spelling_of_its_own(self) -> None:
        def slashes(text: str) -> str:
            return re.sub(r'("project_root": )("[^"]*")', lambda m: m[1] + m[2].replace("\\\\", "/"), text)
        for name, dress in (("as given", str), ("slashes", slashes), ("small letters", lambda text: re.sub(
                r'"project_root": "[^"]*"', lambda m: m[0].lower(), text)), ("indented", lambda text: json.dumps(
                json.loads(text), indent=1)), ("tight", lambda text: json.dumps(
                json.loads(text), separators=(",", ":")))):
            with self.subTest(name):
                self.program = Program()
                self.program.dress = dress
                answer = self.recorded_plan()
                self.assertNotIn("real-tools-", answer)
                self.assertNotIn(str(int(NOW) + 86400), answer)
                self.assertIn("<now+86400>", answer)

    def test_a_folder_with_other_letters_is_found_in_both_spellings_of_json(self) -> None:
        folder = Path("C:\\Users\\Çağrı 😀\\t+(1)\\plan")
        for ascii_only in (True, False):
            inner = json.dumps({"project_root": f"{folder}\\x"}, ensure_ascii=ascii_only)
            for text in (inner, json.dumps(inner, ensure_ascii=ascii_only)):
                marked = rt.cleaned(text, folder, self.world.home, NOW)
                self.assertIn("<trial:1>\\x", marked)
                again = json.loads(rt.replayed(marked, folder, NOW))
                self.assertEqual(json.loads(again) if type(again) is str else again, json.loads(inner))
        self.assertEqual(rt.cleaned("C:\\a\\plan-two C:\\a\\plan2", Path("C:\\a\\plan"), self.world.home, NOW),
                         "C:\\a\\plan-two C:\\a\\plan2")  # another folder with the same beginning

    def test_neg_a_plan_of_an_older_run_that_names_its_folder_is_not_recorded(self) -> None:
        self.run_all()
        self.change("plan", answer=envelope(plan_text({"project_root": str(self.root / "x"), "now_epoch": int(NOW)})))
        code, out = self.main("--record")
        self.assertEqual((code, "plan: not copied (it names the folder of its own run" in out), (1, True))
        self.assertFalse((self.world.fixtures / "plan.json").exists())

    def test_neg_what_belongs_to_a_person_or_one_session_is_not_recorded(self) -> None:
        self.world.home = Path("C:\\Users\\some one")
        ids = "0b8f3c1e-1111-4222-8333-944455556666", "msg_01AbCdEfGhIjKlMnOpQr", "short-9"
        said = ("in C:\\Users\\some one\\x, c:/users/SOME ONE/y, C:\\Users\\SOMEON~1\\z, /c/Users/someone/z,\n"
                "/c/Users/some one/q, /mnt/c/Users/Some One/q, "
                "C--Users-some-one--claude,\tone.two+x@mail.example.org\nxone@mail.example.org " + ids[1])
        raw = json.dumps({**json.loads(envelope(json.dumps({"note": said}) + said)), "session_id": ids[2],
                          "uuid": ids[0], "thread_id": ids[2]})
        self.program = Program(writer=(0, raw))
        self.run_all()
        today = self.rows()["writer"]["answer"]
        self.change("writer", answer=raw)
        self.assertEqual(self.main("--record")[0], 0)
        older = rt.read_fixture(self.world.fixtures / "writer.json", rt.BY_NAME["writer"])["answer"]
        for how, answer in (("a run of today", today), ("a record of an older run", older)):
            with self.subTest(how):
                for word in ("some", "SOME", "mail.example", *ids):
                    self.assertNotIn(word, answer)
                again = json.loads(rt.replayed(answer, self.root, NOW))  # as JSON the product reads
                self.assertEqual(again["session_id"], "<id>")
                self.assertEqual(again["result"].count("<mail>"), 4)
                self.assertEqual(rt.cleaned(answer, self.root, self.world.home, NOW + 5), answer)

    def test_neg_the_record_of_a_run_holds_no_session_and_no_folder_of_the_run(self) -> None:
        self.run_all()
        text = self.world.record.read_text(encoding="utf-8")
        self.assertNotIn("s-1", text)
        self.assertNotIn("real-tools-", text)

    def test_neg_a_time_that_is_no_date_is_refused_without_a_fault(self) -> None:
        self.run_all()
        self.change("writer", time=99_999_999_999)
        self.change("review", time=rt.MAX_TIME - 1)
        code, out = self.main("--record")
        self.assertEqual((code, "writer: not copied" in out), (1, True))
        self.assertIn("--run of 2099-12-31", (self.world.fixtures / "review.json").read_text(encoding="utf-8"))

    def test_neg_a_bad_cut_or_empty_answer_is_not_recorded(self) -> None:
        self.run_all()
        self.change("clarify_questions", result="bad_value")
        self.change("clarify_answers", cut=True)
        self.change("plan", answer="")
        self.change("writer", time=-1)
        code, out = self.main("--record")
        self.assertEqual((code, out.count("not copied")), (1, 4))
        self.assertEqual([path.name for path in self.world.fixtures.iterdir()], ["review.json"])

    def test_neg_a_damaged_recorded_answer_is_said_to_be_unreadable(self) -> None:
        seam, path = rt.BY_NAME["review"], self.temp / "one.json"
        good = {"seam": "review", "form": "text", "expected": "ok", "source": "x", "answer": REVIEW}
        path.write_text(json.dumps(good), encoding="utf-8")
        self.assertEqual(rt._recorded(path, seam), "good")
        for change in ({"seam": "plan"}, {"form": "other"}, {"expected": "Not a word"}, {"answer": 1}, {"more": "x"}):
            path.write_text(json.dumps({**good, **change}), encoding="utf-8")
            self.assertEqual(rt._recorded(path, seam), "unreadable", str(change))
        path.write_text(json.dumps({**good, "expected": "bad_value"}), encoding="utf-8")
        self.assertEqual(rt._recorded(path, seam), "only one the reader refuses (bad_value)")


class HalfSecretTests(Case):
    """PK6REAL1: no half of a secret, a mail or a folder name in the record, and no lost row."""

    def test_neg_a_secret_across_the_cut_is_masked(self) -> None:
        own = "C:\\Users\\some one\\x"
        self.world.home = Path("C:\\Users\\some one")
        for secret, parts in (("one.two@mail.example.org", ("one", "two", "mail.")), (own, ("Users", "some")),
                              ("0b8f3c1e-1111-4222-8333-944455556666", ("0b8f", "1111")),
                              ("msg_01AbCdEfGhIjKlMnOpQr", ("01Ab", "msg_"))):
            for inside in (5, 9, len(secret) - 1):
                with self.subTest(secret, inside=inside):
                    raw = "first\n" + "-" * (rt.MAX_RAW - inside - 7) + " " + secret + " and more"
                    self.program = Program(review=(0, raw))
                    self.run_all("--only", "review")
                    row = self.rows()["review"]
                    for part in parts:
                        self.assertNotIn(part, row["answer"][-60:])
                    self.assertEqual((row["cut"], row["answer"]), (True, "first\n"))

    def test_neg_a_mail_with_an_escaped_at_sign_is_masked(self) -> None:
        for depth in (1, 2, 4):
            at = "\\" * depth + "u0040"
            for before, plain in (("", ""), ("\\" * depth + "n", "\n"), ("\\" * depth + "u00e7", "ç")):
                text = f'"ask {before}one.two{at}mail.example.org now"'
                with self.subTest(text):
                    done = rt.cleaned(text, None, self.world.home, NOW)
                    self.assertEqual(done, f'"ask {plain}<mail> now"')
                    self.assertEqual(rt.cleaned(done, None, self.world.home, NOW), done)

    def test_neg_the_trial_folder_in_the_spellings_of_git_bash_and_wsl_is_masked(self) -> None:
        folder = Path("D:\\Work\\real-tools-ab12\\plan")
        for text, count in (("/d/Work/real-tools-ab12/plan", 0), ("/mnt/d/Work/real-tools-ab12/plan", 0),
                            ("/D/work/REAL-tools-ab12/plan", 0), ("\\\\d\\\\Work\\\\real-tools-ab12\\\\plan", 1)):
            with self.subTest(text):
                done = rt.cleaned(f'"{text}/x"', folder, self.world.home, NOW)
                self.assertEqual(done, f'"<trial:{count}>/x"')
                self.assertEqual(rt.cleaned(done, folder, self.world.home, NOW), done)
        self.assertEqual(rt.replayed("<trial:0>/x", folder, NOW), "D:/Work/real-tools-ab12/plan/x")
        other = "/d/Work/real-tools-ab12/plan-two /mnt/e/Work/real-tools-ab12/plan"
        self.assertEqual(rt.cleaned(other, folder, self.world.home, NOW), other)

    def test_neg_a_plan_that_names_its_folder_the_git_bash_way_keeps_no_local_path(self) -> None:
        def dress(text: str) -> str:
            plan = json.loads(text)
            folder = plan["project_root"].replace("\\", "/")
            return json.dumps({**plan, "goal": f"yaz /{folder[0].lower()}{folder[2:]} ve /mnt/{folder[0].lower()}{folder[2:]}"})
        self.program.dress = dress
        self.run_all("--only", "plan")
        row = self.rows()["plan"]
        self.assertEqual((row["result"], row["answer"].count("<trial:0>")), ("ok", 2))
        self.assertNotIn("real-tools-", row["answer"])

    def test_neg_an_escaped_line_break_around_the_colon_hides_no_time_and_no_id(self) -> None:
        end = int(NOW) + 60
        for depth in (1, 2, 4):
            lead = "\\" * depth
            for space, plain in ((f"{lead}n", "\n"), (f"{lead}r{lead}n  {lead}t", "\r\n  \t"), (f"{lead}u000a", "\n"),
                                 (f"{lead}u0020", " ")):
                for key_space, value_space in (("", space), (space, ""), (space, " " + space)):
                    gap = f"{key_space}:{value_space}"
                    seen = gap.replace(space, plain)
                    with self.subTest(gap):
                        text = f'{{\\"expires_at\\"{gap}{end}, \\"session_id\\"{gap}\\"s-77\\"}}'
                        done = rt.cleaned(text, None, self.world.home, NOW)
                        self.assertEqual(done, f'{{\\"expires_at\\"{seen}<now+60>, \\"session_id\\"{seen}\\"<id>\\"}}')
                        self.assertEqual(rt.replayed(done, self.root, NOW), text.replace("s-77", "<id>").replace(gap, json.dumps(seen)[1:-1]))

    def test_a_clean_text_only_loses_its_escapes(self) -> None:
        for text, plain in (
                ("", ""), ("say(metin) @ home, a@b and 3 \\u0040 4", "say(metin) @ home, a@b and 3 @ 4"),
                ('{"note": "a\\nb \\u0041 /c/other /mnt/d/x D:\\\\y"}', '{"note": "a\nb A /c/other /mnt/d/x D:\\y"}'),
                ('{"expires_at":\\n null, "session": "x", "expires_at_all": 12}',
                 '{"expires_at":\n null, "session": "x", "expires_at_all": 12}'),
                ("çğış \\\\ \\n\\n :\\n 1800000000", "çğış \\ \n\n :\n 1800000000")):
            with self.subTest(text):
                self.assertEqual(rt.cleaned(text, self.root / "plan", self.world.home, NOW), plain)
                self.assertEqual(rt.cleaned(plain, self.root / "plan", self.world.home, NOW), plain)

    def clean(self, text: str, folder: Path | None = None) -> str:
        return rt.cleaned(text, folder, self.world.home, NOW)

    def test_neg_an_id_value_with_escapes_inside_is_masked_whole(self) -> None:
        for raw in ('"session_id":\\n"private\\u002dsecret"', '"session_id": "private\\"secret"', '"thread_id": "a\\u0022secret"',
                    '{\\"request_id\\": \\"private\\\\\\"secret\\", \\"x\\": 1}', '"sessionId": "private\\\\/sec\\/ret"',
                    '"conversation_id":"private\\nsecret"', '"session_id":"private\\\\\\\\u002dsecret"'):
            with self.subTest(raw):
                done = self.clean(raw)
                self.assertIn("<id>", done)
                self.assertNotRegex(done, "private|sec|ret")
                self.assertEqual(done.endswith('"'), raw.endswith('"'))  # the value ends where it did

    def test_neg_a_mail_in_any_escaped_form_is_masked(self) -> None:
        for count in (1, 2, 3, 4, 5, 8, 15, 32, 33):
            lead = "\\" * count
            for mail in (f"alice{lead}u0040example.org", f"alice{lead}u0040example{lead}u002eorg", f"alice@example{lead}u002Eorg",
                         f"al{lead}u0069ce@example.org", "alice\\u005cu0040example.org"):
                with self.subTest(mail):
                    self.assertEqual(self.clean(f"ask {mail} now"), "ask <mail> now")

    def test_neg_an_id_inside_a_mail_does_not_save_the_mail(self) -> None:
        uuid = "0b8f3c1e-1111-4222-8333-944455556666"
        for mail in (f"alice.{uuid}@example.org", f"alice.{uuid}\\u0040example.org", f"{uuid}@example.org",
                     "alice.msg_01AbCdEfGhIjKlMnOpQr@example.org", f"alice@{uuid}.example.org"):
            with self.subTest(mail):
                self.assertEqual(self.clean(f"ask {mail} now"), "ask <mail> now")

    def test_the_patterns_see_few_backslashes_however_many_the_answer_has(self) -> None:
        folder, seen, rounds, form, escape = self.root / "Çağrı", [], [], rt._folder_form, rt._ESCAPE

        def noted(path: Path) -> mock.Mock:
            return mock.Mock(sub=lambda mark, text: seen.append(text.count("\\")) or form(path).sub(mark, text))
        for name, raw in (("one run", "\\" * 64_000 + "x\n"), ("a run that is kept", "\\" * 19_000 + "x\n" + "\\" * 45_000),
                          ("many lines", ("\\" * 63 + "\n") * 1000), ("steps of escapes", "\\u005c" * 3_000 + "x\n" + "\\" * 46_000)):
            with self.subTest(name), mock.patch.object(rt, "_folder_form", noted), \
                    mock.patch.object(rt, "_ESCAPE", mock.Mock(sub=lambda to, text: rounds.append(len(text)) or escape.sub(to, text))):
                seen.clear(), rounds.clear()
                self.clean(raw, folder)
                self.assertTrue(seen and rounds)
                self.assertLessEqual(sum(rounds), rt.PLAIN_ROUNDS * rt.MAX_RAW + 10_000)  # the rest: names of folders
                self.assertLessEqual(max(seen), raw[:rt.MAX_RAW].count("\n") + 1)  # one for each run

    def test_neg_a_long_run_of_slashes_is_read_in_one_pass(self) -> None:
        # without the look behind in the first slashes of the form this is 10**12 steps: hours, not a slow second
        code = ("import sys; sys.path.insert(0, sys.argv[1])\nfrom pathlib import Path\nfrom scripts import real_tools as rt\n"
                "form = rt._folder_form(Path('/d/Work/trial'))\n"
                "print([form.sub('x', c * 1_000_000 + 'y') == c * 1_000_000 + 'y' for c in ('/', chr(92))]\n"
                "      + [rt._unescaped(chr(92) * 1_000_000 + chr(34)) == chr(92) * 1_000_000 + chr(34)])")
        with mock.patch.object(subprocess, "Popen", REAL_POPEN):
            done = subprocess.run([sys.executable, "-I", "-c", code, str(Path(rt.__file__).parents[1])],
                                  capture_output=True, text=True, timeout=120)
        self.assertEqual((done.stdout.strip(), done.returncode), ("[True, True, True]", 0), done.stderr[-500:])

    def test_neg_a_trial_folder_behind_escaped_slashes_is_masked_and_still_json(self) -> None:
        folder = Path("D:\\Work\\real-tools-ab12")
        for path in ("\\/d/Work/real-tools-ab12/plan", "\\/mnt/d/Work/real-tools-ab12/plan", "\\/mnt\\/d\\/Work\\/real-tools-ab12\\/plan",
                     "\\/d\\/Work\\/real-tools-ab12\\/plan", "D:\\/Work\\/real-tools-ab12\\/plan", "\\u002fd/Work/real-tools-ab12/plan"):
            with self.subTest(path):
                done = self.clean(json.dumps({"n": 1})[:-1] + f', "p": "{path}"}}', folder)
                self.assertEqual(done, '{"n": 1, "p": "<trial:0>/plan"}')
                self.assertEqual(json.loads(rt.replayed(done, Path("/new"), NOW))["p"], "/new/plan")

    def test_neg_a_folder_whose_name_reads_like_an_escape_is_masked(self) -> None:
        for name in ("nora", "Nora", "temp", "real-tools-ab12", "Çağrı", "ali\U0001f600"):
            folder = Path("C:\\") / name / "real-tools-ab12"
            for depth in range(4):
                text = str(folder / "plan")
                for _ in range(depth):
                    text = json.dumps(text)[1:-1]
                with self.subTest(name, depth=depth):
                    self.assertEqual(self.clean(f"in {text} now", folder), "in <trial:1>\\plan now")
                    self.assertEqual(rt.cleaned(f"in {text} now", None, folder, NOW), "in <home>\\plan now")

    def test_a_replayed_answer_is_json_at_every_level_of_it(self) -> None:
        folder, value = self.root / "plan", {"a": "one\ntwo\tC:\\x \\d", "p": str(self.root / "plan"), "q": 'say "no"'}
        once = json.dumps(value)
        twice = json.dumps({"result": once, "after": "a\nb"})
        thrice = json.dumps({"result": twice, "after": "a\nb"})
        for levels, raw in enumerate((once, twice, thrice)):
            with self.subTest(levels=levels):
                again = rt.replayed(self.clean(raw, folder), folder, NOW)
                for _ in range(levels):
                    outer = json.loads(again)
                    self.assertEqual(outer["after"], "a\nb")
                    again = outer["result"]
                self.assertEqual(json.loads(again), value)

    def test_an_older_record_keeps_its_escapes_when_it_is_replayed(self) -> None:
        old = '{"result": "{\\"p\\": \\"<trial:4>\\\\\\\\x\\", \\"t\\": \\"a\\\\nb \\\\u00e7 \\/\\"}"}'
        again = json.loads(json.loads(rt.replayed(old, Path("D:\\new"), NOW))["result"])
        self.assertEqual(again, {"p": "D:\\new\\x", "t": "a\nb ç /"})

    def test_neg_only_the_key_itself_is_masked_and_every_number_form(self) -> None:
        for text in ('"not_expires_at": 1800000060', '"not_session_id": "abc"', '"xsession_id": "abc"', '"9expires_at": 1800000060',
                     '"expires_at": 1.2.3', '"expires_at": 12e', '"expires_at": "soon"'):
            with self.subTest(text):
                self.assertEqual(self.clean(text), text)
        for number, mark in (("1.8e9", "+0"), ("1.8E+09", "+0"), ("18e8", "+0"), ("1800000060.0", "+60"), ("1799999940.5", "-60")):
            with self.subTest(number):
                self.assertEqual(self.clean(f'{{"expires_at": {number}}}'), f'{{"expires_at": <now{mark}>}}')
        huge = self.clean('{"expires_at": 99999999999999999999e99}')
        self.assertGreater(json.loads(rt.replayed(huge, self.root, NOW))["expires_at"], 10 ** 118)

    def test_neg_a_record_path_that_cannot_be_a_file_is_refused(self) -> None:
        self.world.record = self.root / "last\0.json"
        code, out = self.run_all("--only", "review")
        self.assertEqual((code, "REFUSED: the record cannot be changed" in out, self.program.started), (2, True, []))

    def test_neg_an_older_run_that_ends_later_keeps_the_newer_row(self) -> None:
        def newer() -> None:
            self.time += 50
            self.program, first = Program(review=(1, "")), self.program
            self.assertNotEqual(self.run_all("--only", "review")[0], 0)
            self.program = first
        self.during("review", newer)
        self.run_all("--only", "review")
        row = self.rows()["review"]
        self.assertEqual((row["time"], row["result"] == "ok"), (NOW + 50, False))

    def test_neg_a_row_from_the_future_does_not_stay(self) -> None:
        self.time += 5000
        self.assertEqual(self.run_all("--only", "review")[0], 0)
        self.time -= 5000
        self.assertEqual(self.run_all("--only", "review")[0], 0)
        self.assertEqual(self.rows()["review"]["time"], NOW)

    def test_neg_the_versions_of_a_later_look_stay_in_the_record(self) -> None:
        program = rt.BY_NAME["review"].program
        other = rt.BY_NAME["writer"].program

        def newer() -> None:
            self.time += 50
            self.versions[program] = "9.9.9"
            self.assertEqual(self.run_all("--only", "review")[0], 0)
        self.during("writer", newer)
        before = self.versions[other]
        self.assertEqual(self.run_all("--only", "writer")[0], 0)
        record = json.loads(self.world.record.read_bytes())
        self.assertEqual((record[program], record["seams"]["review"]["version"]), ("9.9.9", "9.9.9"))
        if other != program:
            self.assertEqual(record[other], before)

    def test_neg_no_other_writer_gets_in_between_a_read_and_its_write(self) -> None:
        read, held = rt.read_rows, []

        def then_another_writer(path: Path):
            try:
                return read(path)
            finally:
                try:
                    with rt._locked(path, lambda _s: None):
                        held.append(False)
                except OSError:
                    held.append(True)
        with mock.patch.object(rt, "read_rows", then_another_writer):
            self.assertEqual(self.run_all("--only", "review")[0], 0)
        self.assertEqual(held, [True] * 3)  # at the start, before the program and after it

    def during(self, seam: str, act) -> None:
        """``act`` happens while the program of this seam runs."""
        answer = self.program._answer

        def noted(argv, cwd, stdin):
            name, text = answer(argv, cwd, stdin)
            if name == seam:
                act()
            return name, text
        self.program._answer = noted

    def test_neg_two_writers_keep_both_rows(self) -> None:
        self.during("writer", lambda: self.run_all("--only", "review"))
        self.assertEqual(self.run_all("--only", "writer")[0], 0)
        self.assertEqual({name: row["result"] for name, row in self.rows().items()}, {"review": "ok", "writer": "ok"})

    def test_neg_a_long_run_does_not_put_back_its_older_row_of_another_seam(self) -> None:
        def newer() -> None:
            self.time += 50
            self.assertEqual(self.run_all("--only", "plan")[0], 0)
        self.during("review", newer)
        self.assertEqual(self.run_all()[0], 0)
        self.assertEqual(self.rows()["plan"]["time"], NOW + 50)

    def test_neg_a_record_that_another_writer_holds_stops_the_run(self) -> None:
        self.assertEqual(self.run_all("--only", "review")[0], 0)
        before, self.program = self.world.record.read_bytes(), Program()
        with rt._locked(self.world.record, self.world.sleep):
            with self.assertRaises(OSError), rt._locked(self.world.record, self.world.sleep):
                self.fail("two holders")
            code, out = self.run_all("--only", "review")
            self.assertEqual((code, "REFUSED: the record cannot be changed" in out), (2, True))
        self.assertEqual((self.program.started, self.world.record.read_bytes()), ([], before))
        self.assertEqual(self.run_all("--only", "review")[0], 0)  # free again

    def test_a_writer_waits_for_the_other_one(self) -> None:
        with contextlib.ExitStack() as held:
            held.enter_context(rt._locked(self.world.record, self.world.sleep))
            self.world.sleep = lambda _s: held.close()
            self.assertEqual(self.run_all("--only", "review")[0], 0)

    def test_neg_a_record_that_cannot_be_read_in_the_middle_is_not_written_over(self) -> None:
        self.assertEqual(self.run_all()[0], 0)
        before = self.world.record.read_bytes()
        good = rt.read_rows(self.world.record)
        with mock.patch.object(rt, "read_rows", side_effect=[good, PermissionError]):
            code, out = self.run_all("--only", "review")
        self.assertEqual((code, "REFUSED: the record cannot be changed" in out), (2, True))
        self.assertEqual(self.world.record.read_bytes(), before)

    def test_neg_a_run_whose_answer_cannot_be_kept_is_refused_and_leaves_no_good_row(self) -> None:
        self.assertEqual(self.run_all("--only", "review")[0], 0)
        with contextlib.ExitStack() as held:
            self.during("review", lambda: held.enter_context(rt._locked(self.world.record, self.world.sleep)))
            code, out = self.run_all("--only", "review")
        self.assertEqual((code, "REFUSED: the record cannot be changed" in out), (2, True))
        self.assertEqual(self.rows()["review"]["result"], "not_finished")

    def test_neg_a_record_that_cannot_be_read_stops_the_run_before_any_folder_is_made(self) -> None:
        with mock.patch.object(rt, "read_rows", side_effect=PermissionError):
            code, out = self.run_all("--only", "review")
        self.assertEqual((code, "REFUSED: the last record cannot be read" in out), (2, True))
        self.assertNotIn("trial folder:", out)

    def test_neg_a_damaged_row_of_another_seam_is_dropped_by_the_next_write(self) -> None:
        self.assertEqual(self.run_all()[0], 0)
        record = json.loads(self.world.record.read_bytes())
        record["seams"]["plan"] = {"result": "ok"}
        self.world.record.write_text(json.dumps(record), encoding="ascii")
        self.assertEqual(self.run_all("--only", "review")[0], 0)
        self.assertEqual(set(record["seams"]) - set(json.loads(self.world.record.read_bytes())["seams"]), {"plan"})

    def test_a_folder_without_a_drive_letter_has_one_spelling(self) -> None:
        folder = Path("/work/real-tools-ab12")
        self.assertEqual(rt._spellings(folder), [folder])


# --- every place that starts a program --------------------------------------
_RUN = {"Popen", "run", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
_ANY = {"CreateProcessW", "create_subprocess_exec", "create_subprocess_shell", "ShellExecuteW", "ShellExecuteExW",
        "launch_owned"}


def _starts(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute):
        owner = node.value.id if isinstance(node.value, ast.Name) else ""
        return (node.attr in _ANY or ("subprocess" in owner and node.attr in _RUN) or
                (owner == "os" and (node.attr.startswith(("spawn", "exec")) or
                                    node.attr in ("system", "popen", "startfile"))))
    if isinstance(node, ast.ImportFrom):
        return node.module == "subprocess"
    if isinstance(node, ast.Import):  # a name under which the rule above would not see it
        return any(one.name == "subprocess" and "subprocess" not in (one.asname or one.name) for one in node.names)
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "start" and
            len(node.args) >= 4)  # a runner of the workers: start(argv, cwd, env, stdin, verify)


def places(root: Path) -> set[str]:
    """"path:qualified name" of each function below root that starts any program."""
    found: set[str] = set()

    def walk(node: ast.AST, names: tuple[str, ...], path: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = (*names, node.name)
        if _starts(node):
            found.add(f"{path}:{'.'.join(names)}")
        for name, value in ast.iter_fields(node):
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, ast.AST) and name not in ("annotation", "returns"):
                    walk(child, names, path)

    for file in sorted(root.rglob("*.py")):
        walk(ast.parse(file.read_bytes()), (), file.relative_to(root.parent).as_posix())
    return found


LATER = "starts claude or codex outside the six steps of a job; not tried yet, see OPEN ISSUES of REALSEAM1"
OTHER = "starts another program than claude or codex"
PASS_ON = "passes on what its caller built; the caller is the place"
EXCEPTIONS = {
    **dict.fromkeys((
        "brain_runtime.py:adapter._run", "codex.py:_app_server", "codex.py:_catalog",
        "codex.py:CodexIntentAdapter._complete", "connectors/claude_code.py:ClaudeCodeConnector._auth_status",
        "connectors/claude_code.py:ClaudeCodeConnector._run_process",
        "connectors/claude_code.py:ClaudeCodeConnector._run_warm", "intent.py:ClaudeIntentAdapter._run_process",
        "intent.py:claude_model_catalog", "work_scout.py:run_scout", "workers/codex.py:CodexWriterWorker.start"), LATER),
    **dict.fromkeys((
        "brain_runtime.py:_end_tree", "cmd_run.py:_spawn_owned", "contract_dialog.py:ContractDialog.__init__",
        "desktop_win32.py:Win32Desktop.launch", "engine_proc.py:Engine._start", "engine_proc.py:_end_tree",
        "face/launch.py:run", "face/local_service.py:start_owned", "face/shell.py:main.start_service",
        "face/tg_render.py:_run_child", "github_cli.py:_run", "github_cli.py:observed_github_identity",
        "github_cli.py:run_operation_plan", "gmail_cli.py:_run", "gmail_cli.py:gmail_controlled_login",
        "gmail_cli.py:gmail_route_check", "gmail_cli.py:observed_gmail_identity", "gmail_cli.py:run_operation_plan",
        "job_sources.py:WorkRuns._spawn", "n6_ffrehearse.py:sandbox_git.run", "stage_git.py:_pipe",
        "stage_git.py:_spawn", "ui/i18n.py:update_catalogs", "voice_decode.py:decode",
        "write_stage.py:StageManager._git"), OTHER),
    **dict.fromkeys((
        "owned_process.py:", "owned_process.py:launch_owned", "work_intake.py:_Runner.start",
        "work_live_writer.py:_Kept.start"), PASS_ON),
}


def unknown_places(found: set[str], exceptions: dict[str, str]) -> set[str]:
    return found - {seam.place for seam in rt.SEAMS} - {f"jarvis/{name}" for name in exceptions}


class PlaceTests(unittest.TestCase):
    def test_every_place_has_a_row_or_a_reason(self) -> None:
        found = places(rt.ROOT / "jarvis")
        self.assertEqual(unknown_places(found, EXCEPTIONS), set())
        self.assertEqual({seam.place for seam in rt.SEAMS} - found, set(), "a row whose place is gone")
        self.assertEqual({f"jarvis/{name}" for name in EXCEPTIONS} - found, set(), "an exception whose place is gone")
        self.assertTrue(all(EXCEPTIONS.values()))

    def test_neg_a_new_place_that_starts_a_program_without_a_row_is_red(self) -> None:
        for body in ("subprocess.Popen(['claude'])", "_subprocess.run(['codex'])", "os.startfile('claude')",
                     "os.spawnv(0, 'x', [])", "runner.start(['claude'], cwd, env, 'text', check)",
                     "owned_process.launch_owned(['codex'])", "from subprocess import run", "import subprocess as sp",
                     "start = subprocess.Popen", "asyncio.create_subprocess_exec('claude')"):
            with self.subTest(body), tempfile.TemporaryDirectory() as made:
                package = Path(made) / "jarvis" / "workers"
                package.mkdir(parents=True)
                (package / "claude.py").write_text(
                    f"class ClaudeWriterWorker:\n    def start(self):\n        {body}\n"
                    f"    def again(self):\n        {body}\n", encoding="utf-8")
                found = places(package.parent)
                self.assertEqual(len(found), 2)  # the known place, and the new one beside it
                self.assertEqual(unknown_places(found, EXCEPTIONS), {"jarvis/workers/claude.py:ClaudeWriterWorker.again"})


if __name__ == "__main__":
    unittest.main()
