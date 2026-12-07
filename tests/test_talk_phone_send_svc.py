"""PHONESENDSVC1: one PC attachment to the phone, at most once (K39)."""

import contextlib
import io
import tempfile
import threading
import unittest
from pathlib import Path

from jarvis import talk_attach_index, talk_tg_wire, telegram_client

NOW = 1_800_000_000.0
TOKEN = "123456:SECRET-TOKEN-VALUE"


class Log:
    def __init__(self):
        self.rows, self.lock = [], threading.Lock()

    def append(self, key, record):
        with self.lock:
            self.rows.append({**record, "key": key})
        return "ok"

    def read(self):
        return list(self.rows)


class Client:
    def __init__(self, answer=None):
        self.calls, self.answer, self.lock = [], answer, threading.Lock()

    def upload(self, method, chat_id, path, display_name):
        with self.lock:
            self.calls.append((method, chat_id, display_name))
        return telegram_client.Ok(None) if self.answer is None else self.answer


def world(case, answer=None):
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    store = root / "data" / "talk_attachments"
    store.mkdir(parents=True)
    index = talk_attach_index.AttachIndex(store, store / "index.jsonl", lambda: NOW)
    tg = {"client": Client(answer), "tg_inbox": None, "delivery_log": Log(), "chat_id": 4242,
          "redact": lambda text: text.replace("gizli", "[x]")}
    return root, index, tg


def add(index, name="gizli rapor.txt", data=b"hello", bind=True):
    got = index.add(data, name, "local", "local")
    if type(got) is tuple:
        got = got[0]
    aid = got if type(got) is str else getattr(got, "attachment_id", None)
    if bind:
        index.bind("local", "in:pc:e1")
    return aid


class PhoneSendTests(unittest.TestCase):
    def sender(self, answer=None):
        root, index, tg = world(self, answer)
        return talk_tg_wire.phone_wiring(index, tg, lambda: NOW, root), index, tg

    def test_wiring_off_without_client(self):
        root, index, tg = world(self)
        self.assertEqual(talk_tg_wire.phone_wiring(index, None, lambda: NOW, root), {})
        self.assertEqual(talk_tg_wire.phone_wiring(index, {**tg, "client": None}, lambda: NOW, root), {})
        self.assertTrue(talk_tg_wire.phone_wiring(index, tg, lambda: NOW, root)["phone_ready"]())

    def test_sends_once_document_and_no_text(self):
        wired, index, tg = self.sender()
        aid = add(index)
        run = wired["phone"](aid)
        self.assertTrue(callable(run), run)
        self.assertEqual(index.get(aid).phone, "sending")
        self.assertEqual(run(), "ok")
        self.assertEqual(index.get(aid).phone, "sent")
        self.assertEqual(len(tg["client"].calls), 1)
        method, chat, name = tg["client"].calls[0]
        self.assertEqual((method, chat), ("sendDocument", 4242))
        self.assertNotIn("gizli", name)
        self.assertEqual(len([r for r in tg["delivery_log"].rows if r.get("kind") == "attempt"]), 1)
        self.assertEqual(getattr(wired["phone"](aid), "reason", None), "already")

    def test_unknown_and_draft_refused(self):
        wired, index, tg = self.sender()
        self.assertEqual(wired["phone"]("0" * 32).reason, "not_found")
        aid = add(index, bind=False)
        self.assertEqual(wired["phone"](aid).reason, "not_sent")
        self.assertEqual(tg["client"].calls, [])

    def test_race_one_upload(self):
        wired, index, tg = self.sender()
        aid = add(index)
        gate, got = threading.Barrier(2), []

        def go():
            gate.wait()
            got.append(wired["phone"](aid))
        threads = [threading.Thread(target=go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        runs = [g for g in got if callable(g)]
        self.assertEqual(len(runs), 1)
        runs[0]()
        self.assertEqual(len(tg["client"].calls), 1)

    def test_failure_marks_failed_no_retry(self):
        wired, index, tg = self.sender(answer="boom")
        aid = add(index)
        self.assertEqual(wired["phone"](aid)().reason, "failed")
        self.assertEqual(index.get(aid).phone, "failed")
        self.assertEqual(len(tg["client"].calls), 1)
        self.assertEqual(len([r for r in tg["delivery_log"].rows if r.get("kind") == "attempt"]), 1)

    def test_restart_while_sending_is_failed(self):
        root, index, tg = world(self)
        wired = talk_tg_wire.phone_wiring(index, tg, lambda: NOW, root)
        aid = add(index)
        self.assertTrue(callable(wired["phone"](aid)))
        store = root / "data" / "talk_attachments"
        again = talk_attach_index.AttachIndex(store, store / "index.jsonl", lambda: NOW)
        talk_tg_wire.phone_wiring(again, tg, lambda: NOW, root)
        self.assertEqual(again.get(aid).phone, "failed")
        self.assertEqual(tg["client"].calls, [])

    def test_no_token_or_path_in_output(self):
        wired, index, tg = self.sender(answer="boom")
        tg["token"] = TOKEN
        aid = add(index)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            refused = wired["phone"](aid)()
        self.assertNotIn(TOKEN, out.getvalue() + repr(refused))
        self.assertNotIn(index.get(aid).rel_path, out.getvalue() + repr(refused))

    def test_odd_ids_never_raise(self):
        wired, index, tg = self.sender()
        for value in (None, "", "x" * 5000, "../etc/passwd", 7, b"\x00", "in:pc:e1"):
            self.assertFalse(callable(wired["phone"](value)))
        self.assertEqual(tg["client"].calls, [])


if __name__ == "__main__":
    unittest.main()
