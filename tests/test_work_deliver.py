"""AC7DELIVER1: a finished commit in a new folder with an honest one-page summary. Temp dirs only."""
from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import work_deliver
from jarvis.clarify import MAX_EXAMPLES, MAX_TEXT, AcceptanceExample, ProjectBrief
from jarvis.work_checks import CheckResult, run_check
from jarvis.work_deliver import PAGE, RESULT, Delivered, DeliverRefused, deliver

if sys.platform == "win32":
    import _winapi

ASKED = ("python", "-m", "unittest", "tests.test_a")
GREEN = CheckResult(argv=(r"C:\Python\python.exe", *ASKED[1:]), runner="unittest", exit_code=0,
                    duration_s=0.1, stdout="", stderr="Ran 2 tests in 0.001s\n\nOK\n",
                    truncated=False, timed_out=False)
PYTEST = ("python", "-m", "pytest", "tests/test_a.py")
NPM = ("npm", "test")
RUFF = ("ruff", "check", "say.py")
UNCLEAR = "BELİRSİZ, kontrol çalıştı ama örneğin geçtiğini kanıtlamadı."
NPM_UNCLEAR = "BELİRSİZ, npm testi hatasız bitti (kod 0) ama kaç testin koştuğunu doğrulayamam."
NODE = "# tests 2\n# pass 2\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n# duration_ms 5\n"
JEST = "Test Suites: 1 passed, 1 total\nTests:       2 passed, 2 total\nTime:        0.5 s\n"
VITEST = " Test Files  1 passed (1)\n      Tests  2 passed (2)\n   Duration  300ms\n"
MOCHA = "  sayma\n    \u2714 bos\n    \u2714 uc\n\n\n  2 passing (5ms)\n\n"
BRIEF = ProjectBrief(goal="Notlarımı sayan bir araç",
                     acceptance_examples=(AcceptanceExample("üç not varsa 3 yazar", check="sayı testi"),))
RUN = ("python say.py",)
FILES = {"say.py": b"print(3)\r\n", PAGE: b"projenin kendi dosyasi\n", "alt/veri.bin": bytes(range(256))}


def result(**changes) -> CheckResult:
    return dataclasses.replace(GREEN, **changes)


def npm(stdout: str = "", **changes) -> CheckResult:
    """An ``npm test`` run as ``run_check`` returns it: no runner name, npm's own header first."""
    return result(**{"argv": (r"C:\n\npm.cmd", "test"), "runner": None, "stderr": "",
                     "stdout": "\n> say@1.0.0 test\n> run-tests\n\n" + stdout, **changes})


def ruff(**changes) -> CheckResult:
    return result(**{"argv": (r"C:\t\ruff.exe", "check", "say.py"), "runner": None, "stderr": "", **changes})


def snapshot(root: Path) -> dict:
    return {str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
            for path in root.rglob("*")}


class WorkDeliverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """One two-commit repository; every test works on its own copy."""
        tmp = tempfile.TemporaryDirectory(dir=os.environ["TEMP"])
        cls.addClassCleanup(tmp.cleanup)
        cls.repo = cls.template = Path(tmp.name).resolve() / "repo"
        cls.repo.mkdir()
        cls.git("init", "-q", "--template=")
        for name, data in FILES.items():
            (cls.repo / name).parent.mkdir(exist_ok=True)
            (cls.repo / name).write_bytes(data)
        cls.first = cls.commit("one")
        (cls.repo / "say.py").write_bytes(b"print(4)\n")
        cls.second = cls.commit("two")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ["TEMP"])
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.repo = self.home / "repo"
        shutil.copytree(self.template, self.repo)
        self.out = self.home / "out"
        self.out.mkdir()
        self.dest = self.out / "teslim"

    @classmethod
    def git(cls, *args) -> str:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="t",
                   GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        return subprocess.run([shutil.which("git"), "-C", str(cls.repo), *args], env=env,
                              capture_output=True, check=True).stdout.decode().strip()

    @classmethod
    def commit(cls, message: str) -> str:
        cls.git("-c", "core.autocrlf=false", "add", "-A")
        cls.git("commit", "-q", "-m", message)
        return cls.git("rev-parse", "HEAD")

    def deliver(self, **changes):
        args = {"repo": self.repo, "commit": self.first, "dest": self.dest, "brief": BRIEF,
                "checks": ((ASKED, GREEN),), "how_to_run": RUN, **changes}
        return deliver(args.pop("repo"), args.pop("commit"), args.pop("dest"), **args)

    def refused(self, code: str, **changes) -> None:
        """The exact code, and nothing at all was written or changed."""
        before = snapshot(self.home)
        got = self.deliver(**changes)
        self.assertIs(type(got), DeliverRefused, got)
        self.assertEqual(got.code, code, got)
        self.assertEqual(snapshot(self.home), before)

    def verdict(self, check: CheckResult | None, requested=ASKED, manual=False) -> str:
        """The verdict line of a one-example delivery into a fresh folder."""
        brief = ProjectBrief(goal="g", acceptance_examples=(AcceptanceExample("e", "c", manual),))
        dest = self.out / f"v{len(list(self.out.iterdir()))}"
        got = self.deliver(dest=dest, brief=brief, checks=((requested, check),))
        self.assertIs(type(got), Delivered, got)
        lines = [line for line in got.page.read_text("utf-8").splitlines() if "Sonuç:" in line]
        self.assertEqual(len(lines), 1)
        return lines[0].split("Sonuç: ")[1]

    # --- the destination ---

    def test_existing_folder_is_never_overwritten(self):
        self.dest.mkdir()
        self.refused("destination_exists")  # even an empty one
        (self.dest / "mine.txt").write_bytes(b"mine")
        self.refused("destination_exists")
        self.dest = self.out / "file"
        self.dest.write_bytes(b"mine")
        self.refused("destination_exists")

    def test_folder_that_appears_during_the_export_is_not_replaced(self):
        real = work_deliver.export_commit

        def slow(*args):
            real(*args)
            self.dest.mkdir()
        with mock.patch.object(work_deliver, "export_commit", slow):
            self.assertEqual(self.deliver().code, "delivery_failed")
        self.assertEqual(snapshot(self.out), {"teslim": None})

    def test_linked_destination_is_refused(self):
        done = self.deliver()
        link = self.home / "link"
        _winapi.CreateJunction(str(self.out), str(link))
        self.addCleanup(os.rmdir, link)
        self.refused("linked_path", dest=link / "yeni")  # a link in a parent
        self.refused("linked_path", dest=link)
        self.refused("linked_path", dest=link / done.folder.name)  # even to a real delivery

    def test_destination_that_cannot_be_examined_is_refused(self):
        real = os.lstat

        def denied(path, *args, **kwargs):
            if Path(path) == self.dest:
                raise PermissionError(13, "denied")
            return real(path, *args, **kwargs)
        before = snapshot(self.home)
        with mock.patch.object(work_deliver.os, "lstat", denied):
            self.assertEqual(self.deliver().code, "unreadable_path")
        self.assertEqual(snapshot(self.home), before)
        self.refused("unreadable_path", dest="C:\\" + "a" * 40000)
        self.refused("delivery_failed", repo="C:\\" + "a" * 40000)

    def test_path_that_is_not_plain_and_absolute_is_refused(self):
        for bad in (None, 3, b"C:\\x", "", "teslim", "C:teslim", "C:\\", r"\\server\share\x",
                    rf"\\?\{self.dest}", rf"{self.out}\a\..\b", f"{self.dest}.", f"{self.dest}\0x",
                    f"{self.dest}:x", r"C:\NUL"):
            with self.subTest(bad=bad):
                self.refused("bad_path", dest=bad)
                self.refused("bad_path", repo=bad)

    def test_destination_inside_the_repository_is_refused(self):
        self.refused("inside_repo", dest=self.repo / "teslim")
        self.refused("inside_repo", dest=str(self.repo).upper() + r"\alt\teslim")

    def junction(self, name: str, target: Path) -> Path:
        """A junction with exactly this name: only the prefix keeps an ending space or dot."""
        link = self.out / name
        _winapi.CreateJunction(str(target), rf"\\?\{link}")
        self.addCleanup(os.rmdir, rf"\\?\{link}")
        return link

    def test_linked_parent_whose_name_windows_changes_is_refused(self):
        for name in ("bag ", "bag."):
            with self.subTest(name=name):
                link = self.junction(name, self.repo)
                self.refused("bad_path", dest=link / "teslim")
                self.refused("bad_path", repo=link / "alt")

    def test_name_that_windows_does_not_keep_is_refused(self):
        for name in ("a ", "a.", " a", "a\tb", "a\u200bb", "a<b", "a>b", 'a"b', "a|b", "a?b", "a*b", "a:b",
                     "NUL", "nul.txt", "aux .x", "Con", "PRN", "COM1", "lpt9.a.b", "CONIN$", "conout$.x"):
            for bad in (self.out / name / "teslim", self.out / name):
                with self.subTest(bad=bad):
                    self.refused("bad_path", dest=bad)
                    self.refused("bad_path", repo=bad)

    def test_name_that_windows_keeps_is_accepted(self):
        for name in ("a b", ".a", "a.b", "COM10", "nulls", "çıktı~1"):
            with self.subTest(name=name):
                self.assertIs(type(self.deliver(dest=self.out / name / "teslim")), Delivered)

    def test_repository_is_found_by_identity_without_the_name_rule(self):
        links = self.junction("bag ", self.repo), self.junction("alt ", self.repo / "alt")
        with mock.patch.object(work_deliver, "_kept", lambda part: True):
            for link in links:
                for dest in (link / "teslim", link / "yeni" / "teslim"):
                    with self.subTest(dest=dest):
                        self.refused("inside_repo", dest=dest)

    def test_failing_identity_walk_is_refused(self):
        with mock.patch.object(work_deliver.os.path, "samefile", side_effect=PermissionError(13, "denied")):
            self.refused("delivery_failed", dest=self.out / "yeni" / "teslim")

    def test_identity_walk_that_finds_no_folder_is_refused(self):
        real = os.path.realpath

        def missing(path, *, strict=False):
            if str(path).startswith("\\\\?\\"):  # only the walk asks in this form
                raise FileNotFoundError(path)
            return real(path)
        with mock.patch.object(work_deliver.os.path, "realpath", missing):
            self.refused("delivery_failed", dest=self.out / "yeni" / "teslim")

    # --- the delivery ---

    def test_folder_holds_the_result(self):
        self.dest = self.home / "JARVIS-Projeler" / "teslim"  # the parent is made too
        got = self.deliver()
        self.assertEqual(got, Delivered(self.dest, self.dest / PAGE, self.first))
        files = {name: data for name, data in snapshot(self.dest / RESULT).items() if data is not None}
        self.assertEqual(files, {str(Path(name)): data for name, data in FILES.items()})
        self.assertEqual({path.name for path in self.dest.iterdir()}, {PAGE, RESULT})
        self.assertEqual([path.name for path in self.dest.parent.iterdir()], ["teslim"])
        self.assertEqual(got.page.read_text("utf-8").splitlines(), [
            f"JARVIS TESLİM ÖZETİ, commit {self.first}", "",
            "Ne istendi:", "  Notlarımı sayan bir araç", "",
            "Örnekler:", "  1. üç not varsa 3 yazar",
            "     Kontrol: python -m unittest tests.test_a", "     Sonuç: GEÇTİ.", "",
            f"Klasör: {self.dest / RESULT}", "",
            "Nasıl çalıştırılır (sonuc klasöründe; JARVIS bunu senin için başlatmadı):",
            "  python say.py"])

    def test_user_branch_is_unchanged(self):
        (self.repo / "say.py").write_bytes(b"unsaved work\n")
        (self.repo / "new.txt").write_bytes(b"untracked\n")
        before = snapshot(self.repo)
        self.assertIs(type(self.deliver()), Delivered)
        self.assertEqual(snapshot(self.repo), before)

    def test_second_delivery_of_one_commit_returns_the_first(self):
        first = self.deliver()
        (self.dest / RESULT / "say.py").write_bytes(b"edited by the user\n")
        before = snapshot(self.home)
        self.assertEqual(self.deliver(how_to_run=("başka",)), first)
        self.assertEqual(snapshot(self.home), before)
        self.refused("destination_exists", commit=self.second)

    def test_folder_that_only_looks_like_a_delivery_is_refused(self):
        page = self.deliver().page
        text = page.read_bytes()
        shutil.rmtree(self.dest / RESULT)
        self.refused("destination_exists")
        (self.dest / RESULT).write_bytes(b"a file")
        self.refused("destination_exists")
        os.unlink(self.dest / RESULT)
        _winapi.CreateJunction(str(self.repo), str(self.dest / RESULT))
        self.refused("destination_exists")
        os.rmdir(self.dest / RESULT)
        (self.dest / RESULT).mkdir()
        self.assertIs(type(self.deliver()), Delivered)  # control: whole again
        page.unlink()
        page.mkdir()
        self.refused("destination_exists")
        page.rmdir()
        page.write_bytes(text)
        info, real = os.lstat(page), work_deliver._linked  # a file link needs a right not every machine has
        with mock.patch.object(work_deliver, "_linked",
                               lambda other: os.path.samestat(other, info) or real(other)):
            self.refused("destination_exists")

    def test_interrupted_delivery_leaves_nothing_and_the_next_call_delivers(self):
        self.dest = self.out / "yeni" / "alt" / "teslim"
        for step in ("export_commit", "os.rename"):
            with self.subTest(step=step):
                with mock.patch(f"jarvis.work_deliver.{step}", side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        self.deliver()
                self.assertEqual(snapshot(self.out), {})
        self.assertIs(type(self.deliver()), Delivered)

    def test_failed_delivery_is_a_refusal_that_leaves_nothing(self):
        """No parent folder that the call made stays, and ``out``, empty and there before, does."""
        no_repo = self.home / "no_repo"
        no_repo.mkdir()
        for dest in (self.dest, self.out / "yeni" / "alt" / "teslim"):
            self.refused("delivery_failed", repo=no_repo, dest=dest)
            for step, error in (("export_commit", ValueError("x")), ("os.rename", PermissionError(13, "x"))):
                with self.subTest(step=step, dest=dest):
                    with mock.patch(f"jarvis.work_deliver.{step}", side_effect=error):
                        self.refused("delivery_failed", dest=dest)

    def test_unknown_commit_is_refused_before_a_folder_is_made(self):
        real = Path.mkdir

        def watched(path, *args, **kwargs):  # git itself runs in a scratch folder elsewhere
            if path.is_relative_to(self.out):
                raise AssertionError("a folder was made")
            real(path, *args, **kwargs)
        with mock.patch.object(Path, "mkdir", watched):
            self.refused("delivery_failed", commit="0" * 40, dest=self.out / "yeni" / "teslim")

    def test_parents_made_before_a_failing_one_are_taken_away(self):
        real = os.mkdir

        def denied(path, *args, **kwargs):
            if Path(path).name == "alt" and Path(path).parent.exists():  # "yeni" is made by then
                raise PermissionError(13, "denied")
            real(path, *args, **kwargs)
        with mock.patch.object(os, "mkdir", denied):
            self.refused("delivery_failed", dest=self.out / "yeni" / "alt" / "teslim")

    def test_parent_that_got_a_file_of_someone_else_stays(self):
        dest = self.out / "yeni" / "alt" / "teslim"

        def slow(*args):
            (dest.parent / "mine.txt").write_bytes(b"mine")
            raise ValueError("x")
        with mock.patch.object(work_deliver, "export_commit", slow):
            self.assertEqual(self.deliver(dest=dest).code, "delivery_failed")
        self.assertEqual(snapshot(self.out), {"yeni": None, r"yeni\alt": None, r"yeni\alt\mine.txt": b"mine"})

    def test_parent_that_another_call_makes_meanwhile_stays(self):
        real = os.mkdir

        def raced(path, *args, **kwargs):
            if Path(path).name == "yeni":
                real(path)  # the other call is faster, so ours gets FileExistsError
            real(path, *args, **kwargs)
        dest = self.out / "yeni" / "alt" / "teslim"
        with mock.patch.object(os, "mkdir", raced):
            with mock.patch.object(work_deliver, "export_commit", side_effect=ValueError("x")):
                self.assertEqual(self.deliver(dest=dest).code, "delivery_failed")
            self.assertEqual(snapshot(self.out), {"yeni": None})
            os.rmdir(self.out / "yeni")
            self.assertIs(type(self.deliver(dest=dest)), Delivered)

    def test_shared_parent_that_another_call_takes_away_is_made_again(self):
        dest = self.out / "yeni" / "alt" / "teslim"
        real = os.mkdir
        for times in (3, 1):  # every try, then only the first one
            left = [times]

            def raced(path, *args, **kwargs):
                if Path(path).parent == dest.parent and left[0]:
                    left[0] -= 1
                    os.rmdir(dest.parent)
                real(path, *args, **kwargs)
            with self.subTest(times=times), mock.patch.object(os, "mkdir", raced):
                if times == 3:
                    with mock.patch.object(work_deliver, "export_commit") as export:
                        self.refused("delivery_failed", dest=dest)
                    export.assert_not_called()
                else:
                    self.assertIs(type(self.deliver(dest=dest)), Delivered)
            self.assertEqual(left, [0])

    def test_destination_too_deep_for_mkdir_is_refused(self):
        self.refused("delivery_failed", dest=str(self.out) + r"\a" * 1200)

    # --- the page ---

    def test_summary_never_claims_an_unrun_check(self):
        self.assertTrue(self.verdict(GREEN).startswith("GEÇTİ"))  # control
        self.assertTrue(self.verdict(None).startswith("ÇALIŞTIRILMADI"))
        self.assertTrue(self.verdict(None, None).startswith("ÇALIŞTIRILMADI"))

    def test_failed_or_stopped_check_is_not_passed(self):
        self.assertTrue(self.verdict(result(exit_code=1)).startswith("GEÇMEDİ"))
        stopped = "GEÇMEDİ, kontrol süresi içinde bitmedi."
        self.assertEqual(self.verdict(result(exit_code=None)), stopped)
        self.assertEqual(self.verdict(result(timed_out=True)), stopped)

    def test_green_exit_that_proves_nothing_is_unclear(self):
        python = (GREEN.argv[0], *PYTEST[1:])
        green = "1 passed in 0.01s\n"
        control = result(argv=python, runner="pytest", stderr="", stdout=green)
        self.assertEqual(self.verdict(control, PYTEST), "GEÇTİ.")
        for stdout in ("1 passed, 1 skipped in 0.01s\n", "1 passed, 1 xfailed in 0.01s\n",
                       "\x1b[32m1 passed\x1b[0m, \x1b[33m1 skipped\x1b[0m in 0.01s\n"):
            with self.subTest(stdout=stdout):
                self.assertEqual(self.verdict(dataclasses.replace(control, stdout=stdout), PYTEST), UNCLEAR)
        for changes in ({"truncated": True}, {"stderr": ""},
                        {"stderr": "Ran 0 tests in 0.000s\n\nOK\n"},
                        {"stderr": "Ran 2 tests in 0.001s\n\nOK (skipped=2)\n"},
                        {"stderr": "Ran 2 tests in 0.001s\n\nOK (expected failures=1)\n"},
                        {"stderr": "FAIL: test_x (tests.test_a.T.test_x)\nRan 2 tests in 0.001s\n\n"
                                   "FAILED (failures=1)\n"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.verdict(result(**changes)), UNCLEAR)

    def test_pytest_deselected_tests_are_accepted(self):
        check = result(argv=(GREEN.argv[0], *PYTEST[1:]), runner="pytest", stderr="",
                       stdout="1 passed, 9 deselected in 0.01s\n")
        self.assertEqual(self.verdict(check, PYTEST), "GEÇTİ.")

    def test_runner_that_is_not_the_one_of_the_command_is_unclear(self):
        for check, requested in ((result(runner="other"), ASKED), (result(runner=None), ASKED),
                                 (ruff(runner="other"), RUFF),
                                 (result(argv=(r"C:\t\tox.exe", "run"), runner=None, stdout=NODE), ("tox", "run"))):
            with self.subTest(argv=check.argv, runner=check.runner):
                self.assertEqual(self.verdict(check, requested), UNCLEAR)

    def test_ruff_goes_by_its_exit_code(self):
        self.assertEqual(self.verdict(ruff(), RUFF), "GEÇTİ.")
        self.assertEqual(self.verdict(ruff(exit_code=1), RUFF), "GEÇMEDİ, kontrol 1 koduyla bitti.")
        self.assertEqual(self.verdict(ruff(truncated=True), RUFF), UNCLEAR)
        for arg in ("--exit-zero", "@args.txt"):
            with self.subTest(arg=arg):
                self.assertEqual(self.verdict(ruff(argv=("ruff", "check", arg)), ("ruff", "check", arg)), UNCLEAR)

    def test_npm_run_is_never_called_passed(self):
        """Every output of both reviews: a script can print any of them, so none of them is a proof."""
        node0 = NODE.replace("pass 2", "pass 0")
        jest1 = JEST.replace("2 passed, 2", "1 passed, 1")
        for name, stdout in {
                # Outputs that read as green.
                "node": NODE, "jest": JEST, "vitest": VITEST, "mocha": MOCHA, "crlf": NODE.replace("\n", "\r\n"),
                "colour": VITEST.replace("Tests  2 passed", "\x1b[2mTests\x1b[22m  \x1b[1m\x1b[32m2 passed\x1b[39m"),
                "a title like a total": "  Tests 2FA login\n" + MOCHA,
                "a title like a count": "  Tests 2 new features\n" + MOCHA,
                "a title like an error": "  Errors 404 page\n" + JEST,
                "a title like a failure": "  3 failing requests are retried\n" + MOCHA,
                "a log line like a failure": "# fail 3 times, then recover\n" + NODE,
                "jest, one skipped": JEST.replace("2 passed, 2", "1 skipped, 1 todo, 2 passed, 4"),
                "vitest, one skipped": VITEST.replace("2 passed (2)", "2 passed | 1 skipped (3)"),
                # Outputs that were wrongly read as green.
                "vitest, a word before failed": "Tests  1 passed | 1 test failed (2)\n",
                "vitest, expected fail": VITEST.replace("2 passed (2)", "1 passed | 1 expected fail (2)"),
                "mocha, failing in the brackets": "  1 passing (1 failing)\n",
                "jest, total of zero": "Tests: 2 passed, 0 total\n",
                "vitest, total below the passed count": "Tests  2 passed (1)\n",
                "node, total of zero": "# tests 0\n# pass 1\n# fail 0\n",
                "node, not ok": "not ok 1 - x\n# tests 1\n# pass 1\n# fail 0\n",
                "jest, snapshot failed": "Snapshots:   1 failed, 1 total\n" + JEST,
                "second runner, prefixed failing": jest1 + "web:test: 0 passing (5ms)\nweb:test: 1 failing\n",
                "second runner, newer node failed": jest1 + "\u2139 pass 0\n\u2139 fail 2\n",
                # Outputs that show nothing or a failure.
                "empty": "", "echo stub": "tests passed\n", "truncated words": "5 passing students\n",
                "node, zero": node0.replace("tests 2", "tests 0"),
                "node, only skipped": node0.replace("skipped 0", "skipped 2"),
                "node, only todo": node0.replace("todo 0", "todo 2"),
                "node, one failed": NODE.replace("fail 0", "fail 1"),
                "node, no fail line": NODE.replace("# fail 0\n", ""),
                "node, cancelled": NODE.replace("cancelled 0", "cancelled 1"),
                "jest, zero": JEST.replace("2 passed, 2", "0"),
                "jest, only skipped": JEST.replace("2 passed, 2", "2 skipped, 2"),
                "jest, only todo": JEST.replace("2 passed, 2", "2 todo, 2"),
                "jest, one failed": JEST.replace("2 passed, 2", "1 failed, 1 passed, 2"),
                "jest, suite failed": JEST.replace("1 passed, 1", "1 failed, 1 passed, 2"),
                "jest, no total": JEST.replace(", 2 total", ""),
                "vitest, zero": VITEST.replace("2 passed (2)", "no tests"),
                "vitest, only skipped": VITEST.replace("2 passed (2)", "2 skipped (2)"),
                "vitest, one failed": VITEST.replace("2 passed (2)", "1 failed | 1 passed (2)"),
                "vitest, file failed": VITEST.replace("1 passed (1)", "1 failed | 1 passed (2)"),
                "vitest, error outside a test": VITEST + "     Errors  1 error\n",
                "vitest, type error": VITEST + "Type Errors  1 error\n",
                "mocha, zero": MOCHA.replace("2 passing", "0 passing"),
                "mocha, only pending": MOCHA.replace("2 passing (5ms)", "0 passing (5ms)\n  2 pending"),
                "mocha, one failed": MOCHA + "  1 failing\n",
                "two totals, one zero": NODE + MOCHA.replace("2 passing", "0 passing"),
                "two totals, one empty": VITEST + VITEST.replace("2 passed (2)", "no tests"),
                "two totals, both green": JEST + MOCHA,
                "the same total twice": NODE + NODE,
                "second runner, tape failed": JEST + "# pass  2\n# fail  1\n",
                "second runner, playwright failed": JEST + "  1 failed\n  3 passed (5.2s)\n",
                "second runner, workspace failed": VITEST + "web:test: Tests:       1 failed, 4 passed, 5 total\n",
                "second script, npm error": JEST + "npm error Lifecycle script `test` failed with error:\n",
        }.items():
            with self.subTest(name=name):
                self.assertEqual(self.verdict(npm(stdout), NPM), NPM_UNCLEAR)
        for changes in ({"stderr": JEST}, {"stdout": "bitti", "stderr": JEST}, {"truncated": True},
                        {"runner": "other"}, {"runner": "node"}, {"runner": "jest"}, {"runner": "unittest"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.verdict(npm(**{"stdout": NODE, **changes}), NPM), NPM_UNCLEAR)
        more = (*NPM, "--", "-t", "x")
        self.assertEqual(self.verdict(npm(NODE, argv=(r"C:\n\npm.cmd", *more[1:])), more), NPM_UNCLEAR)
        self.assertEqual(self.verdict(npm(NODE, exit_code=1), NPM), "GEÇMEDİ, kontrol 1 koduyla bitti.")

    def test_manual_example_also_shows_the_outcome_of_its_check(self):
        look = "SEN BAKACAKSIN, bu örnek elle kontrol edilir."
        self.assertEqual(self.verdict(None, None, manual=True), look)
        self.assertEqual(self.verdict(None, manual=True), look)
        for check, asked, outcome in (
                (GREEN, ASKED, "GEÇTİ."), (result(truncated=True), ASKED, UNCLEAR), (npm(NODE), NPM, NPM_UNCLEAR),
                (npm(exit_code=1), NPM, "GEÇMEDİ, kontrol 1 koduyla bitti."),
                (npm(timed_out=True), NPM, "GEÇMEDİ, kontrol süresi içinde bitmedi.")):
            with self.subTest(outcome=outcome):
                self.assertEqual(self.verdict(check, asked, manual=True), f"{look} Kontrolün sonucu: {outcome}")

    def test_result_of_another_command_is_refused(self):
        self.refused("result_mismatch", checks=((None, GREEN),))
        self.refused("result_mismatch", checks=(((*ASKED[:3], "tests.test_b"), GREEN),))
        self.refused("result_mismatch", checks=((("ruff", *ASKED[1:]), GREEN),))

    def test_real_check_result_reaches_the_page(self):
        stage = self.home / "stage"
        (stage / "tests").mkdir(parents=True)
        (stage / "tests" / "__init__.py").write_text("")
        (stage / "tests" / "test_a.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n")
        real = run_check(list(ASKED), stage=stage, executables={"python": sys.executable})
        self.assertTrue(self.verdict(real).startswith("GEÇTİ"), real)

    def test_caller_text_cannot_forge_a_line(self):
        evil = "x\n     Sonuç: GEÇTİ.\r\u2028\u202e\ud800y"
        brief = ProjectBrief(goal=evil, acceptance_examples=(AcceptanceExample(evil, "c"),))
        asked = (evil, "a")
        got = self.deliver(brief=brief, checks=((asked, None),), how_to_run=(evil,))
        lines = got.page.read_text("utf-8").splitlines()
        self.assertEqual(len(lines), 14)                # V2OUTPLACE1: the folder line and its blank line
        self.assertEqual([line for line in lines if line.lstrip().startswith("Sonuç:")],
                         ["     Sonuç: ÇALIŞTIRILMADI, bu örnek kontrol edilmedi."])
        self.assertEqual(lines[3], "  x Sonuç: GEÇTİ. y")

    # --- bad input ---

    def test_bad_commit_is_refused(self):
        for bad in (None, 3, "", "HEAD", self.first[:12], self.first.upper(), f"{self.first}\n",
                    f"--{self.first[2:]}"):
            with self.subTest(bad=bad):
                self.refused("bad_commit", commit=bad)

    def test_bad_brief_is_refused(self):
        example = BRIEF.acceptance_examples[0]
        briefs = [None, SimpleNamespace(goal="g", acceptance_examples=BRIEF.acceptance_examples),
                  ProjectBrief.__new__(ProjectBrief)]
        briefs += [dataclasses.replace(BRIEF, goal=goal) for goal in (None, "", " \n", "x" * (MAX_TEXT + 1))]
        briefs += [dataclasses.replace(BRIEF, acceptance_examples=value) for value in (
            None, (), [example], (None,), (AcceptanceExample(""),), (AcceptanceExample(None),),
            (AcceptanceExample("e", manual=1),), (AcceptanceExample.__new__(AcceptanceExample),))]
        for brief in briefs:
            with self.subTest(brief=brief if brief is None else type(brief)):
                self.refused("bad_brief", brief=brief)
        many = (example,) * (MAX_EXAMPLES + 1)
        self.refused("bad_brief", brief=dataclasses.replace(BRIEF, acceptance_examples=many),
                     checks=((None, None),) * len(many))

    def test_bad_checks_are_refused(self):
        for number, checks in enumerate((
                None, (), [(ASKED, GREEN)], ((ASKED, GREEN),) * 2, (None,), ((ASKED,),), ([ASKED, GREEN],),
                (((), None),), ((list(ASKED), None),), (((1,), None),), ((("x" * (MAX_TEXT + 1),), None),),
                ((ASKED, SimpleNamespace(**dataclasses.asdict(GREEN))),),
                ((ASKED, CheckResult.__new__(CheckResult)),),
                ((ASKED, result(argv=())),), ((ASKED, result(argv=list(GREEN.argv))),),
                ((ASKED, result(argv=(1, *ASKED[1:]))),),
                ((ASKED, result(runner=1)),), ((ASKED, result(exit_code=False)),),
                ((ASKED, result(exit_code=10 ** 5000)),), ((ASKED, result(stdout=None)),),
                ((ASKED, result(stderr=b"")),), ((ASKED, result(truncated=0)),),
                ((ASKED, result(timed_out=None)),))):
            with self.subTest(number=number):
                self.refused("bad_checks", checks=checks)

    def test_bad_how_to_run_is_refused(self):
        for number, lines in enumerate((None, (), "python say.py", ["x"], (None,), ("",),
                                        ("x" * (MAX_TEXT + 1),), ("x",) * (MAX_EXAMPLES + 1))):
            with self.subTest(number=number):
                self.refused("bad_how_to_run", how_to_run=lines)

    def prepare(self, dest: Path | None = None):
        return work_deliver.prepare(self.repo, self.first, dest or self.dest, brief=BRIEF,
                                    checks=((ASKED, GREEN),), how_to_run=RUN)

    def test_neg_place_that_exists_is_not_prepared(self):
        first = self.deliver()
        self.assertIsInstance(first, Delivered)
        before = snapshot(self.home)
        got = self.prepare()  # deliver() would call this one done
        self.assertEqual("destination_exists", got.code)
        self.assertEqual(before, snapshot(self.home))

    def test_neg_place_that_appears_after_the_preparation_is_not_replaced(self):
        for name in ("folder", "file"):
            with self.subTest(name=name):
                dest = self.dest.with_name(name)
                ready = self.prepare(dest)
                dest.mkdir() if name == "folder" else dest.write_bytes(b"other")
                with mock.patch.object(work_deliver.os, "rename") as rename:
                    got = work_deliver.publish(ready)
                rename.assert_not_called()
                self.assertEqual("destination_exists", got.code)
                work_deliver.discard(ready)
                self.assertFalse(ready.work.exists())
                self.assertEqual(None if name == "folder" else b"other", snapshot(dest.parent)[name])

    def test_neg_failed_rename_leaves_the_prepared_folder_to_its_owner(self):
        ready = self.prepare()
        before = snapshot(ready.work)
        with mock.patch.object(work_deliver.os, "rename", side_effect=PermissionError("held")):
            got = work_deliver.publish(ready)
        self.assertEqual("delivery_failed", got.code)
        self.assertFalse(self.dest.exists())
        self.assertEqual(before, snapshot(ready.work))
        self.assertEqual(ready.done, work_deliver.publish(ready))

    def test_second_equal_delivery_is_already_delivered(self):
        first, second = self.prepare(), self.prepare()
        self.assertEqual(first.done, work_deliver.publish(first))
        before = snapshot(self.dest)
        with mock.patch.object(work_deliver.os, "rename") as rename:
            self.assertEqual(first.done, work_deliver.publish(second))
        rename.assert_not_called()
        work_deliver.discard(second)
        self.assertEqual(before, snapshot(self.dest))

    def test_neg_another_delivery_at_the_place_is_not_already_delivered(self):
        def page(text):
            return lambda: (self.dest / PAGE).write_text(text, encoding="utf-8")

        def longer():
            with open(self.dest / PAGE, "ab") as file:
                file.write(b"more\n")
        whole = work_deliver._HEADER + self.first + "\n"
        ready = self.prepare()
        for name, spoil in (("another page", page(whole + "another run\n")), ("a longer page", longer),
                            ("no result", lambda: shutil.rmtree(self.dest / RESULT)),
                            ("another commit", page(whole.replace(self.first, self.second)))):
            with self.subTest(name=name):
                self.assertIsInstance(self.deliver(), Delivered)
                spoil()
                self.assertEqual("destination_exists", work_deliver.publish(ready).code)
                shutil.rmtree(self.dest)

    def test_neg_link_to_an_equal_delivery_is_not_already_delivered(self):
        ready = self.prepare()
        there = self.deliver(dest=self.out / "there")
        _winapi.CreateJunction(str(there.folder), str(self.dest))
        self.addCleanup(os.rmdir, self.dest)
        self.assertEqual("destination_exists", work_deliver.publish(ready).code)

    def test_directory_link_is_refused_before_it_is_followed(self):
        there = self.deliver(dest=self.out / "real" / "there")
        link, real, seen = self.out / "link", os.lstat, []
        _winapi.CreateJunction(str(self.out / "real"), str(link))
        self.addCleanup(os.rmdir, link)
        direct = self.out / "direct"
        _winapi.CreateJunction(str(there.folder), str(direct))
        self.addCleanup(os.rmdir, direct)

        def lstat(path, *args, **given):
            seen.append(Path(path))
            return real(path, *args, **given)

        def opened(path, *args, **given):
            seen.append(Path(path))
            return open(path, *args, **given)
        for name, folder, turn in (("the folder", direct, direct), ("a parent", link / "there", link)):
            done = Delivered(folder, folder / PAGE, there.commit)
            for call in (lambda done=done: work_deliver._read_page(done),
                         lambda folder=folder: work_deliver._exists_unlinked(folder)):
                with self.subTest(name=name), mock.patch.object(work_deliver.os, "lstat", lstat), \
                        mock.patch.object(work_deliver, "open", opened, create=True):
                    seen.clear()
                    with self.assertRaises(work_deliver.DeliverRefused) as caught:
                        call()
                    self.assertEqual("linked_path", caught.exception.code)
                    self.assertIn(turn, seen)
                    self.assertEqual([], [path for path in seen if turn in path.parents])  # nothing behind it

    def test_neg_unreadable_page_at_the_place_is_not_already_delivered(self):
        ready = self.prepare()
        self.assertIsInstance(self.deliver(), Delivered)
        os.remove(self.dest / PAGE)
        self.assertEqual("destination_exists", work_deliver.publish(ready).code)
        os.mkdir(self.dest / PAGE)
        self.assertEqual("destination_exists", work_deliver.publish(ready).code)

    def test_neg_prepared_page_on_the_disk_proves_nothing(self):
        def linked(work):
            os.remove(work / PAGE)
            os.link(self.dest / PAGE, work / PAGE)
        for name, spoil in (("missing", lambda work: os.remove(work / PAGE)), ("linked", linked)):
            with self.subTest(name=name):
                ready = self.prepare()
                self.assertIsInstance(self.deliver(), Delivered)
                with open(self.dest / PAGE, "ab") as file:
                    file.write(b"another run\n")
                spoil(ready.work)
                self.assertEqual("destination_exists", getattr(work_deliver.publish(ready), "code", "delivered"))
                with mock.patch.object(work_deliver.os.path, "lexists", return_value=False):  # it came just now
                    self.assertEqual("delivery_failed", getattr(work_deliver.publish(ready), "code", "delivered"))
                shutil.rmtree(self.dest)
                work_deliver.discard(ready)

    def test_prepared_page_is_kept_in_memory(self):
        ready = self.prepare()
        self.assertEqual((ready.work / PAGE).read_bytes(), ready.page)
        self.assertIsInstance(self.deliver(), Delivered)
        shutil.rmtree(ready.work)
        self.assertEqual(ready.done, work_deliver.publish(ready))
        without = work_deliver.Prepared(ready.work, ready.done, ready.made)
        for size in (0, len(ready.page)):  # no bytes are equal to nothing, not even to an empty page
            os.truncate(self.dest / PAGE, size)
            self.assertEqual("destination_exists", work_deliver.publish(without).code)

    def test_neg_place_that_is_swapped_before_the_read_is_not_already_delivered(self):
        ready, there = self.prepare(), self.deliver(dest=self.out / "there")
        aside = self.out / "aside"

        def folder():
            os.rename(self.dest, aside)
            _winapi.CreateJunction(str(there.folder), str(self.dest))

        def page():
            os.remove(self.dest / PAGE)
            os.link(there.page, self.dest / PAGE)

        def result():
            os.rename(self.dest / RESULT, aside)
            _winapi.CreateJunction(str(there.folder / RESULT), str(self.dest / RESULT))
        for name, swap, junction in (("folder", folder, self.dest), ("page", page, None),
                                     ("result", result, self.dest / RESULT)):
            with self.subTest(name=name):
                self.assertIsInstance(self.deliver(), Delivered)
                swaps = [swap]

                def late(path, *args, **given):
                    if swaps:
                        swaps.pop()()
                    return open(path, *args, **given)
                with mock.patch.object(work_deliver, "open", late, create=True):
                    got = work_deliver.publish(ready)
                self.assertEqual([], swaps)
                if junction:
                    os.rmdir(junction)
                    shutil.rmtree(aside)
                shutil.rmtree(self.dest, ignore_errors=True)
                self.assertEqual("destination_exists", getattr(got, "code", "delivered"))

    def test_neg_folder_that_is_a_link_only_at_the_second_look_is_refused(self):
        ready, real, looks = self.prepare(), os.lstat, []
        self.assertIsInstance(self.deliver(), Delivered)
        self.assertEqual(ready.done, work_deliver.publish(ready))
        other = self.out / "other"
        _winapi.CreateJunction(str(self.out), str(other))
        link = real(other)
        os.rmdir(other)

        def opened(path, *args, **given):
            looks.append(link)  # the next look at the folder sees a link, every later one the plain folder again
            return open(path, *args, **given)

        def lstat(path, *args, **given):
            return looks.pop() if looks and path == self.dest else real(path, *args, **given)
        with mock.patch.object(work_deliver, "open", opened, create=True), \
                mock.patch.object(work_deliver.os, "lstat", lstat):
            with self.assertRaises(DeliverRefused) as caught:
                work_deliver._read_page(ready.done)
            self.assertEqual("linked_path", caught.exception.code)
            self.assertEqual("destination_exists", getattr(work_deliver.publish(ready), "code", "delivered"))
        self.assertEqual([], looks)

    def test_place_cannot_be_swapped_while_its_page_is_read(self):
        ready, real, tried = self.prepare(), os.fstat, []
        self.assertIsInstance(self.deliver(), Delivered)

        def fstat(handle):
            with self.assertRaises(PermissionError):
                os.rename(self.dest, self.out / "aside")
            tried.append(True)
            return real(handle)
        with mock.patch.object(work_deliver.os, "fstat", fstat):
            self.assertEqual(ready.done, work_deliver.publish(ready))
        self.assertEqual([True], tried)

    def test_page_over_the_cap_is_refused_before_anything_is_made(self):
        self.assertEqual(64 * 1024, work_deliver.MAX_PAGE)
        size = len(self.prepare(self.out / "tesli2").page)     # V2OUTPLACE1: the page names its folder; same length
        self.assertEqual(len(str(self.out / "tesli2")), len(str(self.dest)))
        before = snapshot(self.home)
        with mock.patch.object(work_deliver, "MAX_PAGE", size - 1):
            for call in (self.prepare, self.deliver):
                self.assertEqual("page_too_long", getattr(call(), "code", "made"))
        self.assertEqual(before, snapshot(self.home))
        with mock.patch.object(work_deliver, "MAX_PAGE", size):
            ready = self.prepare()
            self.assertIsInstance(self.deliver(), Delivered)
            self.assertEqual(ready.done, work_deliver.publish(ready))
            self.assertEqual(ready.done, self.deliver())
            with open(self.dest / PAGE, "ab") as file:
                file.write(b"x")
            self.assertEqual("destination_exists", self.deliver().code)  # it begins well but is over the cap

    def test_rename_that_took_effect_and_failed_is_delivered(self):
        real = os.rename

        def late(*args):
            real(*args)
            raise OSError("the drive is gone")
        ready = self.prepare()
        with mock.patch.object(work_deliver.os, "rename", late):
            self.assertEqual(ready.done, work_deliver.publish(ready))

    def test_equal_delivery_that_wins_the_rename_is_already_delivered(self):
        real = work_deliver.export_commit

        def slow(*args):
            real(*args)
            with mock.patch.object(work_deliver, "export_commit", real):
                self.assertIsInstance(self.deliver(), Delivered)
        with mock.patch.object(work_deliver, "export_commit", slow):
            self.assertEqual(self.dest, self.deliver().folder)
        self.assertEqual(["teslim"], os.listdir(self.out))

    def test_neg_stopped_preparation_leaves_nothing(self):
        before = snapshot(self.home)
        with mock.patch.object(work_deliver, "export_commit", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.prepare(self.out / "new" / "deep" / "place")
        self.assertEqual(before, snapshot(self.home))

    def test_prepared_delivery_stands_only_beside_the_place(self):
        ready = self.prepare()
        self.assertIsInstance(ready, work_deliver.Prepared)
        self.assertFalse(os.path.lexists(self.dest))
        self.assertEqual(self.dest.parent, ready.work.parent)
        self.assertRegex(ready.work.name, r"\A\.teslim-[0-9a-f]{8}\Z")
        inside = snapshot(ready.work)
        self.assertEqual(ready.done, work_deliver.publish(ready))
        work_deliver.discard(ready)  # the owner always does; what is delivered stays
        self.assertEqual(inside, snapshot(self.dest))
        self.assertFalse(ready.work.exists())
        self.assertEqual(ready.done, self.deliver())  # the same delivery that deliver() makes

    def test_discarded_delivery_takes_its_own_parents_away(self):
        before = snapshot(self.home)
        ready = self.prepare(self.out / "new" / "deep" / "place")
        self.assertTrue(ready.work.is_dir())
        work_deliver.discard(ready)
        self.assertEqual(before, snapshot(self.home))


if __name__ == "__main__":
    unittest.main()
