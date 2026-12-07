"""ATTINTAKE1R: attach_blob / detach / send_text binding per device, local (in-process) and remote."""

import os
import tempfile
import threading
import unittest
from pathlib import Path

import jarvis.face.file_blobs as file_blobs
import jarvis.face.local_service as local_service
import jarvis.face.net_server as net_server
import jarvis.talk_attach_index as talk_attach_index
from jarvis.face.port import LOCAL_DEVICE, Refusal

REMOTE = "0123456789abcdef"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
EXE = b"MZ" + b"\0" * 64


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.files = file_blobs.FileBlobs()
        self.index = self._index()
        self.svc = self._service(self.index)

    def tearDown(self):
        try:
            self.svc.stop(0.5)
        except Exception:
            pass
        self._tmp.cleanup()

    def _index(self):
        return talk_attach_index.AttachIndex(self.store, self.root / "attachments.jsonl", lambda: 1_700_000_000.0)

    def _service(self, index):
        return local_service.LocalService.default(self.root, object(), files=self.files, attachments=index)

    def attach(self, device, name="a.png", data=PNG):
        blob, reason = self.files.put(device, name, data)
        self.assertEqual(reason, "")
        cmd = {"name": "attach_blob", "blob_id": blob}
        got = self.svc.send(cmd) if device == LOCAL_DEVICE else self.svc.send(cmd, device=device)
        return blob, got

    def chips(self, device):
        return self.svc.view(device).draft_chips

    def refused(self, got, word):
        self.assertIs(type(got), Refusal)
        self.assertIn(word, repr(got))


class AttachIntakeTest(_Base):
    def test_local_attach_only_local_view_gains_chip(self):
        blob, got = self.attach(LOCAL_DEVICE)
        self.assertIsNot(type(got), Refusal)
        (chip,) = self.chips(LOCAL_DEVICE)
        self.assertEqual((chip.name, chip.size, chip.kind, chip.origin), ("a.png", len(PNG), "png", "pc"))
        self.assertTrue(chip.attachment_id.startswith("att_"))
        self.assertEqual(self.chips(REMOTE), ())
        self.assertIsNone(self.files.take(blob, LOCAL_DEVICE))  # used up
        self.assertEqual(self.index.pending(LOCAL_DEVICE)[0].origin, "local")

    def test_remote_attach_only_remote_view(self):
        _, got = self.attach(REMOTE)
        self.assertIsNot(type(got), Refusal)
        self.assertEqual(len(self.chips(REMOTE)), 1)
        self.assertEqual(self.chips(LOCAL_DEVICE), ())
        self.assertEqual(self.index.pending(REMOTE)[0].origin, "remote")

    def test_unknown_other_device_and_used_blob_refused(self):
        self.refused(self.svc.send({"name": "attach_blob", "blob_id": "a" * 32}), "unknown_blob")  # e.g. audio
        blob, _ = self.files.put(REMOTE, "a.png", PNG)
        self.refused(self.svc.send({"name": "attach_blob", "blob_id": blob}), "unknown_blob")
        self.assertIsNotNone(self.files.take(blob, REMOTE))  # another device's blob stays for its owner
        used, _ = self.attach(LOCAL_DEVICE)
        self.refused(self.svc.send({"name": "attach_blob", "blob_id": used}), "unknown_blob")
        self.assertEqual(len(self.index.pending(LOCAL_DEVICE)), 1)
        self.assertEqual(self.index.pending(REMOTE), ())

    def test_bad_blob_id_refused_like_port(self):
        for bad in ("", "A" * 32, "a" * 31, "../" * 11, None, 7):
            self.assertIs(type(self.svc.send({"name": "attach_blob", "blob_id": bad})), Refusal)

    def test_fifth_attach_too_many_blob_deleted(self):
        for i in range(4):
            self.assertIsNot(type(self.attach(LOCAL_DEVICE, f"a{i}.png", PNG + bytes([i]))[1]), Refusal)
        blob, got = self.attach(LOCAL_DEVICE, "e.png", PNG + b"e")
        self.refused(got, "too_many")
        self.assertIsNone(self.files.take(blob, LOCAL_DEVICE))

    def test_exe_named_png_refused_kind_blob_deleted(self):
        blob, got = self.attach(LOCAL_DEVICE, "x.png", EXE)
        self.refused(got, "kind")
        self.assertIsNone(self.files.take(blob, LOCAL_DEVICE))
        self.assertEqual(list(self.store.iterdir()), [])

    def test_screenshot_refused_use_blob(self):
        self.refused(self.svc.send({"name": "attach_screenshot"}), "use_blob")

    def test_detach_own_and_not_yours(self):
        self.attach(LOCAL_DEVICE)
        att = self.chips(LOCAL_DEVICE)[0].attachment_id
        self.refused(self.svc.send({"name": "detach", "attachment_id": att}, device=REMOTE), "not_yours")
        self.assertIsNot(type(self.svc.send({"name": "detach", "attachment_id": att})), Refusal)
        self.assertEqual(self.chips(LOCAL_DEVICE), ())

    def test_send_binds_only_own_chips(self):
        self.attach(LOCAL_DEVICE)
        self.attach(REMOTE)
        self.refused(self.svc.send({"name": "send_text", "text": ""}), "")
        self.assertEqual(len(self.index.pending(LOCAL_DEVICE)), 1)  # empty text: chips stay
        self.assertIsNot(type(self.svc.send({"name": "send_text", "text": "bak"})), Refusal)
        self.assertEqual(self.index.pending(LOCAL_DEVICE), ())
        self.assertEqual(len(self.index.pending(REMOTE)), 1)

    def test_restart_keeps_draft_chip(self):
        self.attach(REMOTE)
        self.svc.stop(0.5)
        self.svc = self._service(self._index())
        self.assertEqual(len(self.chips(REMOTE)), 1)

    def test_stored_path_never_shown(self):
        self.attach(LOCAL_DEVICE)
        _, refused = self.attach(LOCAL_DEVICE, "x.png", EXE)
        rel = self.index.pending(LOCAL_DEVICE)[0].rel_path
        for text in (repr(self.svc.view(LOCAL_DEVICE)), repr(self.svc.view()), repr(refused)):
            self.assertNotIn(rel, text)
            self.assertNotIn(str(self.store), text)

    def test_long_name_capped_120(self):
        self.attach(LOCAL_DEVICE, "n" * 300 + ".png")
        self.assertLessEqual(len(self.chips(LOCAL_DEVICE)[0].name), 120)

    def test_caps_remote_8mib_store_20mib(self):
        self.assertEqual(net_server.BLOB_LIMIT, 8 * 1024 * 1024)
        big = self.root / "big.png"
        big.write_bytes(PNG)
        os.truncate(big, file_blobs.MAX_BLOB_BYTES + 1)
        self.assertEqual(self.files.put(LOCAL_DEVICE, "big.png", big.read_bytes()), ("", "too_big"))


class AttachRaceTest(_Base):
    def test_two_windows_attach_at_once(self):
        out = {}

        def run(device):
            out[device] = self.attach(device, f"{device[:4]}.png", PNG + device.encode())[1]
        threads = [threading.Thread(target=run, args=(d,)) for d in (LOCAL_DEVICE, REMOTE)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertTrue(all(type(g) is not Refusal for g in out.values()), out)
        self.assertEqual([c.name for c in self.chips(LOCAL_DEVICE)], ["loca.png"])
        self.assertEqual([c.name for c in self.chips(REMOTE)], ["0123.png"])


if __name__ == "__main__":
    unittest.main()
