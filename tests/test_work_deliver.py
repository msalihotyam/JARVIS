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
BRIEF = ProjectBrief(goal="Notlarımı sayan bir araç",
                     acceptance_examples=(AcceptanceExample("üç not varsa 3 yazar", check="sayı testi"),))
RUN = ("python say.py",)
FILES = {"say.py": b"print(3)\r\n", PAGE: b"projenin kendi dosyasi\n", "alt/veri.bin": bytes(range(256))}


def result(**changes) -> CheckResult:
    return dataclasses.replace(GREEN, **changes)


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
        for step in ("export_commit", "os.rename"):
            with self.subTest(step=step):
                with mock.patch(f"jarvis.work_deliver.{step}", side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        self.deliver()
                self.assertEqual(snapshot(self.out), {})
        self.assertIs(type(self.deliver()), Delivered)

    def test_failed_delivery_is_a_refusal_that_leaves_nothing(self):
        self.refused("delivery_failed", commit="0" * 40)
        no_repo = self.home / "no_repo"
        no_repo.mkdir()
        self.refused("delivery_failed", repo=no_repo)
        for step, error in (("export_commit", ValueError("x")), ("os.rename", PermissionError(13, "x"))):
            with self.subTest(step=step), mock.patch(f"jarvis.work_deliver.{step}", side_effect=error):
                self.refused("delivery_failed")

    # --- the page ---

    def test_summary_never_claims_an_unrun_check(self):
        self.assertTrue(self.verdict(GREEN).startswith("GEÇTİ"))  # control
        self.assertTrue(self.verdict(None).startswith("ÇALIŞTIRILMADI"))
        self.assertTrue(self.verdict(None, None).startswith("ÇALIŞTIRILMADI"))
        self.assertTrue(self.verdict(GREEN, manual=True).startswith("SEN BAKACAKSIN"))
        self.assertTrue(self.verdict(None, None, manual=True).startswith("SEN BAKACAKSIN"))

    def test_failed_or_stopped_check_is_not_passed(self):
        self.assertTrue(self.verdict(result(exit_code=1)).startswith("GEÇMEDİ"))
        stopped = "GEÇMEDİ, kontrol süresi içinde bitmedi."
        self.assertEqual(self.verdict(result(exit_code=None)), stopped)
        self.assertEqual(self.verdict(result(timed_out=True)), stopped)

    def test_green_exit_that_proves_nothing_is_unclear(self):
        node = "# tests 2\n# fail 0\n# duration_ms 5\n"
        jest = "Test Suites: 1 passed, 1 total\nTests:       1 passed, 1 passed, 2 total\nTime:        0.5 s\n"
        for control in ({"runner": "node", "stderr": "", "stdout": node}, {"runner": "jest", "stderr": jest}):
            self.assertTrue(self.verdict(result(**control)).startswith("GEÇTİ"), control)
        for changes in ({"truncated": True}, {"stderr": ""}, {"runner": "other"},
                        {"stderr": "Ran 0 tests in 0.000s\n\nOK\n"},
                        {"stderr": "Ran 2 tests in 0.001s\n\nOK (skipped=2)\n"},
                        {"stderr": "Ran 2 tests in 0.001s\n\nOK (expected failures=1)\n"},
                        {"runner": "pytest", "stderr": "", "stdout": "1 passed, 1 skipped in 0.01s\n"},
                        {"runner": "pytest", "stderr": "", "stdout": "1 passed, 1 xfailed in 0.01s\n"},
                        {"runner": "node", "stderr": "", "stdout": node + "# skipped 1\n"},
                        {"runner": "node", "stderr": "", "stdout": node + "# todo 1\n"},
                        {"runner": "jest", "stderr": jest.replace("1 passed, 1", "1 todo, 1")},
                        {"stderr": "FAIL: test_x (tests.test_a.T.test_x)\nRan 2 tests in 0.001s\n\n"
                                   "FAILED (failures=1)\n"}):
            with self.subTest(changes=changes):
                self.assertTrue(self.verdict(result(**changes)).startswith("BELİRSİZ"))

    def test_check_without_a_test_runner_goes_by_its_exit_code(self):
        ruff = result(argv=(r"C:\t\ruff.exe", "check", "say.py"), runner=None, stderr="")
        self.assertTrue(self.verdict(ruff, ("ruff", "check", "say.py")).startswith("GEÇTİ"))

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
        self.assertEqual(len(lines), 12)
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


if __name__ == "__main__":
    unittest.main()
