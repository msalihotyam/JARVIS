"""E7OLDAPP1: only the link of the old packaged app is moved, and nothing is ever deleted."""
from __future__ import annotations

import _winapi
import contextlib
import io
import os
import stat
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PySide6.QtCore import QFile

from scripts import retire_old_link as mod
from scripts.retire_old_link import Refused, Retired, retire

PC = bytes.fromhex("e04fd020ea3a6910a2d808002b30309d")
USER = bytes.fromhex("471a0359723fa74489c55595fe6b30ee")
LINK_CLASS = bytes.fromhex("0114020000000000c000000000000046")


def item(body: bytes) -> bytes:
    return struct.pack("<H", len(body) + 2) + body


def named(name: str, signature: int = 0xBEEF0004) -> bytes:
    """One file item: a 14 byte head, then the block with the long name, then the block's offset."""
    block = struct.pack("<HHIIIH", 0, 9, signature, 0, 0, 18) + name.encode("utf-16-le") + b"\0\0"
    return item(bytes(12) + block + struct.pack("<H", 14))


def pc_items(target: str, signature: int = 0xBEEF0004) -> list[bytes]:
    drive, *names = target.split("\\")
    return [item(b"\x1f\x50" + PC), item(b"\x2f" + drive.encode() + b"\\" + bytes(19)),
            *(named(name, signature) for name in names)]


def user_items(target: str) -> list[bytes]:
    return [item(b"\x1f\x49" + USER), *(named(name) for name in target.split("\\")[3:])]


def link_bytes(target: str, *, items: list[bytes] | None = None, size: int = 76, flags: int = 0x3,
               kind: bytes = LINK_CLASS, where: int = 1, suffix: bytes = b"") -> bytes:
    """A small link; every argument besides ``target`` makes one field odd and keeps the rest valid."""
    ids = b"".join(pc_items(target) if items is None else items) + b"\0\0"
    path = target.encode("cp1254") + b"\0"
    info = struct.pack("<6I", 28, where, 0, 28, 0, 28 + len(path)) + path + suffix + b"\0"
    head = struct.pack("<I16sI", size, kind, flags).ljust(size, b"\0")
    return head + struct.pack("<H", len(ids)) + ids + struct.pack("<I", len(info) + 4) + info


def snapshot(folder: Path) -> dict[str, tuple[int, bytes]]:
    return {str(path): (path.lstat().st_mtime_ns, path.read_bytes() if path.is_file() else b"")
            for path in folder.rglob("*")}


class _Case(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.base = Path(os.path.realpath(holder.name))
        self.desktop = self.base / "Desktop"
        self.archive = self.base / "JARVIS arşiv"
        self.app = self.base / "Apps" / "JARVIS"
        self.release = self.app / "releases" / "1.0.0-71ba549"
        self.release.mkdir(parents=True)
        self.desktop.mkdir()
        (self.release / "JARVIS.exe").write_bytes(b"old app")
        _winapi.CreateJunction(str(self.release), str(self.app / "current"))
        self.addCleanup(os.rmdir, self.app / "current")
        self.target = str(self.app / "current" / "JARVIS.exe")
        self.link = self.desktop / "JARVIS.lnk"

    def real_link(self, target: str | Path) -> None:
        self.assertTrue(QFile.link(str(target), str(self.link)))

    def run_it(self, **changed):
        args = {"desktop": self.desktop, "old_app": self.app, "archive": self.archive, "apply": True}
        args.update(changed)
        return retire(args.pop("desktop"), args.pop("old_app"), args.pop("archive"), **args)

    def assert_kept(self, reason: str, **changed) -> None:
        before = snapshot(self.base)
        self.assertEqual(self.run_it(**changed), Refused(reason))
        self.assertEqual(snapshot(self.base), before)


class NegativeTests(_Case):
    def test_neg_link_to_any_other_target_is_kept(self):
        others = [self.release / "JARVIS.exe", self.app / "JARVIS.exe", self.app / "current" / "b.exe",
                  self.base / "Apps" / "JARVIS2" / "current" / "JARVIS.exe"]
        for other in others:
            other.parent.mkdir(parents=True, exist_ok=True)
            other.write_bytes(b"x")
            with self.subTest(other=other.name):
                self.real_link(other)
                self.assert_kept("other_target")
                self.link.unlink()

    def test_neg_unreadable_link_is_kept(self):
        good = pc_items(self.target)
        cases = {
            "empty": b"",
            "text": b"[InternetShortcut]\r\n" * 20,
            "header size": link_bytes(self.target, size=80),
            "class id": link_bytes(self.target, kind=bytes(16)),
            "no item list": link_bytes(self.target, flags=0x2),
            "no path record": link_bytes(self.target, flags=0x1),
            "target in variables": link_bytes(self.target, flags=0x203),
            "network target": link_bytes(self.target, where=3),
            "path goes on": link_bytes(self.target, suffix=b"x"),
            "no items": link_bytes(self.target, items=[]),
            "root only": link_bytes(self.target, items=good[:1]),
            "other root": link_bytes(self.target, items=[item(b"\x1f\x50" + bytes(16)), *good[1:]]),
            "other drive": link_bytes(self.target, items=pc_items("Q" + self.target[1:])),
            "other file": link_bytes(self.target, items=[*good[:-1], named("other.exe")]),
            "no long name": link_bytes(self.target, items=pc_items(self.target, 0xBEEF0005)),
            "not ascii": link_bytes(self.target.replace("JARVIS.exe", "JARVİS.exe")),
        }
        for name, raw in cases.items():
            with self.subTest(name):
                self.link.write_bytes(raw)
                self.assert_kept("unreadable_link")

    def test_neg_link_cut_at_any_place_is_kept(self):
        raw = link_bytes(self.target)
        for length in range(0, len(raw), 5):
            self.link.write_bytes(raw[:length])
            self.assertEqual(self.run_it(), Refused("unreadable_link"), length)
        self.assertFalse(self.archive.exists())

    def test_neg_link_over_the_size_cap_is_kept(self):
        raw = link_bytes(self.target)
        self.link.write_bytes(raw)
        os.truncate(self.link, 64 * 1024 + 1)
        self.assert_kept("unreadable_link")
        os.truncate(self.link, 64 * 1024)
        self.assertTrue(self.run_it().moved)

    def test_neg_user_folder_link_needs_the_same_path_below_a_user(self):
        for app, items, expected in (
                (r"C:\Users\nobody\Apps\JARVIS", user_items, Retired(False, None)),
                (r"C:\Other\nobody\Apps\JARVIS", user_items, Refused("unreadable_link")),
                (r"C:\Users\nobody\Apps\JARVIS", lambda t: user_items(t.replace("Apps", "Else")),
                 Refused("unreadable_link")),
                (r"C:\Users\nobody\Apps\JARVIS", lambda t: [item(b"\x1f\x49" + bytes(16)), *user_items(t)[1:]],
                 Refused("unreadable_link"))):
            with self.subTest(app=app, expected=expected):
                target = app + r"\current\JARVIS.exe"
                self.link.write_bytes(link_bytes(target, items=items(target)))
                self.assertEqual(self.run_it(old_app=app, apply=False), expected)

    def test_neg_link_that_is_no_plain_file_or_cannot_be_opened_is_kept(self):
        self.real_link(self.target)
        with mock.patch.object(mod.os, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFLNK)):
            self.assertEqual(self.run_it(), Refused("unreadable_link"))
        with mock.patch.object(mod, "open", side_effect=PermissionError, create=True):
            self.assertEqual(self.run_it(), Refused("unreadable_link"))
        self.assertTrue(self.link.exists())
        self.link.unlink()
        self.link.mkdir()
        self.assert_kept("unreadable_link")

    def test_neg_missing_link_changes_nothing(self):
        self.assert_kept("no_link")

    def test_neg_release_folder_is_never_touched(self):
        self.real_link(self.target)
        before = snapshot(self.app)
        self.assertTrue(self.run_it().moved)
        self.assertEqual(snapshot(self.app), before)
        inside = self.release / "JARVIS.lnk"
        inside.write_bytes(link_bytes(self.target))
        self.assert_kept("in_old_app", desktop=self.release)
        self.link.write_bytes(link_bytes(self.target))
        for archive in (self.app, self.app / "arşiv", Path(str(self.release).upper())):
            self.assert_kept("in_old_app", archive=archive)

    def test_neg_archive_is_the_desktop(self):
        self.real_link(self.target)
        self.assert_kept("bad_path", archive=str(self.desktop).upper())

    def test_neg_path_through_a_junction_or_dots_is_refused(self):
        self.real_link(self.target)
        way = self.base / "way"
        _winapi.CreateJunction(str(self.desktop), str(way))
        self.addCleanup(os.rmdir, way)
        for name in ("desktop", "old_app", "archive"):
            for path in (way, str(self.desktop / ".." / "Desktop")):
                with self.subTest(name=name, path=str(path)[-10:]):
                    self.assertEqual(self.run_it(**{name: path}), Refused("bad_path"))
        self.assertTrue(self.link.exists())

    def test_neg_path_of_a_wrong_form_is_refused_before_windows_is_asked(self):
        wrong = [None, 5, b"C:\\x", "", "x", r"C:x", "C:\\", r"\\server\share\x", r"\\?\C:\x", r"C:\x:y",
                 "C:\\x\0y"]
        with mock.patch.object(mod.os.path, "realpath", side_effect=lambda path: path) as asked:
            for path in wrong:
                with self.subTest(path=path):
                    self.assertEqual(self.run_it(desktop=path), Refused("bad_path"))
            asked.assert_not_called()
        with mock.patch.object(mod.os.path, "realpath", side_effect=OSError):
            self.assertEqual(self.run_it(), Refused("bad_path"))

    def test_neg_move_that_fails_keeps_the_link(self):
        self.real_link(self.target)
        with mock.patch.object(mod.os, "rename", side_effect=PermissionError):
            self.assertEqual(self.run_it(), Refused("not_moved"))
        self.archive.rmdir()
        self.assert_kept("not_moved", archive=self.base / "missing" / "JARVIS arşiv")
        self.archive.write_bytes(b"a file")
        self.assert_kept("not_moved")

    def test_neg_full_archive_keeps_the_link(self):
        self.real_link(self.target)
        self.archive.mkdir()
        for name in ("JARVIS.lnk", "JARVIS (2).lnk"):
            (self.archive / name).write_bytes(b"older")
        with mock.patch.object(mod, "_MAX_ARCHIVED", 2):
            self.assert_kept("not_moved")


class MoveTests(_Case):
    def test_dry_run_is_the_default(self):
        self.real_link(self.target)
        before = snapshot(self.base)
        self.assertEqual(retire(self.desktop, self.app, self.archive), Retired(False, None))
        for apply in (1, "yes", None):
            self.assertEqual(self.run_it(apply=apply), Retired(False, None))
        self.assertEqual(snapshot(self.base), before)

    def test_real_link_is_moved_whole_and_a_second_run_finds_none(self):
        self.real_link(self.target)
        raw = self.link.read_bytes()
        self.assertEqual(self.run_it(), Retired(True, self.archive / "JARVIS.lnk"))
        self.assertEqual((self.archive / "JARVIS.lnk").read_bytes(), raw)
        self.assertFalse(self.link.exists())
        self.assertEqual(self.run_it(), Refused("no_link"))

    def test_link_from_this_pc_in_other_letter_case_is_moved(self):
        self.link.write_bytes(link_bytes(self.target.upper(), items=pc_items(self.target.lower())))
        self.assertTrue(self.run_it().moved)

    def test_link_in_the_archive_is_never_replaced(self):
        self.real_link(self.target)
        self.archive.mkdir()
        (self.archive / "JARVIS.lnk").write_bytes(b"older")
        self.assertEqual(self.run_it(), Retired(True, self.archive / "JARVIS (2).lnk"))
        self.assertEqual((self.archive / "JARVIS.lnk").read_bytes(), b"older")


class CommandTests(_Case):
    def command(self, *more: str) -> tuple[int, str]:
        args = ["--desktop", str(self.desktop), "--old-app", str(self.app), "--archive", str(self.archive)]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = mod.main([*args, *more])
        self.assertNotIn(str(self.base), out.getvalue())
        return code, out.getvalue().strip()

    def test_command_tries_first_and_moves_only_with_apply(self):
        self.real_link(self.target)
        self.assertEqual(self.command(), (0, "eski link taşınacak (deneme, değişiklik yok)"))
        self.assertTrue(self.link.exists())
        self.assertEqual(self.command("--apply"), (0, "eski link arşive taşındı"))
        self.assertFalse(self.link.exists())
        self.assertEqual(self.command("--apply"), (0, "eski JARVIS linki masaüstünde yok"))

    def test_command_says_why_a_link_was_kept(self):
        self.link.write_bytes(b"x")
        self.assertEqual(self.command("--apply"), (1, "link okunamadı, yerinde kaldı"))
        self.archive = self.desktop
        self.assertEqual(self.command("--apply"), (1, "klasör yolu uygun değil, hiçbir şey değişmedi"))

    def test_command_needs_all_three_folders(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as left:
            mod.main(["--desktop", str(self.desktop)])
        self.assertEqual(left.exception.code, 2)

    def test_command_on_a_console_without_turkish_letters_still_speaks(self):
        raw = io.BytesIO()
        with mock.patch.object(sys, "stdout", io.TextIOWrapper(raw, encoding="ascii", write_through=True)):
            code = mod.main(["--desktop", "x", "--old-app", "x", "--archive", "x"])
            self.assertEqual((code, raw.getvalue().split()[0]), (1, b"klas?r"))


if __name__ == "__main__":
    unittest.main()
