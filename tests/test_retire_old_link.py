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
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PySide6.QtCore import QDir, QFile

from scripts import retire_old_link as mod
from scripts.retire_old_link import Refused, Retired, retire

PC = bytes.fromhex("e04fd020ea3a6910a2d808002b30309d")
USER = bytes.fromhex("471a0359723fa74489c55595fe6b30ee")
LINK_CLASS = bytes.fromhex("0114020000000000c000000000000046")
DELEGATE = bytes.fromhex("741a595e96dfd3488d671733bcee28bac5cdfadf9f6756418947c5c76bc0b67f")
DOCUMENTS = uuid.UUID("FDD39AD0-238F-46AF-ADB4-6C85480369C7").bytes_le
USERS_FILES = uuid.UUID("F3CE0F7C-4901-4ACC-8648-D5D44B04EF8F").bytes_le


def item(body: bytes) -> bytes:
    return struct.pack("<H", len(body) + 2) + body


def named(name: str, signature: int = 0xBEEF0004) -> bytes:
    """One file or folder item: its type and short name, the block with the long name, the block's offset."""
    kind = b"2" if name.lower().endswith(".exe") else b"1"
    return item(kind + bytes(11) + b"A\0" + name_block(name, 16, signature))


def unended(kind: bytes, text: str, at: int, end: bytes = b"") -> bytes:
    """``named`` with a block at ``at`` whose text has only ``end`` for its NUL; the offset comes next."""
    return item(kind + bytes(11) + b"A" * (at - 15) + b"\0" + name_block(text, at, end=end))


def name_block(name: str, at: int, signature: int = 0xBEEF0004, end: bytes = b"\0\0") -> bytes:
    text = name.encode("utf-16-le") + end
    return (struct.pack("<HHIIIH", 48 + len(text), 9, signature, 0, 0, 46) + bytes(28) + text
            + struct.pack("<H", at))


def first_user_item(name: str, at: int = 66, end: bytes = b"\0\0") -> bytes:
    """The item below the user's folder: Windows puts a folder item into one of another kind."""
    short = b"ABCDEF~".ljust(at - 59, b"A") + b"\0"
    inner = struct.pack("<H", 14 + len(short)) + b"1" + bytes(9) + b"\x10\0" + short
    head = b"t\0" + struct.pack("<H", len(inner) + 6) + b"CFSF" + inner + bytes(2) + DELEGATE
    return item(head + name_block(name, len(head) + 2, end=end))


def pc_items(target: str, signature: int = 0xBEEF0004) -> list[bytes]:
    drive, *names = target.split("\\")
    return [item(b"\x1f\x50" + PC), item(b"\x2f" + drive.encode() + b"\\" + bytes(19)),
            *(named(name, signature) for name in names)]


def user_items(target: str) -> list[bytes]:
    first, *names = target.split("\\")[3:]
    return [item(b"\x1f\x49" + USER), first_user_item(first), *(named(name) for name in names)]


def link_bytes(target: str, *, items: list[bytes] | None = None, size: int = 76, flags: int = 0x3,
               kind: bytes = LINK_CLASS, where: int = 1, suffix: bytes = b"") -> bytes:
    """A small link; every argument besides ``target`` makes one field odd and keeps the rest valid."""
    ids = b"".join(pc_items(target) if items is None else items) + b"\0\0"
    path = target.encode("cp1254") + b"\0"
    info = struct.pack("<6I", 28, where, 0, 28, 0, 28 + len(path)) + path + suffix + b"\0"
    head = struct.pack("<I16sI", size, kind, flags).ljust(size, b"\0")
    return head + struct.pack("<H", len(ids)) + ids + struct.pack("<I", len(info) + 4) + info


def item_places(raw: bytes) -> list[int]:
    """Where each shell item of a link starts."""
    places, at = [], 78
    while size := struct.unpack_from("<H", raw, at)[0]:
        places.append(at)
        at += size
    return places


def folder_blocks(special: int, known: bytes) -> bytes:
    """The two last blocks of a link whose items start at a folder with a root item of 20 bytes."""
    return struct.pack("<IIiI", 16, 0xA0000005, special, 20) + struct.pack("<II16sI", 28, 0xA000000B, known, 20)


def exchange_first_items(raw: bytes, first: list[bytes], keep: int, blocks: bytes = b"") -> bytes:
    """A link of Windows with other items before its last ``keep`` ones, and ``blocks`` for its own two."""
    (length,) = struct.unpack_from("<H", raw, 76)
    ids = b"".join(first) + raw[item_places(raw)[-keep]:78 + length]
    rest = raw[78 + length:]
    for sign in (0xA0000005, 0xA000000B):
        at = rest.find(struct.pack("<I", sign)) - 4
        if at >= 0:
            rest = rest[:at] + rest[at + struct.unpack_from("<I", rest, at)[0]:]
    return raw[:76] + struct.pack("<H", len(ids)) + ids + rest[:-4] + blocks + rest[-4:]


def patch(raw: bytes, at: int, new: bytes) -> bytes:
    return raw[:at] + new + raw[at + len(new):]


def temp_below_the_user() -> str:
    """TEMP, or the user's own temp folder if TEMP is elsewhere: a link from the user's folder needs one."""
    temp, user = (Path(os.path.realpath(path)) for path in (tempfile.gettempdir(), QDir.homePath()))
    if not temp.is_relative_to(user):
        temp = user / "AppData" / "Local" / "Temp"
        temp.mkdir(exist_ok=True)
    return str(temp)


def snapshot(folder: Path) -> dict[str, tuple[int, bytes]]:
    return {str(path): (path.lstat().st_mtime_ns, path.read_bytes() if path.is_file() else b"")
            for path in folder.rglob("*")}


class _Case(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory(dir=temp_below_the_user())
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

    def user_link(self) -> bytes:
        """A link whose items start at the user's folder; if Windows starts elsewhere, its first items change."""
        self.real_link(self.target)
        raw = self.link.read_bytes()
        if raw[80:98] == b"\x1f\x49" + USER:
            return raw
        raw = exchange_first_items(raw, user_items(self.target)[:2], len(self.target.split("\\")) - 4,
                                   folder_blocks(-1, USERS_FILES))
        self.link.write_bytes(raw)
        return raw

    def this_pc_link(self) -> bytes:
        """A link to the old app whose root and drive items Windows made."""
        self.real_link(Path(os.environ["SystemRoot"]) / "notepad.exe")
        raw = self.link.read_bytes()
        self.assertEqual(raw[80:98], b"\x1f\x50" + PC)
        root, drive, folder = item_places(raw)[:3]
        return link_bytes(self.target, items=[raw[root:drive], raw[drive:folder], *pc_items(self.target)[2:]])

    def windows_target(self) -> str:
        return os.path.normcase(QFile.symLinkTarget(str(self.link)))

    def assert_only_the_real_one_is_taken(self, good: bytes, cases: dict[str, bytes],
                                          same: tuple[str, ...] = ()) -> None:
        """``good`` opens the old app; each case but ``same`` opens something else or nothing in Windows."""
        self.link.write_bytes(good)
        self.assertEqual(self.windows_target(), os.path.normcase(self.target))
        self.assertEqual(self.run_it(apply=False), Retired(False, None))
        for name, raw in cases.items():
            with self.subTest(name):
                self.assertNotEqual(raw, good)
                self.link.write_bytes(raw)
                self.assertEqual(self.windows_target() == os.path.normcase(self.target), name in same)
                self.assert_kept("unreadable_link")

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

    def test_neg_link_in_other_letter_case_needs_the_same_file(self):
        """A case-sensitive folder can hold two installs, "JARVIS" and "jarvis"; samefile stands for it."""
        other = self.target.replace(r"\JARVIS\current", r"\jarvis\current")
        self.assertNotEqual(other, self.target)
        cases = {  # the path record, the shell items, the typed folder
            "both records": (other, pc_items(other), self.app),
            "path record only": (other, pc_items(self.target), self.app),
            "shell items only": (self.target, pc_items(other), self.app),
            "file name in the items": (self.target, pc_items(self.target[:-3] + "EXE"), self.app),
            "typed folder": (self.target, pc_items(self.target), str(self.app).lower()),
        }
        for name, (path, items, app) in cases.items():
            self.link.write_bytes(link_bytes(path, items=items))
            for answer, reason in ((False, "other_target"), (PermissionError(), "unreadable_link"),
                                   (FileNotFoundError(), "unreadable_link"), (ValueError(), "unreadable_link")):
                with self.subTest(name, answer=answer), mock.patch.object(
                        mod.os.path, "samefile", side_effect=[answer]) as asked:
                    self.assert_kept(reason, old_app=app)
                    asked.assert_called_once()
            with self.subTest(name, answer=True):
                self.assertEqual(self.run_it(old_app=app, apply=False), Retired(False, None))

    def test_neg_user_folder_link_in_other_letter_case_needs_the_same_file(self):
        self.user_link()
        for app in (str(self.app).upper(), str(self.app).lower()):
            with self.subTest(app=app[-6:]):
                with mock.patch.object(mod.os.path, "samefile", return_value=False):
                    self.assert_kept("other_target", old_app=app)
                self.assertEqual(self.run_it(old_app=app, apply=False), Retired(False, None))
        target = r"C:\Users\nobody\Apps\JARVIS\current\JARVIS.exe"
        for spelled in (target.replace("Apps", "apps"), target.replace("current", "Current")):
            self.link.write_bytes(link_bytes(target, items=user_items(spelled)))
            with mock.patch.object(mod.os.path, "samefile", return_value=False) as asked:
                self.assert_kept("other_target", old_app=r"C:\Users\nobody\Apps\JARVIS")
            asked.assert_called_once_with(spelled, target)

    def test_neg_same_file_under_another_name_is_kept(self):
        twin = self.release / "twin.exe"
        os.link(self.release / "JARVIS.exe", twin)
        for other in (self.app / "current" / "twin.exe", self.release / "JARVIS.exe"):
            self.assertTrue(os.path.samefile(other, self.target))
            self.link.write_bytes(link_bytes(str(other)))
            self.assert_kept("other_target")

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
            "path without a folder": link_bytes("JARVIS.exe", items=user_items(self.target)),
            "not ascii": link_bytes(self.target.replace("JARVIS.exe", "JARVİS.exe")),
        }
        for name, raw in cases.items():
            with self.subTest(name):
                self.link.write_bytes(raw)
                self.assert_kept("unreadable_link")

    def test_neg_real_link_with_an_installer_id_is_kept(self):
        good = self.user_link()
        flags = struct.unpack_from("<I", good, 20)[0] | 0x1000
        block = struct.pack("<II", 0x314, 0xA0000006).ljust(0x314, b"\0")
        self.assertEqual(good[-4:], bytes(4))
        self.assert_only_the_real_one_is_taken(good, {
            "installer id": patch(good, 20, struct.pack("<I", flags))[:-4] + block + bytes(4)})

    def test_neg_real_link_with_another_item_type_is_kept(self):
        good = self.user_link()
        root, first, *folders, file = item_places(good)
        cases = {"root": patch(good, root + 2, b"\0"), "first": patch(good, first + 2, b"1"),
                 "inside first": patch(good, first + 12, b"\0"), "file": patch(good, file + 2, b"\0"),
                 "file as folder": patch(good, file + 2, b"1")}
        for number, place in enumerate(folders):
            cases[f"folder {number}"] = patch(good, place + 2, b"\0")
        self.assert_only_the_real_one_is_taken(good, cases, same=("file as folder",))

    def test_neg_this_pc_link_with_another_root_or_drive_item_is_kept(self):
        good = self.this_pc_link()
        root, drive, folder = item_places(good)[:3]
        length = struct.unpack_from("<H", good, 76)[0] - (folder - drive - 7)
        short = good[:drive] + item(good[drive + 2:drive + 7]) + good[folder:]
        self.assert_only_the_real_one_is_taken(good, {
            "drive item cut short": patch(short, 76, struct.pack("<H", length)),
            "root type": patch(good, root + 2, b"\0"), "drive type": patch(good, drive + 2, b"\0"),
            "drive goes on": patch(good, drive + 6, b"x")})

    def test_neg_real_link_with_an_odd_first_item_is_kept(self):
        good = self.user_link()
        first = item_places(good)[1]
        outer = struct.unpack_from("<H", good, first + 4)[0]
        after = first + 4 + outer
        self.assert_only_the_real_one_is_taken(good, {
            "outer size": patch(good, first + 4, struct.pack("<H", outer + 1)),
            "sign": patch(good, first + 6, b"X"),
            "inner size": patch(good, first + 10, b"\0"),
            "short name without end": patch(good, after - 1, b"x"),
            "first class id": patch(good, after + 2, b"\0"), "second class id": patch(good, after + 18, b"\0")})

    def test_neg_link_whose_long_name_windows_does_not_read_is_kept(self):
        good = self.this_pc_link()
        file = item_places(good)[-1]  # its short name is "A", so Windows shows when it uses that one
        block = file + 16
        self.assert_only_the_real_one_is_taken(good, {
            "size": patch(good, block, b"\0\0"), "version": patch(good, block + 2, b"\0"),
            "zero field": patch(good, block + 18, b"\1"), "second text": patch(good, block + 36, b"\1")})

    def test_neg_link_whose_long_name_ends_only_in_the_offset_after_it_is_kept(self):
        """The two bytes after the text are the block's offset: neither a letter nor the NUL of the name."""
        good = self.this_pc_link()
        places = item_places(good)
        items = [good[at:at + struct.unpack_from("<H", good, at)[0]] for at in places]
        files = {"file, last letter": unended(b"2", "JARVIS.ex", ord("e")),
                 "file, no NUL": unended(b"2", "JARVIS.exe", 0x100),
                 "file, half a NUL": unended(b"2", "JARVIS.exe", 0x100, b"\0")}
        folders = {"folder, last letter": unended(b"1", "curren", ord("t")),
                   "folder, no NUL": unended(b"1", "current", 0x100),
                   "folder, half a NUL": unended(b"1", "current", 0x100, b"\0")}
        self.assert_only_the_real_one_is_taken(good, {
            **{name: link_bytes(self.target, items=[*items[:-1], file]) for name, file in files.items()},
            **{name: link_bytes(self.target, items=[*items[:-2], folder, items[-1]])
               for name, folder in folders.items()}}, same=("file, half a NUL", "folder, half a NUL"))

    def test_neg_user_folder_link_whose_first_name_ends_only_in_the_offset_after_it_is_kept(self):
        app = r"C:\Users\nobody\Apps\JARVIS"
        target = app + r"\current\JARVIS.exe"
        root, _first, *others = user_items(target)
        for text, end, at, expected in (("Apps", b"\0\0", 66, Retired(False, None)),
                                        ("App", b"", ord("s"), Refused("unreadable_link")),
                                        ("Apps", b"", 0x100, Refused("unreadable_link")),
                                        ("Apps", b"\0", 0x100, Refused("unreadable_link"))):
            with self.subTest(text=text, end=end):
                self.link.write_bytes(link_bytes(target, items=[root, first_user_item(text, at, end), *others]))
                self.assertEqual(self.run_it(old_app=app, apply=False), expected)

    def test_neg_real_link_sent_to_another_folder_by_its_last_blocks_is_kept(self):
        good = self.user_link()
        special, known = (good.index(struct.pack("<I", sign)) - 4 for sign in (0xA0000005, 0xA000000B))
        without_known = good[:known] + good[known + 28:]
        self.assertLess(special, known)
        self.assert_only_the_real_one_is_taken(good, {
            "known": patch(good, known + 8, DOCUMENTS),
            "special": patch(without_known, special + 8, struct.pack("<I", 5))})
        self.assert_only_the_real_one_is_taken(without_known, {})
        good = self.this_pc_link()
        self.assert_only_the_real_one_is_taken(good, {
            "special": good + struct.pack("<5I", 16, 0xA0000005, 5, 45, 0),
            "known": good + struct.pack("<II", 28, 0xA000000B) + DOCUMENTS + struct.pack("<II", 45, 0),
        }, same=("special", "known"))

    def test_neg_user_folder_link_is_tested_whatever_root_windows_wrote(self):
        """Every test of ``user_link`` runs for a real link that starts elsewhere, too; none is skipped."""
        self.real_link(self.target)
        raw, real_link = self.link.read_bytes(), self.real_link
        first, keep = pc_items(self.target)[:5], len(self.target.split("\\")) - 4
        others = {"this PC": exchange_first_items(raw, first, keep),
                  "documents": exchange_first_items(raw, [item(b"\x1f\x50" + DOCUMENTS), first[-1]], keep,
                                                    folder_blocks(5, DOCUMENTS))}
        tests = (self.test_neg_user_folder_link_in_other_letter_case_needs_the_same_file,
                 self.test_neg_real_link_with_an_installer_id_is_kept,
                 self.test_neg_real_link_with_another_item_type_is_kept,
                 self.test_neg_real_link_with_an_odd_first_item_is_kept,
                 self.test_neg_real_link_sent_to_another_folder_by_its_last_blocks_is_kept)
        for name, other in others.items():
            def windows_starts_elsewhere(target, other=other):
                if target == self.target:
                    self.link.write_bytes(other)
                else:
                    real_link(target)
            with mock.patch.object(self, "real_link", windows_starts_elsewhere):
                self.assertNotEqual(other[80:98], b"\x1f\x49" + USER)
                for test in tests:
                    with self.subTest(name, test=test.__name__):
                        try:
                            test()
                        except unittest.SkipTest as skip:
                            self.fail(f"skipped: {skip}")

    def test_neg_test_folder_is_below_the_user_wherever_temp_is(self):
        user = os.path.realpath(QDir.homePath())
        for temp in (os.environ["SystemRoot"], user, tempfile.gettempdir()):
            with self.subTest(temp), mock.patch.object(tempfile, "gettempdir", return_value=temp):
                self.assertTrue(Path(temp_below_the_user()).is_relative_to(user))

    def test_neg_path_that_is_too_long_for_windows_is_refused(self):
        self.real_link(self.target)
        for length in (32_760, 40_000):
            self.assert_kept("unreadable_link", desktop="C:\\" + "a" * length)
        self.assert_kept("not_moved", archive="C:\\" + "a" * 32_766)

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

    def test_command_with_a_path_that_is_too_long_for_windows_says_it(self):
        self.real_link(self.target)
        self.archive = "C:\\" + "a" * 40_000
        self.assertEqual(self.command("--apply"), (1, "link taşınamadı, yerinde kaldı"))
        self.desktop = self.archive
        self.archive = self.base / "archive"
        self.assertEqual(self.command("--apply"), (1, "link okunamadı, yerinde kaldı"))
        self.assertTrue(self.link.exists())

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
