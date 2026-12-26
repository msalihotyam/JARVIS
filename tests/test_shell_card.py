"""CMDRUN2S: card-approved shell text, digest-bound, single-use grant, env allow-list.

Fake spawn, fake commit, an EMPTY grant book and temp dirs only: no real shell, no network.
"""

import contextlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import card_grant, cmd_guard, cmd_run, shell_card
from tests import test_cmd_guard as guard_fixtures
from tests.test_cmd_run import FakeChild, plant_exes

CARD_ID = "card-" + "a" * 32
NEUTRAL_ROOT = r"C:\shellcard-test"
PLANTED = {"SystemRoot": r"C:\Windows", "windir": r"C:\Windows", "ComSpec": r"C:\Windows\system32\cmd.exe",
           "PATHEXT": ".COM;.EXE", "TEMP": r"C:\t", "TMP": r"C:\t", "USERPROFILE": r"C:\Users\op",
           "PATH": r"C:\evil;C:\Windows", "JARVIS_X": "1", "ANTHROPIC_API_KEY": "k", "TELEGRAM_TOKEN": "t",
           "NTFY_TOPIC": "n", "FOO": "f", "OPENAI_API_KEY": "o", "MY_SECRET": "s"}
ALLOWED = ("SystemRoot", "windir", "ComSpec", "PATHEXT", "TEMP", "TMP", "USERPROFILE")


def forbidden_sample(text):
    """A K160-2 row from the cmd_guard fixtures, by its text."""
    return next((t, s) for _, t, s in guard_fixtures.FORBIDDEN_ROWS if t == text)


class EnvSpawn:
    """Injected spawn that records argv, cwd and the env it was handed; never starts a process."""

    def __init__(self, child=None, error=None):
        self.child, self.error, self.calls = child or FakeChild(b"ok", b"", 0), error, []

    def __call__(self, argv, cwd, env=None):
        self.calls.append((argv, cwd, env))
        if self.error is not None:
            raise self.error
        return self.child


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.sys = self.root / "Sys32"
        plant_exes(self.sys)
        self.work = self.root / "work"
        self.work.mkdir()
        self.wd = str(self.work)
        patcher = mock.patch.object(cmd_run, "_os_system_dir", return_value=(len(str(self.sys)), str(self.sys)))
        patcher.start()
        self.addCleanup(patcher.stop)
        # test_parallel's TEMP is "jarvis-test-w*", which cmd_guard rightly forbids as a jarvis area:
        # classify sees a neutral alias of the temp root; the real folder checks still use self.root
        real_classify, root = cmd_guard.classify, str(self.root)
        alias = mock.patch.object(cmd_guard, "classify", side_effect=lambda text, shell, wd: real_classify(
            text, shell, NEUTRAL_ROOT + wd[len(root):] if wd.startswith(root) else wd))
        alias.start()
        self.addCleanup(alias.stop)
        env = mock.patch.dict(os.environ, PLANTED, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.committed = []

    def commit(self, record):
        self.committed.append(record)
        return True

    def card(self, text="Write-Output ok", kind="powershell", workdir=None, roots=()):
        return shell_card.card(text, kind, self.wd if workdir is None else workdir, roots)

    def grant(self, digest, expires_at=1000.0):
        issued = card_grant.issue(CARD_ID, digest, "APPROVED", expires_at, 100.0, b"\x01" * 16,
                                  book=card_grant.EMPTY)
        self.assertIs(type(issued), card_grant.Issued)
        return issued.grant.grant_id, issued.book

    def run_card(self, gid, book, text="Write-Output ok", kind="powershell", workdir=None, roots=(),
                 spawn=None, now=lambda: 200.0, commit=None, **kw):
        spawn = spawn or EnvSpawn()
        out = shell_card.run_card(text, kind, self.wd if workdir is None else workdir, roots, gid, book, now,
                                  commit=self.commit if commit is None else commit, spawn=spawn,
                                  clock=lambda: 0.0, **kw)
        return out, spawn

    def carded(self, **kw):
        payload = self.card(**kw)
        self.assertIs(type(payload), dict, payload)
        return (payload, *self.grant(payload["digest"]))

    def assert_refused_card(self, out, code):
        self.assertIs(type(out), cmd_run.Result)
        self.assertEqual(out.refused_reason, code)

    def assert_nothing_ran(self, out, spawn, status, reason):
        self.assertEqual((out.status, out.reason, out.result, out.records), (status, reason, None, ()))
        self.assertEqual(spawn.calls, [])
        self.assertEqual(self.committed, [])


class CardTest(Base):
    def test_plain_text_gives_a_payload_with_a_digest(self):
        payload = self.card()
        self.assertEqual(set(payload), {"text", "shell", "folder", "reason", "env", "digest"})
        self.assertEqual((payload["text"], payload["shell"], payload["folder"]), ("Write-Output ok", "powershell",
                                                                                  self.wd))
        self.assertRegex(payload["digest"], r"\A[0-9a-f]{64}\Z")
        self.assertEqual(payload["env"], sorted([*ALLOWED, "PATH"]))  # names only, never values
        self.assertTrue(payload["reason"].startswith("cmd_"))

    def test_forbidden_k160_2_samples_get_no_card(self):
        for text in ("Set-MpPreference -DisableRealtimeMonitoring $true", "netsh advfirewall set allprofiles state off",
                     "bcdedit /set testsigning on"):
            with self.subTest(text=text):
                self.assert_refused_card(self.card(*forbidden_sample(text)), "forbidden")

    def test_unparseable_and_obfuscated_get_no_card(self):
        for _, text, kind in guard_fixtures.UNPARSEABLE_ROWS[:6]:
            with self.subTest(text=text):
                self.assert_refused_card(self.card(text, kind), "unparseable")

    def test_runas_is_needs_admin(self):
        for text in ("runas /user:Administrator cmd", "r`unas /user:x notepad"):
            with self.subTest(text=text):
                self.assert_refused_card(self.card(text), "needs_admin")

    def test_unusable_system_folder_is_refused(self):
        with mock.patch.object(cmd_run, "_os_system_dir", return_value=(0, "")):
            self.assert_refused_card(self.card(), "no_system_dir")

    def test_a_raising_system_folder_lookup_is_a_refusal(self):
        with mock.patch.object(cmd_run, "_os_system_dir", side_effect=OSError("boom")):
            self.assert_refused_card(self.card(), "failed")


class DigestTest(Base):
    def digest(self, **kw):
        return self.card(**kw)["digest"]

    def test_identical_inputs_give_an_identical_digest(self):
        self.assertEqual(self.digest(), self.digest())

    def test_one_text_byte_shell_cwd_or_env_value_changes_it(self):
        other = self.root / "other"
        other.mkdir()
        base = self.digest()
        self.assertNotEqual(self.digest(text="Write-Output oK"), base)
        self.assertNotEqual(self.digest(kind="cmd"), base)
        self.assertNotEqual(self.digest(workdir=str(other)), base)
        with mock.patch.dict(os.environ, {"TEMP": r"C:\t2"}):
            self.assertNotEqual(self.digest(), base)
        with mock.patch.object(cmd_run, "_os_system_dir", return_value=(len(str(other)), str(other))):
            self.assertNotEqual(self.digest(), base)  # PATH follows the OS folder
        with mock.patch.dict(os.environ, {"FOO": "changed", "JARVIS_X": "2"}):
            self.assertEqual(self.digest(), base)  # dropped names are not part of the action


class RunCardTest(Base):
    def state(self, book, gid):
        return book.grants[gid].state

    def test_issued_grant_runs_once_then_the_grant_is_spent(self):
        payload, gid, book = self.carded()
        out, spawn = self.run_card(gid, book)
        self.assertEqual((out.status, out.reason), (shell_card.DONE, None))
        self.assertEqual(len(spawn.calls), 1)
        _, cwd, env = spawn.calls[0]
        self.assertEqual(cwd, payload["folder"])
        self.assertEqual(sorted(env), payload["env"])
        self.assertEqual((out.result.exit_code, out.result.stdout), (0, "ok"))
        self.assertEqual(len(self.committed), 1)
        self.assertEqual(self.state(out.book, gid), "done")
        self.assertEqual(len(out.records), 2)
        again, spawn2 = self.run_card(gid, out.book)
        self.assertEqual((again.status, again.reason), (shell_card.REFUSED, "grant:already_consumed"))
        self.assertEqual(spawn2.calls, [])
        self.assertEqual(len(self.committed), 1)

    def test_a_changed_action_is_card_required_and_the_grant_stays_unspent(self):
        _, gid, book = self.carded()
        other = self.root / "other"
        other.mkdir()
        for kw in (dict(text="Write-Output oK"), dict(kind="cmd"), dict(workdir=str(other))):
            with self.subTest(**kw):
                out, spawn = self.run_card(gid, book, **kw)
                self.assert_nothing_ran(out, spawn, shell_card.CARD_REQUIRED, "action_changed")
                self.assertIs(out.book, book)
        with mock.patch.dict(os.environ, {"USERPROFILE": r"C:\Users\other"}):
            out, spawn = self.run_card(gid, book)
        self.assert_nothing_ran(out, spawn, shell_card.CARD_REQUIRED, "action_changed")
        self.assertEqual(self.state(book, gid), "issued")
        self.assertTrue(card_grant.can_retry(book, gid))

    def test_commit_false_or_raising_runs_nothing(self):
        def boom(record):
            raise OSError("disk")

        for commit in (lambda r: False, lambda r: None, lambda r: 1, boom):
            with self.subTest(commit=commit):
                _, gid, book = self.carded()
                out, spawn = self.run_card(gid, book, commit=commit)
                self.assert_nothing_ran(out, spawn, shell_card.REFUSED, "grant:not_committed")
                self.assertIs(out.book, book)

    def test_spawn_refusal_or_raise_after_commit_is_unknown_outcome_never_retried(self):
        timed = cmd_run.Result(None, "", "", False, True, None)
        cases = ((EnvSpawn(error=OSError("spawn")), None, "spawn_refused:failed"),
                 (None, mock.Mock(return_value=cmd_run._refused("no_exe")), "spawn_refused:no_exe"),
                 (None, mock.Mock(return_value=timed), "timed_out"),
                 (None, mock.Mock(side_effect=RuntimeError("lost")), "lost_child"))
        for spawn, run, reason in cases:
            with self.subTest(reason=reason):
                self.committed.clear()
                _, gid, book = self.carded()
                with mock.patch.object(cmd_run, "run", run) if run else contextlib.nullcontext():
                    out, used = self.run_card(gid, book, spawn=spawn)
                self.assertEqual((out.status, out.reason), (shell_card.UNKNOWN, reason))
                self.assertEqual(len(self.committed), 1)
                self.assertLessEqual(len(used.calls), 1)
                if run:
                    run.assert_called_once()
                self.assertEqual(self.state(out.book, gid), "unknown_outcome")
                self.assertFalse(card_grant.can_retry(out.book, gid))
                again, spawn2 = self.run_card(gid, out.book)
                self.assertEqual(again.reason, "grant:already_consumed")
                self.assertEqual(spawn2.calls, [])

    def test_a_fault_after_the_spawn_never_says_the_spawn_was_refused(self):
        no_pipe = FakeChild()
        del no_pipe.stdout
        for name, child in (("kill", FakeChild(kill_error=OSError("kill"))), ("pipe", no_pipe),
                            ("wait", FakeChild(wait_error=OSError("gone"), kill_error=OSError("kill")))):
            with self.subTest(name):
                self.committed.clear()
                _, gid, book = self.carded()
                out, spawn = self.run_card(gid, book, spawn=EnvSpawn(child))
                self.assertEqual((out.status, out.reason), (shell_card.UNKNOWN, "lost_child"))
                self.assertEqual((len(spawn.calls), len(self.committed)), (1, 1))
                self.assertEqual(self.state(out.book, gid), "unknown_outcome")
                self.assertFalse(card_grant.can_retry(out.book, gid))
                again, spawn2 = self.run_card(gid, out.book)
                self.assertEqual((again.reason, spawn2.calls), ("grant:already_consumed", []))

    def test_a_command_that_ended_with_access_denied_is_done_with_its_output(self):
        for code, err in ((5, "no right"), (740, ""), (1, "Access is denied.")):
            with self.subTest(code=code):
                _, gid, book = self.carded()
                out, spawn = self.run_card(gid, book, spawn=EnvSpawn(FakeChild(b"part", err.encode(), code)))
                self.assertEqual((out.status, out.reason), (shell_card.DONE, None))
                self.assertEqual((out.result.exit_code, out.result.stdout, out.result.stderr, out.result.refused_reason),
                                 (code, "part", err, "needs_admin"))
                self.assertEqual((self.state(out.book, gid), len(spawn.calls)), ("done", 1))
                self.assertFalse(card_grant.can_retry(out.book, gid))

    def test_an_expired_grant_runs_nothing(self):
        _, gid, book = self.carded()
        for at in (1000.0, 5000.0):
            with self.subTest(at=at):
                out, spawn = self.run_card(gid, book, now=lambda: at)
                self.assert_nothing_ran(out, spawn, shell_card.REFUSED, "grant:expired")

    def test_runas_is_needs_admin_and_consumes_nothing(self):
        _, gid, book = self.carded()
        out, spawn = self.run_card(gid, book, text="runas /user:Administrator cmd")
        self.assert_nothing_ran(out, spawn, shell_card.REFUSED, "needs_admin")
        self.assertTrue(card_grant.can_retry(book, gid))

    def test_forbidden_text_is_refused_before_the_grant(self):
        _, gid, book = self.carded()
        text, kind = forbidden_sample("Set-MpPreference -DisableRealtimeMonitoring $true")
        out, spawn = self.run_card(gid, book, text=text, kind=kind)
        self.assert_nothing_ran(out, spawn, shell_card.REFUSED, "forbidden")
        self.assertTrue(card_grant.can_retry(book, gid))


class CwdTest(Base):
    def test_a_linked_cwd_is_cwd_link(self):
        link = self.root / "link"
        try:
            os.symlink(self.wd, link, target_is_directory=True)
        except OSError:  # no symlink privilege: model the link through realpath
            link.mkdir()
            real = os.path.realpath
            fake = mock.patch.object(os.path, "realpath",
                                     side_effect=lambda p, **kw: self.wd if p == str(link) else real(p, **kw))
            fake.start()
            self.addCleanup(fake.stop)
        self.assert_refused_card(self.card(workdir=str(link)), "cwd_link")
        _, gid, book = self.carded()
        out, spawn = self.run_card(gid, book, workdir=str(link))
        self.assert_nothing_ran(out, spawn, shell_card.REFUSED, "cwd_link")

    def test_a_cwd_inside_a_forbidden_root_is_cwd_forbidden(self):
        for roots in ([self.wd], [str(self.root)], [str(self.root).upper() + "\\"], (self.wd.lower(),)):
            with self.subTest(roots=roots):
                self.assert_refused_card(self.card(roots=roots), "cwd_forbidden")
        self.assertIs(type(self.card(roots=[str(self.root / "wor")])), dict)  # a prefix is no parent
        _, gid, book = self.carded()
        out, spawn = self.run_card(gid, book, roots=[str(self.root)])
        self.assert_nothing_ran(out, spawn, shell_card.REFUSED, "cwd_forbidden")


class AliasRootTest(Base):
    """CMDRUN2SFIX: a forbidden root named through an alias still matches the real cwd."""

    def junction(self, name, target):
        import _winapi  # junctions need no symlink privilege

        link = self.root / name
        _winapi.CreateJunction(str(target), str(link))
        self.addCleanup(os.rmdir, link)  # removes the junction only, never its target
        return link

    def fake_realpath(self, aliases):
        real = os.path.realpath

        def fake(p, **kw):
            if p in aliases:
                if isinstance(aliases[p], Exception):
                    raise aliases[p]
                return aliases[p]
            return real(p, **kw)
        patcher = mock.patch.object(os.path, "realpath", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_junction_alias_roots_are_cwd_forbidden(self):
        whole, parent = self.junction("jw", self.work), self.junction("jr", self.root)
        for roots in ([str(whole)], [str(parent)], [str(parent / "work")], [str(whole).upper() + "\\"],
                      [str(parent / "x" / ".." / "work")]):
            with self.subTest(roots=roots):
                self.assert_refused_card(self.card(roots=roots), "cwd_forbidden")
        _, gid, book = self.carded()
        out, spawn = self.run_card(gid, book, roots=[str(whole)])
        self.assert_nothing_ran(out, spawn, shell_card.REFUSED, "cwd_forbidden")

    def test_symlink_short_name_and_subst_aliases_are_cwd_forbidden(self):
        sym, short, subst = str(self.root / "sym"), r"C:\PROGRA~1\WORK", r"Z:\work"
        self.fake_realpath({sym: self.wd, short: self.wd, subst: str(self.root)})
        for roots in ([sym], [short], [subst], ["C:\\elsewhere", subst]):
            with self.subTest(roots=roots):
                self.assert_refused_card(self.card(roots=roots), "cwd_forbidden")

    def test_the_lexical_form_is_kept(self):
        self.fake_realpath({str(self.root): r"C:\elsewhere"})
        self.assert_refused_card(self.card(roots=[str(self.root)]), "cwd_forbidden")

    def test_an_unrelated_or_missing_root_still_cards(self):
        missing = str(self.root / "missing" / "x")
        self.assertIs(type(self.card(roots=[missing, str(self.junction("jm", self.sys))])), dict)

    def test_a_root_that_cannot_be_resolved_is_bad_roots(self):
        for error in (OSError("boom"), ValueError("bad")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(os.path, "realpath", side_effect=error):
                    self.assert_refused_card(self.card(roots=[r"C:\x"]), "bad_roots")
        self.fake_realpath({r"C:\x": OSError("boom")})
        payload = shell_card.card("Write-Output ok", "powershell", self.wd, ())
        self.assertIs(type(payload), dict)
        gid, book = self.grant(payload["digest"])
        out, spawn = self.run_card(gid, book, roots=[r"C:\x"])
        self.assert_nothing_ran(out, spawn, shell_card.REFUSED, "bad_roots")


class EnvAllowListTest(Base):
    def test_planted_names_never_reach_the_child(self):
        _, gid, book = self.carded()
        _, spawn = self.run_card(gid, book)
        env = spawn.calls[0][2]
        for name in ("JARVIS_X", "ANTHROPIC_API_KEY", "TELEGRAM_TOKEN", "NTFY_TOPIC", "FOO", "OPENAI_API_KEY",
                     "MY_SECRET"):
            self.assertNotIn(name, env)
        self.assertEqual({k: env[k] for k in ALLOWED}, {k: PLANTED[k] for k in ALLOWED})
        folder = str(self.sys)
        self.assertEqual(env["PATH"], f"{folder};{folder}\\Wbem;{folder}\\WindowsPowerShell\\v1.0")
        self.assertEqual(set(env), {*ALLOWED, "PATH"})

    def test_absent_allowed_names_are_just_absent(self):
        with mock.patch.dict(os.environ, {"SystemRoot": r"C:\Windows"}, clear=True):
            payload = self.card()
        self.assertEqual(payload["env"], ["PATH", "SystemRoot"])


class InputContractTest(Base):
    def refused_both(self, code, **kw):
        self.assert_refused_card(self.card(**kw), code)
        _, gid, book = self.carded()
        out, spawn = self.run_card(gid, book, **kw)
        self.assert_nothing_ran(out, spawn, shell_card.REFUSED, code)
        self.assertTrue(card_grant.can_retry(book, gid))

    def test_bad_text(self):
        for text in (None, 7, b"dir", "a\x00b", "x" * 8193, "\u00e9" * 4097, "\ud800"):
            with self.subTest(text=repr(text)[:20]):
                self.refused_both("bad_command", text=text)
        self.refused_both("bad_command", text="dir\r\ndel x", kind="cmd")

    def test_bad_shell(self):
        for kind in (None, "bash", "pwsh", "PowerShell", ["cmd"]):
            with self.subTest(kind=kind):
                self.refused_both("bad_shell", kind=kind)

    def test_bad_workdir(self):
        for workdir in (5, "relative", r"\\server\share\x", str(self.root / "missing"), "C:\\x\x00"):
            with self.subTest(workdir=str(workdir)[:30]):
                self.refused_both("bad_workdir", workdir=workdir)

    def test_bad_forbidden_roots(self):
        for roots in (None, "C:\\", {"C:\\": 1}, ["relative"], [r"\\srv\share"], [""], [1], ["C:\\x\x00"],
                      ["C:\\" + "a" * 1100], ["C:\\x"] * 65):
            with self.subTest(roots=repr(roots)[:30]):
                self.refused_both("bad_roots", roots=roots)

    def test_bad_grant_id_or_book(self):
        _, book = self.grant(self.card()["digest"])
        for gid, bk, reason in ((None, book, "grant:malformed"), ("g" * 5, book, "grant:malformed"),
                                ("grant-" + "f" * 32, book, "grant:unknown_grant"),
                                ("grant-" + "f" * 32, {"grants": {}}, "grant:malformed")):
            with self.subTest(gid=gid, reason=reason):
                out, spawn = self.run_card(gid, bk)
                self.assert_nothing_ran(out, spawn, shell_card.REFUSED, reason)

    def test_bad_callables_and_limits(self):
        _, gid, book = self.carded()
        for kw, reason in ((dict(commit="yes"), "grant:no_commit"), (dict(now=None), "grant:bad_clock"),
                           (dict(now=mock.Mock(side_effect=OSError)), "grant:bad_clock"),
                           (dict(timeout_s="5"), "bad_limit"), (dict(timeout_s=True), "bad_limit"),
                           (dict(timeout_s=float("nan")), "bad_limit"), (dict(out_cap=1.5), "bad_limit")):
            with self.subTest(reason=reason, kw=kw):
                out, spawn = self.run_card(gid, book, **kw)
                self.assert_nothing_ran(out, spawn, shell_card.REFUSED, reason)
        self.assertTrue(card_grant.can_retry(book, gid))


if __name__ == "__main__":
    unittest.main()
