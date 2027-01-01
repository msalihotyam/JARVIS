"""FILEATT1: the picked file's reader (shell.attach_file) and the shared upload step (shot_attach.send_blob).

TEMP files and a fake client only; no dialog, no network, no live DB."""
from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from unittest import mock

from jarvis.face import checked_open
from jarvis.face import shell, shot_attach
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each


class FakeClient:
    def __init__(self, blob="b1", sent=None):
        self.blob, self.sent_result, self.calls = blob, sent, []

    def upload(self, kind, name, data):
        self.calls.append(("upload", kind, name, len(data)))
        if isinstance(self.blob, Exception):
            raise self.blob
        return self.blob

    def send(self, command):
        self.calls.append(("send", command))
        return self.sent_result


class FileAttachReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fileatt1-"))
        self.root, self.home = self.tmp / "repo", self.tmp / "home"
        for d in (self.root / "data", self.home / ".jarvis", self.tmp / "docs"):
            d.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def put(self, name, data=b"merhaba", where="docs"):
        path = self.tmp / where / name
        path.write_bytes(data)
        return str(path)

    def attach(self, path, client=None):
        return shell.attach_file(path, client or FakeClient(), root=self.root, home=self.home)

    def test_a_plain_file_is_uploaded_and_attached_once(self):
        client = FakeClient()
        self.assertEqual("eklendi", self.attach(self.put("notlar.md"), client))
        self.assertEqual([("upload", "file", "notlar.md", 7), ("send", {"name": "attach_blob", "blob_id": "b1"})],
                         client.calls)

    def test_bad_paths_are_refused_before_any_read(self):
        good = self.put("a.txt")
        for bad in ("", None, 5, "a.txt", "C:a.txt", "\\\\server\\share\\a.txt", "//server/share/a.txt",
                    "\\??\\C:\\a.txt", good + ":stream", good + "\x00", str(self.tmp / "docs" / "CON.txt")):
            with self.subTest(path=bad):
                client = FakeClient()
                self.assertEqual("file_bad_path", self.attach(bad, client))
                self.assertEqual([], client.calls)

    def test_protected_trees_and_wrong_things_are_refused(self):
        cases = {self.put("x.txt", where="repo"): "file_protected",
                 self.put("x.txt", where="repo/data"): "file_protected",
                 self.put("x.txt", where="home/.jarvis"): "file_protected",
                 self.put("x.exe"): "file_kind", self.put("x.db"): "file_kind",
                 str(self.tmp / "docs" / "missing.txt"): "file_not_a_file",
                 self.put("empty.txt", b""): "file_empty"}
        (self.tmp / "docs" / "dir.txt").mkdir()
        cases[str(self.tmp / "docs" / "dir.txt")] = "file_not_a_file"
        for path, want in cases.items():
            with self.subTest(path=path):
                client = FakeClient()
                self.assertEqual(want, self.attach(path, client))
                self.assertEqual([], client.calls)

    def test_a_link_as_the_last_component_is_never_followed(self):
        target = self.put("real.txt")
        link = self.tmp / "docs" / "link.txt"
        try:
            os.symlink(target, link)
        except OSError:
            self.skipTest("no symlink privilege")
        self.assertEqual("file_bad_path", self.attach(str(link)))

    def test_too_big_by_size_and_grown_after_the_size_check(self):
        big = self.put("big.pdf", b"")
        os.truncate(big, shell.FILE_LIMIT + 1)          # sparse: nothing written
        self.assertEqual("file_too_big", self.attach(big))
        small = self.put("grows.txt", b"0123456789")
        with mock.patch.object(shell, "FILE_LIMIT", 9), mock.patch.object(Path, "lstat") as lstat:
            lstat.return_value = os.lstat(small)._replace(st_size=4) if hasattr(os.lstat(small), "_replace") \
                else mock.Mock(st_mode=0o100644, st_size=4, st_file_attributes=0, st_nlink=1)
            self.assertEqual("file_too_big", self.attach(small))

    def test_a_hard_linked_file_is_refused(self):
        # FILEATT1FIX: a second name may point into a protected tree (repo/data, ~/.jarvis)
        secret = self.put("jarvis.txt", where="repo/data")
        link = self.tmp / "docs" / "innocent.txt"
        try:
            os.link(secret, link)
        except OSError:
            self.skipTest("no hard link on this volume")
        client = FakeClient()
        self.assertEqual("file_linked", self.attach(str(link), client))
        self.assertEqual([], client.calls)

    def test_a_link_count_above_one_is_refused_without_a_real_link(self):
        path = self.put("a.txt")
        st = mock.Mock(st_mode=0o100644, st_size=7, st_file_attributes=0, st_nlink=2)
        client = FakeClient()
        with mock.patch.object(Path, "lstat", return_value=st):
            self.assertEqual("file_linked", self.attach(path, client))
        self.assertEqual([], client.calls)

    def test_hostile_corpus_is_refused_with_a_file_reason_and_never_read(self):
        def check(value):
            for path in (value, str(self.tmp / "docs") + "\\" + str(value) + ".txt"):
                client = FakeClient()
                got = self.attach(path, client)
                self.assertIsInstance(got, str)
                self.assertTrue(got.startswith("file_"), got)
                self.assertEqual([], client.calls)
        each(self, HOSTILE_PATH_PARTS + HOSTILE_TEXT + HOSTILE_NUMBERS + HOSTILE_JSON, check)

    def test_upload_and_send_refusals_pass_through(self):
        path = self.put("a.csv")
        cases = {"unavailable": FakeClient(blob=RuntimeError("down")), "upload_failed": FakeClient(blob=""),
                 "quota": FakeClient(blob=shot_attach.Refused("quota")),
                 "draft_full": FakeClient(sent=shot_attach.Refused("draft_full")), "not_available": object()}
        for want, client in cases.items():
            with self.subTest(want=want):
                self.assertEqual(want, self.attach(path, client))

    def swap_at_open(self, path, data):
        """Another file of the same size takes the path between the check and the open."""
        other, real = self.tmp / "other", checked_open._open
        other.write_bytes(data)

        def late(text):
            if Path(text) == path and other.exists():
                os.replace(other, path)
            return real(text)
        return mock.patch.object(checked_open, "_open", late)

    def test_file_swapped_after_check_refused(self):
        path, client = Path(self.put("a.txt", b"secilen")).resolve(), FakeClient()
        with self.swap_at_open(path, b"baskasi"):
            self.assertEqual("file_read_failed", self.attach(str(path), client))
        self.assertEqual(b"baskasi", path.read_bytes())         # the swap did happen
        self.assertEqual([], client.calls)

    @unittest.skipUnless(os.name == "nt", "a junction exists on Windows only")
    def test_folder_swapped_for_a_junction_after_the_pick_is_refused(self):
        import _winapi
        real = shell._pick
        for number, (secret, linked) in enumerate((("repo/data", "in"), ("home/.jarvis", "in"), ("repo", "."),
                                                   ("away", "in"))):
            top = self.tmp / "docs" / f"top{number}"
            (top / "in").mkdir(parents=True)
            (top / "in" / "a.txt").write_bytes(b"secilen")
            goal = top / "away" if secret == "away" else self.tmp / secret      # away: even the picked file's own folder
            away, swapped = top.with_name(f"old{number}") if linked == "." else top / "away", top / linked
            if secret != "away":
                hidden = goal / "in" if linked == "." else goal
                hidden.mkdir(exist_ok=True)
                (hidden / "a.txt").write_bytes(b"PROTECTED")

            def late(*args, goal=goal, away=away, swapped=swapped):
                target = real(*args)
                swapped.rename(away)
                _winapi.CreateJunction(str(goal), str(swapped))
                return target
            client = FakeClient()
            with self.subTest(secret=secret, linked=linked), mock.patch.object(shell, "_pick", late), \
                    mock.patch.object(checked_open, "_open", wraps=checked_open._open) as opened:
                self.assertEqual("file_read_failed", self.attach(str(top / "in" / "a.txt"), client))
                self.assertEqual([], client.calls)
                opened.assert_not_called()
                self.assertTrue(away.is_dir() and swapped.is_junction())        # the swap did happen

    @unittest.skipUnless(os.name == "nt", "a junction exists on Windows only")
    def test_a_file_picked_through_a_local_junction_is_still_attached(self):
        import _winapi
        self.put("a.txt")
        _winapi.CreateJunction(str(self.tmp / "docs"), str(self.tmp / "way"))
        self.assertEqual("eklendi", self.attach(str(self.tmp / "way" / "a.txt")))

    def test_card_swapped_after_check_refused(self):
        store = shell.FileStore(self.tmp.resolve() / "ring.json")
        card = store.path.with_name("card.json")
        store.save_card({"slot": "right", "panel": "full"})
        self.assertNotEqual(shell._card(None), store.load_card())
        with self.swap_at_open(card, card.read_bytes()):
            self.assertEqual(shell._card(None), store.load_card())
        self.assertFalse((self.tmp / "other").exists())         # the swap did happen
        self.assertNotEqual(shell._card(None), store.load_card())

    def test_remote_drive_is_refused_before_any_probe(self):
        client, boom = FakeClient(), mock.Mock(side_effect=AssertionError)
        store = shell.FileStore(self.tmp / "ring.json")
        store.path = PureWindowsPath("Z:\\s\\ring.json")       # a drive path on every system
        with mock.patch.object(checked_open, "_drive_type", return_value=4) as drive, \
                mock.patch.multiple(Path, lstat=boom, is_symlink=boom, resolve=boom, open=boom), \
                mock.patch.object(checked_open.os, "lstat", boom), mock.patch.object(checked_open, "_open", boom):
            self.assertEqual("file_bad_path", self.attach("Z:\\docs\\a.txt", client))
            self.assertEqual("export_bad_path", shell.export_file("Z:\\a.md", "x", root=self.root, home=self.home))
            self.assertEqual(shell._card(None), store.load_card())
        self.assertEqual([], client.calls)
        boom.assert_not_called()
        self.assertEqual([mock.call("Z:\\")] * drive.call_count, drive.call_args_list)
        self.assertGreaterEqual(drive.call_count, 3)            # each of the three asked the drive

    def test_an_empty_file_that_cannot_be_opened_is_still_empty(self):
        with mock.patch.object(checked_open, "_open", side_effect=PermissionError):
            self.assertEqual("file_empty", self.attach(self.put("empty.txt", b"")))
            self.assertEqual("file_read_failed", self.attach(self.put("full.txt")))

    def test_a_card_store_on_a_relative_path_reads_back_what_it_saved(self):
        with contextlib.chdir(self.tmp):
            store = shell.FileStore("state/ring.json")
            store.save_card({"slot": "right", "panel": "full"})
            saved = store.load_card()
        self.assertNotEqual(shell._card(None), saved)
        self.assertEqual(saved, store.load_card())              # the folder is fixed when the store is made
        self.assertTrue((self.tmp / "state" / "card.json").is_file())

    def test_it_never_raises(self):
        with mock.patch.object(shell, "_pick", side_effect=RuntimeError):
            self.assertEqual("internal", self.attach(self.put("a.txt")))


class SendBlobTests(unittest.TestCase):
    def test_done_and_refusals(self):
        self.assertEqual(shot_attach.Done(), shot_attach.send_blob(FakeClient(), "a.txt", b"x"))
        self.assertEqual(shot_attach.Refused("not_available"), shot_attach.send_blob(None, "a.txt", b"x"))
        self.assertEqual(shot_attach.Refused("upload_failed"), shot_attach.send_blob(FakeClient(blob=7), "a", b"x"))

        class SendRaises(FakeClient):
            def send(self, command):
                raise OSError

        self.assertEqual(shot_attach.Refused("unavailable"), shot_attach.send_blob(SendRaises(), "a", b"x"))


if __name__ == "__main__":
    unittest.main()
