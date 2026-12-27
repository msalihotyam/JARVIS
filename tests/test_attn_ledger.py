"""E3LEDGER1: the alert ledger on disk. Temp folders and fixed times only."""

import ast
import inspect
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import attn_ledger
from jarvis.attn_ledger import (Clock, Refused, claim_step, daily, give_up_step, last_at, load, mark_over, mark_seen,
                                raise_alert, release_step)
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

T0 = 1_800_000_000
DAY = 86400


class _Str(str):
    pass


class _BadPath:
    def __fspath__(self):
        raise RuntimeError("private words")


def rec(event="raised", **change):
    base = {"key": "job:1", "at": T0}
    if event == "raised":
        base.update(tier="A", replaces=None)
    elif event not in ("seen", "over"):
        base.update(step="ring", **({} if event == "given_up" else {"n": 1}))
    if event == "released":
        base.update(claimed_at=T0)
    return {"event": event, **base, "mode": "shadow", **change}


def lines(*records):
    return b"".join(map(attn_ledger._line, records))


def release(path, key, step, n, at):
    """Give back the claim made at this same time."""
    return release_step(path, key, step, n, at, at)


def child(code, *args):
    """What this code prints in a new process that knows the ledger module as m."""
    done = subprocess.run([sys.executable, "-c", "import sys\nfrom jarvis import attn_ledger as m\n" + code,
                           *map(str, args)], cwd=Path(__file__).parents[1], capture_output=True, text=True)
    return done.stdout.strip() or done.stderr


def link_folder(target, link):
    """A real link to a folder; on Windows a junction, which needs no special right."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link)


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.path = self.root / "alerts.jsonl"
        self.lock = self.root / "alerts.jsonl.lock"

    def ok(self, result):
        self.assertIs(result, True, result)

    def no(self, result, reason):
        self.assertEqual(result, Refused(reason))

    def alert(self, key="job:1"):
        alerts = load(self.path)
        self.assertIs(type(alerts), dict, alerts)
        return alerts[key]

    def all_refuse(self, reason):
        """Every function that opens the ledger gives this reason and leaves the bytes as they were."""
        before = self.path.read_bytes() if self.path.is_file() else None
        self.no(load(self.path), reason)
        self.no(raise_alert(self.path, "job:9", "A", T0), reason)
        self.no(claim_step(self.path, "job:1", "ring", 1, T0), reason)
        self.no(release(self.path, "job:1", "ring", 1, T0), reason)
        self.no(give_up_step(self.path, "job:1", "ring", T0), reason)
        self.no(mark_seen(self.path, "job:1", T0), reason)
        self.no(mark_over(self.path, "job:1", T0), reason)
        self.assertEqual(self.path.read_bytes() if self.path.is_file() else None, before)


class InputTests(_Base):
    def test_neg_no_default_path(self):
        for fn in (load, raise_alert, claim_step, release_step, give_up_step, mark_seen, mark_over):
            first = next(iter(inspect.signature(fn).parameters.values()))
            self.assertEqual((first.name, first.default), ("path", inspect.Parameter.empty))
            with self.assertRaises(TypeError):
                fn()
        tree = ast.parse(Path(attn_ledger.__file__).read_text(encoding="utf-8"))
        docs = {ast.get_docstring(n, clean=False) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef))}
        words = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and type(n.value) is str]
        for word in words:
            if word not in docs:
                self.assertNotRegex(word, r"(?i)data|talk|\.jarvis|n6|kpi|home|appdata")

    def test_neg_bad_path_is_refused(self):
        bad = [None, 3, b"C:/x/a", "", "a.jsonl", "./a", "//host/share/a", _BadPath(), _Str(self.path), "C:/x\0y",
               f"{self.path}.lock", f"{self.path}.LOCK"]
        if os.name == "nt":
            bad += ["C:a", "/x/a", r"\\host\share\a", r"\\?\C:\a", f"{self.path}:s", f"{self.path}.", f"{self.path} ",
                    f"{self.path}\\"]
        with mock.patch.object(os.path, "realpath", side_effect=AssertionError("the disk was asked")):
            each(self, bad, lambda p: self.no(load(p), "bad_path"))
            each(self, bad, lambda p: self.no(raise_alert(p, "job:1", "A", T0), "bad_path"))

    def test_neg_bad_key_is_refused(self):
        bad = [*HOSTILE_TEXT, *HOSTILE_NUMBERS[:-2], None, "", " a", "a b", "a\n", "a/b", "é", "a" * 129, _Str("a"),
               [], {}]
        each(self, bad, lambda k: self.no(raise_alert(self.path, k, "A", T0), "bad_key"))
        each(self, bad, lambda k: self.no(mark_seen(self.path, k, T0), "bad_key"))
        each(self, bad, lambda k: self.no(mark_over(self.path, k, T0), "bad_key"))
        each(self, bad, lambda k: self.no(give_up_step(self.path, k, "ring", T0), "bad_key"))
        each(self, [b for b in bad if b is not None],
             lambda k: self.no(raise_alert(self.path, "job:1", "A", T0, replaces=k), "bad_key"))
        self.assertEqual(list(self.root.iterdir()), [])
        self.ok(raise_alert(self.path, "a" * 128, "A", T0))

    def test_neg_bad_time_is_refused(self):
        bad = [*HOSTILE_NUMBERS, 0, -1, T0 * 1000, "now", [], 1e11]
        each(self, bad, lambda at: self.no(raise_alert(self.path, "job:1", "A", at), "bad_time"))
        each(self, bad, lambda at: self.no(daily({}, at, T0), "bad_time"))
        each(self, bad, lambda at: self.no(daily({}, T0, at), "bad_time"))
        self.no(daily({}, T0, T0), "bad_time")
        each(self, bad, lambda at: self.no(release_step(self.path, "job:1", "ring", 1, at, T0), "bad_time"))
        each(self, bad, lambda at: self.no(give_up_step(self.path, "job:1", "ring", at), "bad_time"))

    def test_neg_bad_tier_step_and_number_are_refused(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        each(self, ["", "a", "E", "AB", None, 1, [], _Str("A")],
             lambda t: self.no(raise_alert(self.path, "job:2", t, T0), "bad_tier"))
        for fn in (claim_step, release):
            each(self, ["", "Ring", "sms", None, 1, {}, _Str("ring")],
                 lambda s, fn=fn: self.no(fn(self.path, "job:1", s, 1, T0), "bad_step"))
            each(self, [*HOSTILE_NUMBERS, 0, -1, 1.0, 10000],
                 lambda n, fn=fn: self.no(fn(self.path, "job:1", "ring", n, T0), "bad_number"))
        each(self, ["", "Ring", "sms", None, 1, {}, _Str("ring")],
             lambda s: self.no(give_up_step(self.path, "job:1", s, T0), "bad_step"))

    def test_neg_daily_refuses_what_load_did_not_give(self):
        each(self, [None, [], Refused("x"), {"a": 1}, {"a": None}], lambda a: self.no(daily(a, 1, 2), "malformed"))
        odd = attn_ledger.Alert("a", "Z", T0)
        self.no(daily({"a": odd}, 1, 2), "malformed")

    def test_neg_hand_built_alert_is_refused(self):
        self.ok(raise_alert(self.path, "a", "A", T0))
        self.ok(claim_step(self.path, "a", "ring", 1, T0 + 1))
        self.ok(mark_seen(self.path, "a", T0 + 2))
        self.ok(raise_alert(self.path, "b", "C", T0))
        self.ok(raise_alert(self.path, "c", "C", T0 + 5, replaces="b"))
        self.assertEqual(daily(load(self.path), T0, T0 + DAY)["seen_after"]["A"], [2])
        no_time = [  # one changed field of the seen alert: no time until seen either
            {"raised_at": True}, {"raised_at": "x"}, {"closed_at": None}, {"closed_at": True}, {"state": "open"},
            {"state": "gone"}, {"state": []}, {"tier": "Z"}, {"tier": []}, {"tier": _Str("A")}, {"key": "a b"},
            {"key": None}, {"replaced_by": "c"}, {"replaces": "a"}, {"replaces": 3}, {"steps": None},
            {"steps": {"ring": T0}}, {"steps": {("ring", 0): T0}}, {"steps": {("ring", True): T0}},
            {"steps": {("sms", 1): T0}}, {"steps": {("ring", 1, 1): T0}}, {"steps": {("ring", 1): float("nan")}},
            {"chain": None}, {"chain": attn_ledger._Chain(True, T0)}, {"chain": attn_ledger._Chain(T0, None)},
            {"chain": attn_ledger._Chain(T0 - 5, T0)}, {"chain": attn_ledger._Chain(T0, T0, back=0)},
            {"given_up": None}, {"given_up": {"sms": T0}}, {"given_up": {("ring", 1): T0}}, {"given_up": {"ring": True}},
            {"given_up": {"ring": None}}]
        for change in no_time:
            with self.subTest(change):
                alerts = load(self.path)
                vars(alerts["a"]).update(change)
                self.assertIsNone(alerts["a"].seen_after)
                self.no(daily(alerts, T0, T0 + DAY), "malformed")
        apart = {  # each alert is sound, but no ledger gives them together
            "two keys": lambda a: a.update(z=a["a"]), "other key": lambda a: a.update(z=a.pop("a")),
            "key is no str": lambda a: a.update({_Str("a"): a.pop("a")}),
            "old gone": lambda a: a.pop("b"), "new gone": lambda a: a.pop("c"),
            "new before old": lambda a: a.update(b=a.pop("b")),
            "closed at another time": lambda a: vars(a["b"]).update(closed_at=T0 + 6),
            "urgent made less": lambda a: vars(a["b"]).update(tier="A"),
            "replaced by another": lambda a: vars(a["b"]).update(replaced_by="a"),
            "another chain": lambda a: vars(a["c"]).update(chain=attn_ledger._Chain(T0 + 1, T0 + 5)),
            "replaces nothing": lambda a: vars(a["c"]).update(replaces=None, chain=attn_ledger._Chain(T0 + 5, T0 + 5)),
            "old is open": lambda a: vars(a["b"]).update(state="open", closed_at=None, replaced_by=None)}
        for name, change in apart.items():
            with self.subTest(name):
                alerts = load(self.path)
                change(alerts)
                self.no(daily(alerts, T0, T0 + DAY), "malformed")
        built = attn_ledger.Alert("a", "A", T0, state="seen", closed_at=T0 + 5)
        self.assertEqual(daily({"a": built}, T0, T0 + DAY)["seen_after"]["A"], [5])

    def test_every_line_is_in_shadow_mode(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.ok(claim_step(self.path, "job:1", "voice", 1, T0))
        self.assertEqual({json.loads(x)["mode"] for x in self.path.read_text().splitlines()}, {"shadow"})
        for fn in (load, raise_alert, claim_step, release_step, give_up_step, mark_seen, mark_over, daily):
            self.assertNotIn("mode", inspect.signature(fn).parameters)


class FileTests(_Base):
    def test_neg_broken_file_is_not_read_as_all_seen(self):
        good = lines(rec())
        bad = {
            "half line with its end": good + lines(rec("seen"))[:-9] + b"\n", "blank line": good + b"\n",
            "crlf": good.replace(b"\n", b"\r\n"), "spaces": json.dumps(rec()).encode() + b"\n", "zeros": good + b"\0" * 40 + b"\n",
            "not ascii": good + b'"\xff"\n', "bom": b"\xef\xbb\xbf" + good, "list": good + b"[]\n",
            "deep": deep_json().encode() + b"\n",
            "twice raised": good * 2, "seen before raised": lines(rec("seen")) + good,
            "step after seen": lines(rec(), rec("seen"), rec("step")),
            "released only": lines(rec(), rec("released")),
            "other mode": lines(rec(mode="live")), "no mode": lines({k: v for k, v in rec().items() if k != "mode"}),
            "more fields": lines(rec(text="x")), "other event": lines(rec(event="gone")),
            "event is a list": lines(rec(event=["raised"])),
            "bad key": lines(rec(key="a b")), "bad tier": lines(rec(tier="Z")), "bad time": lines(rec(at=True)),
            "key twice": good.replace(b'"key":"job:1"', b'"key":"job:1","key":"job:1"'),
        }
        bad.update({f"hostile {i}": good + text.encode() + b"\n" for i, text in enumerate(HOSTILE_JSON)})
        for name, raw in bad.items():
            with self.subTest(name):
                self.path.write_bytes(raw)
                self.all_refuse("corrupt_file")

    def test_neg_unreadable_file_is_not_read_as_empty(self):
        real = os.lstat
        with mock.patch.object(os, "lstat", side_effect=lambda p, **k: (_ for _ in ()).throw(PermissionError("x"))
                               if str(p).endswith(".jsonl") else real(p, **k)):
            self.no(load(self.path), "unreadable")  # no lock file yet: only lstat can tell
        self.path.mkdir()
        self.no(load(self.path), "unreadable")

    def test_neg_lost_lines_are_noticed(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        one = self.path.read_bytes()
        self.ok(raise_alert(self.path, "job:2", "A", T0))
        self.path.write_bytes(one)
        self.all_refuse("lost_lines")
        self.path.unlink()
        self.all_refuse("lost_lines")
        self.lock.write_bytes(b"12\n")
        self.all_refuse("corrupt_lock")

    def test_neg_size_caps(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        size = self.path.stat().st_size
        with mock.patch.object(attn_ledger, "MAX_BYTES", size):
            self.no(mark_seen(self.path, "job:1", T0), "store_full")
            self.assertEqual(self.alert().state, "open")
        with mock.patch.object(attn_ledger, "MAX_BYTES", size - 1):
            self.all_refuse("too_large")

    def test_neg_second_name_is_refused(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        os.link(self.path, self.root / "other")
        self.all_refuse("not_plain_file")
        (self.root / "other").unlink()
        os.link(self.lock, self.root / "other")
        self.all_refuse("not_plain_file")

    def test_neg_link_is_refused(self):
        real = os.path.realpath
        for end in (".jsonl", ".lock"):
            with self.subTest(end), mock.patch.object(
                    os.path, "realpath", side_effect=lambda p, end=end: real(p) + ("x" if p.endswith(end) else "")):
                self.all_refuse("not_plain_file")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_neg_link_at_the_pass_lock_name_is_refused(self):
        real = os.path.realpath
        with mock.patch.object(os.path, "realpath",
                               side_effect=lambda p: real(p) + ("x" if p.endswith(".lock.lock") else "")):
            self.all_refuse("not_plain_file")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_linked_lock_file_refused(self):
        real = os.path.realpath
        linked = mock.patch.object(os.path, "realpath",
                                   side_effect=lambda p: real(p) + ("x" if p.endswith(".lock.lock") else ""))
        with linked, attn_ledger.pass_lock(self.path) as held:
            self.assertEqual(held, Refused("not_plain_file"))
        self.assertEqual(list(self.root.iterdir()), [])  # refused before the open could make a file

    def test_neg_real_link_is_refused(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        link = self.root / "link"
        link_folder(self.root, link)
        self.addCleanup(link.rmdir if os.name == "nt" else link.unlink)
        self.path = link / "alerts.jsonl"
        self.all_refuse("not_plain_file")

    def test_neg_link_made_after_the_check_is_refused(self):
        folder, moved, real = self.root / "one", self.root / "two", attn_ledger._path
        folder.mkdir()
        path = folder / "alerts.jsonl"
        self.ok(raise_alert(path, "job:1", "A", T0))

        def swap(p):
            name = real(p)
            folder.rename(moved)
            link_folder(moved, folder)
            self.addCleanup(folder.rmdir if os.name == "nt" else folder.unlink)
            return name
        before = path.read_bytes()
        with mock.patch.object(attn_ledger, "_path", side_effect=swap):
            self.no(mark_seen(path, "job:1", T0 + 1), "not_plain_file")
        self.assertEqual((moved / "alerts.jsonl").read_bytes(), before)

    def test_neg_link_made_after_the_read_is_refused(self):
        """Faked: Windows does not rename a folder while the lock file in it is open."""
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        before, append, real = self.path.read_bytes(), attn_ledger._append, os.path.realpath

        def late(*args):
            with mock.patch.object(os.path, "realpath", side_effect=lambda p: real(p) + "x"):
                append(*args)
        with mock.patch.object(attn_ledger, "_append", late):
            self.no(mark_seen(self.path, "job:1", T0 + 1), "not_plain_file")
        self.assertEqual(self.path.read_bytes(), before)

    def test_neg_ledger_that_changes_after_the_read_takes_no_record(self):
        append = attn_ledger._append
        for name, raw, why in (("gone", None, "unreadable"), ("empty", b"", "changed_file"),
                               ("longer", lines(rec(), rec("step")), "changed_file")):
            with self.subTest(name):
                self.path.write_bytes(lines(rec()))
                self.lock.write_bytes(b"")

                def late(*args, raw=raw):
                    self.path.unlink()
                    if raw is not None:
                        self.path.write_bytes(raw)
                    append(*args)
                with mock.patch.object(attn_ledger, "_append", late):
                    self.no(claim_step(self.path, "job:1", "ring", 1, T0), why)
                self.assertEqual(self.path.read_bytes() if self.path.exists() else None, raw)

    def test_neg_link_that_differs_only_in_case_is_refused(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        real = os.path.realpath
        with mock.patch.object(os.path, "realpath", side_effect=lambda p: real(p).swapcase()):
            if os.name == "nt":
                self.assertEqual(self.alert().state, "open")  # just another spelling
            for kind in ("islink", "isjunction"):
                with self.subTest(kind), mock.patch.object(os.path, kind, side_effect=lambda p: p == self.root):
                    self.all_refuse("not_plain_file")

    @mock.patch.object(attn_ledger.os.path, "realpath", side_effect=AssertionError("the drive was asked"))
    def test_neg_network_drive_is_refused(self, _):
        if os.name == "nt":
            import ctypes
            for kind in (0, 1, 4, 5):  # unknown, no such drive, network, disc
                with self.subTest(kind), mock.patch.object(ctypes, "WinDLL") as dll:
                    dll.return_value.GetDriveTypeW.return_value = kind
                    self.no(load(self.path), "bad_path")
        else:
            self.assertTrue(attn_ledger._local("/x"))

    def test_neg_file_that_goes_while_read_is_not_empty(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.lock.write_bytes(b"")  # no size that would tell

        def gone(fd, _):
            os.close(fd)
            raise FileNotFoundError("x")

        def gone_later(fd, _):
            os.close(fd)
            fh = mock.MagicMock()
            fh.__enter__.return_value.read.side_effect = FileNotFoundError("x")
            fh.__exit__.return_value = False
            return fh
        for fake in (gone, gone_later):
            with self.subTest(fake.__name__), mock.patch.object(attn_ledger, "open", side_effect=fake, create=True):
                self.no(load(self.path), "unreadable")

    def test_no_ledger_yet_is_empty_and_reading_makes_no_file(self):
        self.assertEqual(load(self.path), {})
        self.assertEqual(list(self.root.iterdir()), [])
        self.no(raise_alert(self.root / "none" / "a.jsonl", "job:1", "A", T0), "unreadable")

    def test_stopped_before_the_first_line_goes_on(self):
        self.lock.touch()
        self.assertEqual(load(self.path), {})
        self.ok(raise_alert(self.path, "job:1", "A", T0))

    def test_failed_size_note_does_not_undo_the_record(self):
        real, calls = os.fsync, []

        def second_fails(fd):
            calls.append(fd)
            if len(calls) == 2:
                raise OSError("disk")
            real(fd)
        with mock.patch.object(os, "fsync", side_effect=second_fails):
            self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.ok(mark_seen(self.path, "job:1", T0 + 1))

    def synced(self, run):
        """The files that run() fsyncs, in order, with their size at that moment."""
        real, got = os.fsync, []

        def fsync(fd):
            info = os.fstat(fd)
            got.append((next(p.name for p in (self.path, self.lock) if os.path.samestat(info, p.stat())), info.st_size))
            real(fd)
        with mock.patch.object(os, "fsync", side_effect=fsync):
            run()
        return got

    def test_record_then_size_note_are_synced(self):
        got = self.synced(lambda: self.ok(raise_alert(self.path, "job:1", "A", T0)))
        self.assertEqual(got, [(self.path.name, self.path.stat().st_size), (self.lock.name, 13)])

    def test_old_size_note_is_put_right_by_the_next_read(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        one, old = self.path.read_bytes(), self.lock.read_bytes()
        self.ok(claim_step(self.path, "job:1", "ring", 1, T0))
        new = self.lock.read_bytes()
        self.assertEqual(self.synced(lambda: self.alert()), [])  # a right note is left alone
        for note in (old, b""):
            with self.subTest(note):
                self.lock.write_bytes(note)
                with mock.patch.object(os, "fsync", side_effect=OSError("disk")):
                    self.assertEqual(len(self.alert().steps), 1)  # best effort: the read itself is good
                self.assertEqual(self.lock.read_bytes(), note)  # what is not on the disk is not proven
                size = self.path.stat().st_size
                self.assertEqual(self.synced(lambda: self.alert()), [(self.path.name, size), (self.lock.name, 13)])
                self.assertEqual(self.lock.read_bytes(), new)
        self.path.write_bytes(one)
        self.no(claim_step(self.path, "job:1", "ring", 1, T0), "lost_lines")

    def test_half_size_note_is_taken_away(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        real = os.write

        def half(fd, data):
            return real(fd, data if data.startswith(b"{") else data[:10])
        with mock.patch.object(os, "write", side_effect=half):
            self.ok(claim_step(self.path, "job:1", "ring", 1, T0))
        self.assertEqual(self.lock.read_bytes(), b"")
        self.assertEqual(len(self.alert().steps), 1)
        self.assertEqual(int(self.lock.read_bytes()), self.path.stat().st_size)

    def test_neg_failed_size_note_keeps_the_old_proof(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.ok(claim_step(self.path, "job:1", "ring", 1, T0))
        old, before, real = self.lock.read_bytes(), self.path.read_bytes(), os.write

        def fails(fd, data):
            if data.startswith(b"{"):
                return real(fd, data)
            raise OSError("disk")

        def half_then_fails(fd, data):
            if data.startswith(b"{"):
                return real(fd, data)
            real(fd, b"9" * 5)
            raise OSError("disk")
        with mock.patch.object(os, "write", side_effect=fails):
            self.ok(claim_step(self.path, "job:1", "voice", 1, T0))
        self.assertEqual(self.lock.read_bytes(), old)
        self.path.write_bytes(before[:before.index(b"\n") + 1])  # cut from outside: the ring is gone
        self.no(claim_step(self.path, "job:1", "ring", 1, T0), "lost_lines")
        self.path.write_bytes(before)
        with mock.patch.object(os, "write", side_effect=half_then_fails):
            self.ok(claim_step(self.path, "job:1", "voice", 1, T0))
        self.assertEqual(self.lock.read_bytes(), b"")  # digits of two sizes prove nothing

    def test_neg_unread_size_note_is_not_taken_away(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        old, one, real, real_noted, asked = self.lock.read_bytes(), self.path.read_bytes(), os.write, \
            attn_ledger._noted, []

        def fails(fd, data):
            if data.startswith(b"{"):
                return real(fd, data)
            raise OSError("disk")

        def third_raises(lock):  # 1: the read of the ledger, 2: before the note is written, 3: the read-back
            asked.append(lock)
            if len(asked) == 3:
                raise OSError("disk")
            return real_noted(lock)
        with mock.patch.object(os, "write", side_effect=fails), \
                mock.patch.object(attn_ledger, "_noted", side_effect=third_raises):
            self.ok(claim_step(self.path, "job:1", "ring", 1, T0))
        self.assertEqual((len(asked), self.lock.read_bytes()), (3, old))
        self.path.write_bytes(one[:-1])  # the old proof still refuses a ledger that was cut below it
        self.no(claim_step(self.path, "job:1", "ring", 1, T0), "lost_lines")

    def test_short_first_size_note_is_no_proof(self):
        real = os.write
        for size in (1, 5, 12):
            with self.subTest(size):
                self.path.unlink(missing_ok=True)
                self.lock.write_bytes(b"")
                with mock.patch.object(os, "write", side_effect=lambda fd, data, size=size: real(
                        fd, data if data.startswith(b"{") else data[:size])), \
                        mock.patch.object(os, "ftruncate", side_effect=OSError("disk")):
                    self.ok(raise_alert(self.path, "job:1", "A", T0))
                self.assertEqual(len(self.lock.read_bytes()), size)
                self.assertEqual(self.alert().state, "open")
                self.assertEqual(self.lock.read_bytes(), b"%012d\n" % self.path.stat().st_size)
        for note in (b"0000x", b"-1", b" 12", b"0" * 13, b"\n"):
            with self.subTest(note):
                self.lock.write_bytes(note)
                self.all_refuse("corrupt_lock")

    def test_no_handle_or_lock_is_left(self):
        opened, closed, real_open, real_close = [], [], os.open, os.close
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        os.link(self.lock, self.root / "other")
        with mock.patch.object(os, "open", side_effect=lambda *a: opened.append(real_open(*a)) or opened[-1]), \
                mock.patch.object(os, "close", side_effect=lambda fd: closed.append(fd) or real_close(fd)):
            self.no(mark_seen(self.path, "job:1", T0), "not_plain_file")
            (self.root / "other").unlink()
            with mock.patch.object(attn_ledger, "_read", side_effect=RuntimeError("private words")):
                self.no(mark_seen(self.path, "job:1", T0), "internal_error")
        self.assertEqual((len(opened), closed), (2, opened))
        self.ok(mark_seen(self.path, "job:1", T0))


class TornTailTests(_Base):
    """What follows the last line end is a write that never finished."""

    def setUp(self):
        super().setUp()
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.good = self.path.read_bytes()

    def test_an_alert_is_taken_after_a_cut(self):
        whole = lines(rec("raised", key="job:SECRET"))
        for tail in (*(whole[:n] for n in range(1, len(whole))), b"\0" * 300, b"\xff"):
            with self.subTest(tail):
                self.path.write_bytes(self.good + tail)
                self.lock.unlink()
                self.assertEqual(list(load(self.path)), ["job:1"])
                self.assertEqual(self.path.read_bytes(), self.good + tail)  # a reader writes nothing
                with self.assertLogs(attn_ledger._log, "WARNING") as told:
                    self.ok(raise_alert(self.path, "job:2", "A", T0))
                    self.ok(mark_seen(self.path, "job:2", T0))
                self.assertEqual(self.path.read_bytes(),
                                 self.good + lines(rec(key="job:2"), rec("seen", key="job:2")))
                self.assertEqual(len(told.output), 1)  # said once, without the content
                self.assertIn("yarım kalan kayıt atıldı", told.output[0])
                self.assertNotIn("SECRET", told.output[0])

    def test_only_a_tail_is_an_empty_ledger(self):
        self.lock.unlink()
        self.path.write_bytes(self.good[:-1])
        self.assertEqual(load(self.path), {})
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.assertEqual(self.path.read_bytes(), self.good)

    def test_neg_a_damaged_whole_line_is_still_refused(self):
        for bad in (self.good[:20] + b"\n", b"\0" * 9 + b"\n", b"\n"):
            for data in (self.good + bad, self.good + bad + b"half", bad + self.good):
                with self.subTest(data[-40:]):
                    self.path.write_bytes(data)
                    self.all_refuse("corrupt_file")

    def test_neg_a_noted_line_is_never_a_tail(self):
        self.path.write_bytes(self.good[:-1])  # its write had finished: the lock file holds its size
        self.all_refuse("lost_lines")
        self.path.write_bytes(self.good[:-1] + b" " * 40)
        self.all_refuse("lost_lines")

    def test_neg_two_writers_after_a_cut_lose_no_line(self):
        self.path.write_bytes(self.good + b'{"event":"ra')
        gate, got = threading.Barrier(8), []

        def run(key):
            gate.wait(timeout=60)
            got.append(raise_alert(self.path, key, "A", T0))

        with mock.patch.object(attn_ledger, "_WAIT_S", 120):
            threads = [threading.Thread(target=run, args=(f"job:{n}",)) for n in range(2, 10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(got, [True] * 8)
        self.assertEqual(set(load(self.path)), {f"job:{n}" for n in range(1, 10)})
        self.assertEqual(self.path.read_bytes().count(b"\n"), 9)

    def test_neg_a_failed_write_after_a_cut_leaves_whole_lines(self):
        real = os.write
        for name, fail in (("write", lambda fd, data: real(fd, data[:20])), ("write", OSError("disk")),
                           ("ftruncate", OSError("disk")), ("fsync", OSError("disk"))):
            with self.subTest(name):
                self.path.write_bytes(self.good + b"half")
                self.lock.write_bytes(b"%012d\n" % len(self.good))
                with mock.patch.object(os, name, side_effect=fail):
                    self.assertIsInstance(raise_alert(self.path, "job:2", "A", T0), Refused)
                self.assertIn("job:1", load(self.path))
                self.ok(raise_alert(self.path, "job:3", "A", T0))
                self.assertEqual({"job:1", "job:3"} - set(load(self.path)), set())

    def test_the_cap_does_not_count_the_tail(self):
        new = lines(rec(key="job:2"))
        self.path.write_bytes(self.good + new[:-1])
        with mock.patch.object(attn_ledger, "MAX_BYTES", len(self.good + new) - 1):
            self.no(raise_alert(self.path, "job:2", "A", T0), "store_full")
        with mock.patch.object(attn_ledger, "MAX_BYTES", len(self.good + new)):
            self.ok(raise_alert(self.path, "job:2", "A", T0))


class AlertTests(_Base):
    def test_neg_same_event_is_not_raised_twice(self):
        self.ok(raise_alert(self.path, "job:1", "B", T0))
        for tier, at in (("B", T0), ("A", T0 + DAY)):
            self.no(raise_alert(self.path, "job:1", tier, at), "already_raised")
        self.ok(mark_seen(self.path, "job:1", T0 + 5))
        self.no(raise_alert(self.path, "job:1", "B", T0 + 9), "already_raised")
        self.assertEqual(len(self.path.read_bytes().splitlines()), 2)

    def test_neg_unknown_alert_is_refused(self):
        self.no(mark_seen(self.path, "job:1", T0), "unknown_key")
        self.no(claim_step(self.path, "job:1", "ring", 1, T0), "unknown_key")
        self.no(release(self.path, "job:1", "ring", 1, T0), "not_claimed")
        self.no(raise_alert(self.path, "job:1", "A", T0, replaces="job:0"), "unknown_key")
        self.no(raise_alert(self.path, "job:1", "A", T0, replaces="job:1"), "unknown_key")
        self.assertEqual(load(self.path), {})

    def test_neg_closed_alert_takes_no_step(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.ok(raise_alert(self.path, "job:2", "A", T0 + 1, replaces="job:1"))
        self.ok(mark_seen(self.path, "job:2", T0 + 2))
        for key, why in (("job:1", "already_replaced"), ("job:2", "already_seen")):
            self.no(claim_step(self.path, key, "voice", 1, T0 + 3), why)
            self.no(mark_seen(self.path, key, T0 + 3), why)
            self.no(raise_alert(self.path, "job:3", "A", T0 + 3, replaces=key), why)

    def test_neg_update_does_not_lower_an_urgent_alert(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.no(raise_alert(self.path, "job:2", "B", T0, replaces="job:1"), "lowers_urgent")
        self.assertEqual(self.alert().state, "open")
        self.ok(raise_alert(self.path, "job:3", "B", T0))
        self.ok(raise_alert(self.path, "job:4", "C", T0, replaces="job:3"))

    def test_seen_survives_restart(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.ok(claim_step(self.path, "job:1", "ring", 1, T0 + 1))
        self.ok(mark_seen(self.path, "job:1", T0 + 90.5))
        # the module keeps nothing between calls, so a new process knows just this file
        self.assertEqual([k for k, v in vars(attn_ledger).items()
                          if type(v) in (dict, list, set) and not k.startswith("__")], ["_FIELDS"])
        got = self.alert()
        self.assertEqual((got.state, got.closed_at, got.seen_after), ("seen", T0 + 90.5, 90.5))
        self.assertEqual(got.steps, {("ring", 1): T0 + 1})
        said = child("a = m.load(sys.argv[1])['job:1']\nprint((a.state, a.closed_at, a.seen_after, a.steps))", self.path)
        self.assertEqual(said, repr(("seen", T0 + 90.5, 90.5, {("ring", 1): T0 + 1})))

    def test_update_replaces_old_alert(self):
        self.ok(raise_alert(self.path, "quota:80", "B", T0))
        self.ok(raise_alert(self.path, "quota:90", "A", T0 + 60, replaces="quota:80"))
        old, new = self.alert("quota:80"), self.alert("quota:90")
        self.assertEqual((old.state, old.replaced_by, old.closed_at, old.seen_after),
                         ("replaced", "quota:90", T0 + 60, None))
        self.assertEqual((new.state, new.replaces, new.tier), ("open", "quota:80", "A"))
        self.assertEqual(len(self.path.read_bytes().splitlines()), 2)  # one line does both: no half update

    def test_open_or_set_back_clock_has_no_seen_time(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.assertIsNone(self.alert().seen_after)
        self.ok(mark_seen(self.path, "job:1", T0 - 60))  # he did see it, so this is not refused
        self.assertEqual((self.alert().state, self.alert().seen_after), ("seen", None))
        got = daily(load(self.path), T0 - DAY, T0 + DAY)
        self.assertEqual((got["seen"]["A"], got["seen_after"]["A"]), (1, []))

    def seen_times(self):
        return daily(load(self.path), T0 - DAY, T0 + DAY)["seen_after"]["A"]

    def test_replaced_alert_keeps_first_raise_time(self):
        self.ok(raise_alert(self.path, "job:1", "B", T0))
        self.ok(raise_alert(self.path, "job:2", "A", T0 + 3600, replaces="job:1"))
        self.ok(raise_alert(self.path, "job:3", "A", T0 + 7200, replaces="job:2"))
        self.ok(mark_seen(self.path, "job:3", T0 + 7210))
        self.assertEqual((self.alert("job:3").seen_after, self.seen_times()), (7210, [7210]))
        self.assertEqual((self.alert("job:1").seen_after, self.alert("job:3").raised_at), (None, T0 + 7200))

    def test_neg_set_back_clock_after_step_gives_no_time(self):
        def claim(key, at):
            self.ok(claim_step(self.path, key, "ring", 1, at))

        def give_back(key, claimed_at, at):
            self.ok(release_step(self.path, key, "ring", 1, claimed_at, at))

        def update(key, at):
            self.ok(raise_alert(self.path, key + "2", "A", at, replaces=key))
        cases = {
            "step": lambda: claim("a", T0 + 600),
            "released step": lambda: (claim("b", T0 + 600), give_back("b", T0 + 600, T0 + 5)),
            "release": lambda: (claim("c", T0 + 1), give_back("c", T0 + 1, T0 + 600)),
            "step of the old alert": lambda: (claim("d", T0 + 600), update("d", T0 + 10)),
            "late release of the old alert": lambda: (claim("e", T0 + 1), update("e", T0 + 10),
                                                      give_back("e", T0 + 1, T0 + 600)),
            "update": lambda: update("f", T0 + 600)}
        for key, (name, run) in zip("abcdef", cases.items(), strict=True):
            with self.subTest(name):
                self.ok(raise_alert(self.path, key, "A", T0))
                run()
                last = key + "2" if key in "def" else key
                self.ok(mark_seen(self.path, last, T0 + 20))
                self.assertEqual((self.alert(last).state, self.alert(last).seen_after), ("seen", None))
        self.assertEqual((daily(load(self.path), T0, T0 + DAY)["seen"]["A"], self.seen_times()), (6, []))

    def test_neg_clock_that_catches_up_again_gives_no_time(self):
        def claim(key, n, at):
            return lambda: self.ok(claim_step(self.path, key, "ring", n, at))

        def give_back(key, claimed_at, at):
            return lambda: self.ok(release_step(self.path, key, "ring", 1, claimed_at, at))

        def update(key, at):
            return lambda: self.ok(raise_alert(self.path, key + "2", "A", at, replaces=key))
        cases = {
            "release": [claim("a", 1, T0 + 600), give_back("a", T0 + 600, T0 + 10)],
            "release just before its claim": [claim("b", 1, T0 + 600), give_back("b", T0 + 600, T0 + 599.5)],
            "second claim": [claim("c", 1, T0 + 600), claim("c", 2, T0 + 10)],
            "claim before the raise": [claim("d", 1, T0 - 60)],
            "back and forth": [claim("e", 1, T0 + 600), claim("e", 2, T0 + 10), claim("e", 3, T0 + 610)],
            "update": [claim("f", 1, T0 + 600), update("f", T0 + 10)],
            "late release of the old alert": [claim("g", 1, T0 + 600), update("g", T0 + 601),
                                              give_back("g", T0 + 600, T0 + 10)]}
        for key, (name, runs) in zip("abcdefg", cases.items(), strict=True):
            with self.subTest(name):
                self.ok(raise_alert(self.path, key, "A", T0))
                for run in runs:
                    run()
                last = key + "2" if key in "fg" else key
                self.ok(mark_seen(self.path, last, T0 + 620))
                self.assertEqual((self.alert(last).state, self.alert(last).seen_after), ("seen", None))
        self.assertEqual((daily(load(self.path), T0, T0 + DAY)["seen"]["A"], self.seen_times()), (7, []))

    def test_neg_set_back_clock_on_another_alert_gives_no_time(self):
        self.ok(raise_alert(self.path, "a", "A", T0))
        self.ok(raise_alert(self.path, "b", "A", T0 + 600))
        self.ok(claim_step(self.path, "b", "ring", 1, T0 + 600))
        self.ok(raise_alert(self.path, "c", "A", T0 + 10))
        self.ok(mark_seen(self.path, "a", T0 + 620))  # at least 1210 s passed, not 620
        self.assertEqual((self.alert("a").state, self.alert("a").seen_after, self.seen_times()), ("seen", None, []))
        self.ok(mark_seen(self.path, "b", T0 + 630))
        self.ok(mark_seen(self.path, "c", T0 + 640))  # raised after the set-back: its time is right
        self.assertEqual((self.alert("b").seen_after, self.seen_times()), (None, [630]))

    def test_neg_every_record_shows_a_set_back_clock_to_all_unseen_alerts(self):
        shows = {
            "raise": rec(key="new", at=T0 + 10), "update": rec(key="new", at=T0 + 10, replaces="b"),
            "step": rec("step", key="b", n=2, at=T0 + 10), "seen": rec("seen", key="b", at=T0 + 10),
            "release": rec("released", key="b", claimed_at=T0 + 600, at=T0 + 10),
            "release of a seen alert": rec("released", key="done", claimed_at=T0 + 5, at=T0 + 10)}
        for name, record in shows.items():
            with self.subTest(name):
                self.lock.write_bytes(b"")
                self.path.write_bytes(lines(
                    rec(key="done"), rec("step", key="done", at=T0 + 5), rec("seen", key="done", at=T0 + 7),
                    rec(key="old"), rec(key="a", at=T0 + 1, replaces="old"),
                    rec(key="b"), rec("step", key="b", at=T0 + 600), record,
                    rec(key="late", at=T0 + 11), rec("seen", key="late", at=T0 + 14),
                    rec("seen", key="a", at=T0 + 620)))
                self.assertIsNone(self.alert("a").seen_after)
                self.assertEqual(self.seen_times(), [7, 3])  # seen before it, and raised after it: both are right

    def test_many_set_backs_one_pass(self):
        """Counts the looks at a chain, not the time: a file that steps back at every record stays linear."""
        looks = [0]

        class Counted(attn_ledger._Chain):
            def __getattribute__(self, name):
                looks[0] += name in ("back", "seen")
                return super().__getattribute__(name)

        def replay(count):
            """count alerts and an update of each second one, each record 6 s before the one above it."""
            records = [rec(key="done", at=T0), rec("seen", key="done", at=T0 + 7)]
            for i in range(count):
                records.append(rec(key=f"a{i}", at=T0 - 12 * i))
                if i % 2:
                    records.append(rec(key=f"b{i}", at=T0 - 12 * i - 6, replaces=f"a{i}"))
            records.append(rec("seen", key=f"a{count - 1}", at=T0 - 12 * (count - 1) + 9))
            self.lock.write_bytes(b"")
            self.path.write_bytes(lines(*records))
            looks[0] = 0
            with mock.patch.object(attn_ledger, "_Chain", Counted):
                alerts = load(self.path)
            self.assertIs(type(alerts), dict, alerts)
            return alerts, looks[0]
        _, few = replay(101)
        alerts, many = replay(401)
        self.assertLess(many, 5 * few)  # four times the records; visiting all alerts each time gives sixteen
        self.assertEqual({key for key, alert in alerts.items() if not alert.chain.back}, {"done", "a400"})
        self.assertEqual(self.seen_times(), [7, 9])

    def test_small_step_back_on_another_alert_keeps_the_time(self):
        self.ok(raise_alert(self.path, "a", "A", T0))
        self.ok(raise_alert(self.path, "b", "A", T0 + 10))
        self.ok(raise_alert(self.path, "c", "A", T0 + 5))  # 5 s: it may have waited for the lock
        self.ok(mark_seen(self.path, "a", T0 + 20))
        self.assertEqual(self.seen_times(), [20])
        self.ok(raise_alert(self.path, "d", "A", T0 + 14.5))  # 5.5 s
        self.ok(mark_seen(self.path, "b", T0 + 21))
        self.ok(mark_seen(self.path, "d", T0 + 21.5))
        self.assertEqual(self.seen_times(), [20, 7])

    def test_neg_alert_found_late_is_not_dated_before_the_last_record(self):
        def given_back():
            self.ok(claim_step(self.path, "b", "ring", 1, T0 + 20))
            self.ok(mark_seen(self.path, "b", T0 + 30))
            self.ok(release_step(self.path, "b", "ring", 1, T0 + 20, T0 + 60))
        for name, record, at in (
                ("raised", lambda: None, T0 + 10),
                ("planned", lambda: self.ok(attn_ledger.plan_route(self.path, "b", ("ring",), T0 + 20)), T0 + 20),
                ("step", lambda: self.ok(claim_step(self.path, "b", "ring", 1, T0 + 30)), T0 + 30),
                ("seen", lambda: self.ok(mark_seen(self.path, "b", T0 + 40)), T0 + 40),
                ("released after seen", given_back, T0 + 60)):
            with self.subTest(name):
                self.path = self.root / f"{name}.jsonl"
                self.ok(raise_alert(self.path, "a", "A", T0))
                self.ok(raise_alert(self.path, "b", "A", T0 + 10))
                record()
                at_first = last_at(self.path)
                self.assertEqual(at_first, at)
                self.ok(raise_alert(self.path, "c", "A", T0 + 5, clock=Clock(T0 + 90, at_first)))
                self.assertEqual(self.alert("c").raised_at, at)
                self.ok(raise_alert(self.path, "d", "A", T0 + 80, clock=Clock(T0 + 90, at_first)))
                self.assertEqual(self.alert("d").raised_at, T0 + 80)  # its own time when that is later
                self.ok(mark_seen(self.path, "a", T0 + 100))
                self.assertEqual(self.alert("a").seen_after, 100)

    def test_neg_alert_found_late_after_a_set_back_clock(self):
        self.ok(raise_alert(self.path, "a", "A", T0 + 1000))
        self.ok(raise_alert(self.path, "b", "A", T0, clock=Clock(T0 + 50, T0 + 1000)))  # never after now
        self.assertEqual(self.alert("b").raised_at, T0 + 50)
        self.ok(raise_alert(self.path, "c", "A", T0, clock=Clock(T0 + 70, T0 + 1000)))  # from here on the new clock counts
        self.assertEqual(self.alert("c").raised_at, T0 + 50)

    def test_neg_bad_now_is_refused(self):
        each(self, [*(bad for bad in HOSTILE_NUMBERS if bad is not None), 0, -1, T0 * 1000],  # None: not given
             lambda now: self.no(raise_alert(self.path, "job:1", "A", T0, clock=Clock(now)), "bad_time"))
        self.assertFalse(self.path.exists())

    def test_neg_no_record_of_a_pass_is_dated_before_one_written_meanwhile(self):
        for late in (3, 6, 120):
            with self.subTest(late):
                self.path = self.root / f"{late}.jsonl"
                for key in "abc":
                    self.ok(raise_alert(self.path, key, "A", T0))
                clock = Clock(T0 + 10, last_at(self.path))
                self.ok(mark_seen(self.path, "a", T0 + 10 + late))
                self.ok(attn_ledger.plan_route(self.path, "b", ("ring",), T0 + 10, clock))
                self.ok(claim_step(self.path, "b", "ring", 1, T0 + 10, clock))
                self.assertEqual((clock.at, self.alert("b").steps[("ring", 1)]), (T0 + 10 + late,) * 2)
                self.ok(release_step(self.path, "b", "ring", 1, clock.at, T0 + 10, clock))
                self.ok(mark_seen(self.path, "b", T0 + 200))
                self.ok(mark_seen(self.path, "c", T0 + 200))
                self.assertEqual(self.seen_times(), [10 + late, 200, 200])

    def test_neg_clock_set_back_is_still_seen_with_a_clock(self):
        for back, after in ((5, 100), (6, None)):
            with self.subTest(back):
                self.path = self.root / f"{back}.jsonl"
                self.ok(raise_alert(self.path, "a", "A", T0))
                self.ok(raise_alert(self.path, "b", "A", T0 + 50))
                clock = Clock(T0 + 50 - back, last_at(self.path))
                self.ok(claim_step(self.path, "b", "ring", 1, clock.now, clock))
                self.ok(mark_seen(self.path, "a", T0 + 100))
                self.assertEqual((clock.at, self.alert("a").seen_after), (T0 + 50 if after else T0 + 44, after))

    def test_neg_record_written_meanwhile_counts_after_a_set_back_clock_too(self):
        self.ok(raise_alert(self.path, "a", "A", T0 + 1000))
        clock = Clock(T0 + 10, last_at(self.path))
        self.ok(raise_alert(self.path, "b", "A", T0 + 10, clock=clock))
        self.ok(mark_seen(self.path, "a", T0 + 130))
        self.ok(claim_step(self.path, "b", "ring", 1, T0 + 10, clock))
        self.assertEqual(clock.at, T0 + 130)
        self.ok(mark_seen(self.path, "b", T0 + 200))
        self.assertEqual(self.alert("b").seen_after, 190)

    def test_neg_last_at_without_a_sound_ledger(self):
        self.assertEqual(last_at(self.path), 0)
        self.assertFalse(self.path.exists())
        self.path.write_text("{broken\n", encoding="utf-8")
        self.assertEqual(last_at(self.path), load(self.path))
        self.assertIsInstance(last_at(self.path), Refused)

    def test_neg_small_steps_back_add_up(self):
        """The latest time stays the latest: each record is just 3 s earlier than the one before it."""
        self.ok(raise_alert(self.path, "a", "A", T0))
        for n, at in enumerate((T0 + 600, T0 + 597, T0 + 594), 1):
            self.ok(raise_alert(self.path, f"b{n}", "A", at))
        self.ok(mark_seen(self.path, "a", T0 + 610))
        self.assertEqual(self.seen_times(), [])

    def test_caller_that_waited_for_the_lock_keeps_the_time(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.ok(claim_step(self.path, "job:1", "ring", 1, T0 + 10))
        self.ok(claim_step(self.path, "job:1", "toast", 1, T0 + 5))
        self.ok(release_step(self.path, "job:1", "ring", 1, T0 + 10, T0 + 10))
        self.ok(mark_seen(self.path, "job:1", T0 + 20))
        self.assertEqual(self.seen_times(), [20])

    def test_release_after_seen_keeps_the_time(self):
        self.ok(raise_alert(self.path, "job:1", "A", T0))
        self.ok(claim_step(self.path, "job:1", "ring", 1, T0 + 20))
        self.ok(mark_seen(self.path, "job:1", T0 + 20))
        self.ok(release_step(self.path, "job:1", "ring", 1, T0 + 20, T0 + 30))
        self.assertEqual(self.seen_times(), [20])

    def test_daily_counts_and_time_until_seen(self):
        self.ok(raise_alert(self.path, "a", "A", T0 - 1))
        self.ok(raise_alert(self.path, "b", "A", T0))
        for step, n, at in (("ring", 1, T0), ("voice", 1, T0 + 5), ("voice", 2, T0 + 9)):
            self.ok(claim_step(self.path, "a", step, n, at))
        self.ok(release_step(self.path, "a", "voice", 2, T0 + 9, T0 + 10))
        self.ok(mark_seen(self.path, "a", T0 + 19))
        self.ok(raise_alert(self.path, "c", "C", T0 + DAY - 1))
        self.ok(raise_alert(self.path, "e", "D", T0 + DAY - 0.5, replaces="c"))
        self.ok(raise_alert(self.path, "d", "C", T0 + DAY))
        self.ok(claim_step(self.path, "b", "toast", 1, T0 + DAY))
        self.ok(mark_seen(self.path, "b", T0 + DAY))
        got = daily(load(self.path), T0, T0 + DAY)
        zero = {"ring": 0, "toast": 0, "telegram": 0, "voice": 0, "summary": 0}
        self.assertEqual(got, {
            "raised": {"A": 1, "B": 0, "C": 1, "D": 1}, "seen": {"A": 1, "B": 0, "C": 0, "D": 0},
            "over": {"A": 0, "B": 0, "C": 0, "D": 0},
            "replaced": {"A": 0, "B": 0, "C": 1, "D": 0},
            "steps": {"A": {**zero, "ring": 1, "voice": 1}, "B": zero, "C": zero, "D": zero},
            "seen_after": {"A": [20], "B": [], "C": [], "D": []}})

    def test_neg_an_alert_whose_fact_is_over_is_not_counted_as_seen(self):
        for key in ("a", "b"):
            self.ok(raise_alert(self.path, key, "B", T0))
            self.ok(claim_step(self.path, key, "ring", 1, T0))
        self.ok(mark_over(self.path, "a", T0 + 60))
        self.ok(mark_seen(self.path, "b", T0 + 90))
        alerts = load(self.path)
        self.assertEqual([(alerts[k].state, alerts[k].seen_after, alerts[k].closed_at) for k in ("a", "b")],
                         [("over", None, T0 + 60), ("seen", 90, T0 + 90)])
        got = daily(alerts, T0, T0 + DAY)
        self.assertEqual((got["seen"]["B"], got["over"]["B"], got["seen_after"]["B"]), (1, 1, [90]))
        later = daily(alerts, T0 + DAY, T0 + 2 * DAY)
        self.assertEqual(later["over"]["B"], 0)

    def test_neg_an_alert_is_closed_once_as_seen_or_as_over(self):
        for key, first, second in (("a", mark_over, mark_over), ("b", mark_over, mark_seen), ("c", mark_seen, mark_over)):
            with self.subTest(first=first.__name__, second=second.__name__):
                self.ok(raise_alert(self.path, key, "B", T0))
                self.ok(first(self.path, key, T0 + 1))
                before = self.path.read_bytes()
                self.no(second(self.path, key, T0 + 2), "already_" + first.__name__.removeprefix("mark_"))
                self.no(claim_step(self.path, key, "ring", 1, T0 + 2), "already_" + first.__name__.removeprefix("mark_"))
                self.assertEqual(self.path.read_bytes(), before)

    def test_neg_over_lines_that_do_not_fit_are_refused(self):
        good = lines(rec(), rec("over"))
        self.path.write_bytes(good)
        self.assertEqual(load(self.path)["job:1"].state, "over")
        for name, raw in (("before raised", lines(rec("over"))), ("twice", lines(rec(), rec("over"), rec("over"))),
                          ("with a step", lines(rec(), rec("over", step="ring"))),
                          ("after seen", lines(rec(), rec("seen"), rec("over")))):
            with self.subTest(name):
                self.path.write_bytes(raw)
                self.assertIsInstance(load(self.path), Refused)
                self.assertEqual(self.path.read_bytes(), raw)

    def test_an_older_ledger_without_over_is_read_as_before(self):
        self.path.write_bytes(lines(rec(), rec("step"), rec("seen", at=T0 + 5)))
        got = daily(load(self.path), T0, T0 + DAY)
        self.assertEqual((got["seen"]["A"], got["over"]["A"], got["seen_after"]["A"]), (1, 0, [5]))

    def test_neg_a_step_that_is_given_up_is_one_line_and_no_step_of_the_day(self):
        self.ok(raise_alert(self.path, "job:1", "B", T0))
        before = self.path.read_bytes()
        self.ok(give_up_step(self.path, "job:1", "telegram", T0 + 1))
        self.assertEqual(self.path.read_bytes(), before + lines(rec("given_up", step="telegram", at=T0 + 1)))
        got = self.alert()
        self.assertEqual((got.state, got.given_up, got.steps, got.released), ("open", {"telegram": T0 + 1}, {}, set()))
        self.assertEqual(set(daily(load(self.path), T0, T0 + DAY)["steps"]["B"].values()), {0})

    def test_neg_a_step_is_given_up_once_and_never_claimed_again(self):
        self.ok(raise_alert(self.path, "job:1", "B", T0))
        self.no(give_up_step(self.path, "job:2", "telegram", T0), "unknown_key")
        self.ok(claim_step(self.path, "job:1", "telegram", 1, T0))
        self.ok(give_up_step(self.path, "job:1", "telegram", T0 + 1))
        before = self.path.read_bytes()
        self.no(give_up_step(self.path, "job:1", "telegram", T0 + 2), "already_given_up")
        self.no(claim_step(self.path, "job:1", "telegram", 2, T0 + 2), "already_given_up")
        self.assertEqual(self.path.read_bytes(), before)
        self.ok(release_step(self.path, "job:1", "telegram", 1, T0, T0 + 3))  # an earlier claim can still be given back
        self.ok(claim_step(self.path, "job:1", "ring", 1, T0 + 3))
        self.ok(mark_seen(self.path, "job:1", T0 + 4))
        self.no(give_up_step(self.path, "job:1", "toast", T0 + 5), "already_seen")

    def test_neg_given_up_lines_that_do_not_fit_are_refused(self):
        self.path.write_bytes(lines(rec(), rec("given_up")))
        self.assertEqual(self.alert().given_up, {"ring": T0})
        for name, raw in (("before raised", lines(rec("given_up"))),
                          ("twice", lines(rec(), rec("given_up"), rec("given_up"))),
                          ("with a number", lines(rec(), rec("given_up", n=1))),
                          ("no step", lines(rec(), rec("given_up", step=None))),
                          ("step after it", lines(rec(), rec("given_up"), rec("step"))),
                          ("after over", lines(rec(), rec("over"), rec("given_up")))):
            with self.subTest(name):
                self.path.write_bytes(raw)
                self.assertIsInstance(load(self.path), Refused)
                self.assertEqual(self.path.read_bytes(), raw)

    def test_three_days_of_real_use(self):
        """The silent trial as a file: 40 alerts a day and an urgent one that repeats every 5 minutes, unseen."""
        records = [rec(key="disk:full")]
        records += [rec("step", key="disk:full", step="voice", n=n, at=T0 + 300 * n) for n in range(1, 865)]
        for i in range(120):
            key, at = f"job:E3LEDGER1:{i}", T0 + 2000 * i + 0.25
            records += [rec(key=key, tier="C", at=at), rec("step", key=key, at=at),
                        rec("seen", key=key, at=at + 60)]
        self.path.write_bytes(lines(*records))
        self.assertLess(self.path.stat().st_size * 30, attn_ledger.MAX_BYTES * 2)  # about a month fits
        got = daily(load(self.path), T0, T0 + DAY)
        self.assertEqual((got["steps"]["A"]["voice"], got["raised"]["C"], got["seen_after"]["C"]),
                         (287, 44, [60.0] * 44))
        self.ok(claim_step(self.path, "disk:full", "voice", 865, T0 + 3 * DAY))


class OnceTests(_Base):
    def setUp(self):
        super().setUp()
        self.ok(raise_alert(self.path, "job:1", "A", T0))

    def claim(self):
        return claim_step(self.path, "job:1", "voice", 1, T0 + 1)

    def test_neg_step_is_claimed_once(self):
        self.ok(self.claim())
        self.no(self.claim(), "already_claimed")
        self.ok(claim_step(self.path, "job:1", "voice", 2, T0 + 1))
        self.ok(claim_step(self.path, "job:1", "ring", 1, T0 + 1))

    def test_neg_second_caller_between_check_and_write(self):
        real, second = attn_ledger._append, []

        def late(*args):
            second.append(self.claim())
            real(*args)
        with mock.patch.object(attn_ledger, "_WAIT_S", 0), mock.patch.object(attn_ledger, "_append", late):
            self.ok(self.claim())
        self.assertEqual(second, [Refused("locked")])
        self.no(self.claim(), "already_claimed")

    def test_neg_many_callers_one_claim(self):
        got = []
        with mock.patch.object(attn_ledger, "_WAIT_S", 120):
            threads = [threading.Thread(target=lambda: got.append(self.claim())) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(sorted(map(repr, got)), sorted([repr(Refused("already_claimed"))] * 7 + ["True"]))

    def test_neg_store_that_raises_after_the_write_keeps_the_claim(self):
        for n, error in ((1, OSError("disk")), (2, RuntimeError("private words"))):
            with self.subTest(n), mock.patch.object(os, "fsync", side_effect=error):
                self.no(claim_step(self.path, "job:1", "voice", n, T0), "unknown")
            self.no(claim_step(self.path, "job:1", "voice", n, T0), "already_claimed")

    def test_neg_half_write_is_taken_back(self):
        real, before = os.write, self.path.read_bytes()

        def half(fd, data):
            real(fd, data[:20])
            return 20

        def half_then_error(fd, data):
            real(fd, data[:20])
            raise OSError("disk full")
        for fake in (half, half_then_error):
            with self.subTest(fake.__name__), mock.patch.object(os, "write", side_effect=fake):
                self.no(self.claim(), "write_failed")
            self.assertEqual(self.path.read_bytes(), before)
        self.ok(self.claim())

    def test_neg_half_write_that_stays_is_unknown(self):
        real = os.write
        with mock.patch.object(os, "write", side_effect=lambda fd, data: real(fd, data[:20])), \
                mock.patch.object(os, "ftruncate", side_effect=OSError("disk")):
            self.no(self.claim(), "unknown")
        self.assertEqual(self.alert().steps, {})  # the half line is no claim: its caller got no True
        self.ok(self.claim())

    def test_released_step_can_be_claimed_again(self):
        self.ok(self.claim())
        self.ok(release_step(self.path, "job:1", "voice", 1, T0 + 1, T0 + 2))
        self.no(release_step(self.path, "job:1", "voice", 1, T0 + 1, T0 + 2), "not_claimed")
        self.ok(claim_step(self.path, "job:1", "voice", 1, T0 + 2))
        self.ok(mark_seen(self.path, "job:1", T0 + 3))
        self.ok(release_step(self.path, "job:1", "voice", 1, T0 + 2, T0 + 4))  # a late answer, after he saw it
        self.assertEqual((self.alert().state, self.alert().steps), ("seen", {}))

    def test_neg_repeated_release_keeps_the_new_claim(self):
        self.ok(self.claim())
        self.ok(release_step(self.path, "job:1", "voice", 1, T0 + 1, T0 + 2))
        self.no(self.claim(), "already_released")  # the same time again: a repeated release could not tell them apart
        self.ok(claim_step(self.path, "job:1", "voice", 1, T0 + 3))
        self.no(release_step(self.path, "job:1", "voice", 1, T0 + 1, T0 + 4), "not_claimed")
        self.assertEqual(self.alert().steps, {("voice", 1): T0 + 3})
        self.no(claim_step(self.path, "job:1", "voice", 1, T0 + 5), "already_claimed")
        self.ok(release_step(self.path, "job:1", "voice", 1, T0 + 3, T0 + 5))
        self.no(self.claim(), "already_released")  # every time given back counts, not only the last one
        self.ok(claim_step(self.path, "job:1", "voice", 1, T0 + 6))
        self.no(release_step(self.path, "job:1", "voice", 1, T0 + 1, T0 + 7), "not_claimed")

    def test_neg_route_is_written_once(self):
        route = ("ring", "telegram")
        self.assertEqual((self.alert().route, self.alert().planned_at), ((), None))
        self.ok(attn_ledger.plan_route(self.path, "job:1", route, T0 + 1))
        self.assertEqual((self.alert().route, self.alert().planned_at), (route, T0 + 1))
        self.no(attn_ledger.plan_route(self.path, "job:1", ("toast",), T0 + 2), "already_planned")
        self.assertEqual(self.alert().route, route)
        self.no(attn_ledger.plan_route(self.path, "job:2", route, T0 + 2), "unknown_key")

    def test_neg_bad_or_late_route_is_refused(self):
        for steps in ((), None, ["ring"], "ring", ("ring", "ring"), ("email",), (1,), (["ring"],), ("ring", None)):
            with self.subTest(steps=repr(steps)):
                self.no(attn_ledger.plan_route(self.path, "job:1", steps, T0 + 1), "bad_step")
        self.ok(mark_seen(self.path, "job:1", T0 + 1))
        self.no(attn_ledger.plan_route(self.path, "job:1", ("ring",), T0 + 2), "already_seen")

    def test_neg_second_pass_is_busy_until_the_first_ends(self):
        code = "with m.pass_lock(sys.argv[1]) as held:\n    print(held)"
        with attn_ledger.pass_lock(self.path) as held:
            self.assertEqual(held, os.path.normcase(str(self.path)))
            with attn_ledger.pass_lock(str(self.path)) as second:
                self.assertEqual(second, Refused("busy"))
            self.assertEqual(child(code, self.path), repr(Refused("busy")))
            self.ok(self.claim())  # the lock of the records is another one
        self.assertEqual(child(code, self.path), held)  # the file is still there and blocks nobody

    def test_neg_pass_lock_is_free_after_an_error_or_a_killed_process(self):
        with self.assertRaises(ValueError), attn_ledger.pass_lock(self.path):
            raise ValueError("private")
        child("held = m.pass_lock(sys.argv[1])\nheld.__enter__()\nimport os\nos._exit(1)", self.path)
        with attn_ledger.pass_lock(self.path) as held:
            self.assertIs(type(held), str)

    def test_neg_pass_lock_on_a_bad_path_is_refused(self):
        for path in (None, 7, "", b"x", _BadPath(), self.root / "none" / "a.jsonl"):
            with self.subTest(kind=type(path).__name__), attn_ledger.pass_lock(path) as held:
                self.assertIs(type(held), Refused)
                self.assertNotEqual(held.reason, "busy")

    def test_neg_other_process_cannot_claim_too(self):
        code = "m._WAIT_S = float(sys.argv[2])\nprint(m.claim_step(sys.argv[1], 'job:1', 'voice', 1, int(sys.argv[3])))"
        with attn_ledger._locked(str(self.path)):
            self.assertEqual(child(code, self.path, 0, T0), repr(Refused("locked")))
        self.assertEqual(child(code, self.path, 120, T0), "True")
        self.no(self.claim(), "already_claimed")

    def test_failed_close_does_not_undo_the_claim(self):
        real = os.close

        def close(fd):
            real(fd)
            raise OSError("disk")
        with mock.patch.object(os, "close", side_effect=close):
            self.ok(self.claim())
        self.no(self.claim(), "already_claimed")


if __name__ == "__main__":
    unittest.main()
