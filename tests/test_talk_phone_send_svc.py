"""PHONESENDSVC1: one PC attachment to the phone, at most once (K39)."""

import contextlib
import io
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from jarvis import talk_attach_index, talk_tg_wire, telegram_client
from jarvis.face import port, service_config, service_host, wire
from tests.test_face_net_server import Harness, req
from tests.test_face_service_host import Brain, _no_home_dictation, _no_tts, until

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


def add(index, name="gizli rapor.txt", data=b"hello", bind=True, origin="local"):
    got = index.add(data, name, origin, "local")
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

    def test_telegram_origin_refused_not_pc(self):
        wired, index, tg = self.sender()
        aid = add(index, origin="telegram")
        self.assertEqual(index.get(aid).entry_id, "in:pc:e1")
        self.assertEqual(getattr(wired["phone"](aid), "reason", None), "not_pc")
        self.assertEqual(tg["client"].calls, [])
        self.assertEqual(tg["delivery_log"].rows, [])
        self.assertEqual(index.get(aid).phone, "")

    def test_method_per_k39(self):
        cap, png = telegram_client.UPLOAD_CAPS["sendPhoto"], b"\x89PNG\r\n\x1a\n"
        cases = (("a.png", png + bytes(cap - len(png)), "sendPhoto"),  # exactly at the cap
                 ("b.jpg", b"\xff\xd8\xff" + bytes(8), "sendPhoto"),
                 ("c.webp", b"RIFF\0\0\0\0WEBP" + bytes(8), "sendPhoto"),
                 ("d.png", png + bytes(cap + 1 - len(png)), "sendDocument"),
                 ("e.txt", b"hello", "sendDocument"))
        for name, data, method in cases:
            with self.subTest(name):
                wired, index, tg = self.sender()
                aid = add(index, name, data)
                self.assertEqual(index.get(aid).bytes, len(data))
                self.assertEqual(wired["phone"](aid)(), "ok")
                self.assertEqual([c[0] for c in tg["client"].calls], [method])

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


class Gate(Client):
    """A client whose upload waits for release(), so "sending" can be seen in a view."""

    def __init__(self, answer=None):
        super().__init__(answer)
        self.entered, self.go = threading.Event(), threading.Event()

    def upload(self, *args):
        self.entered.set()
        self.go.wait(10)
        return super().upload(*args)


class TgInbox:
    def take(self, _limit):
        return []

    def close(self):
        pass


def _store():
    return NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
              save=lambda _key: None, save_address=lambda *_a: None)


def _serve(*_a, **_k):
    listening = threading.Event()
    listening.set()
    return NS(listening=listening, stop=lambda *_a: "stopped")


class PhoneHostTests(unittest.TestCase):
    """PHONESENDSVC1FIX: the host-built service (service_host.build, fake Telegram, no socket), driven from
    the local window (port.LOCAL_DEVICE) and from a paired remote device through the net_server Harness."""

    def host(self, k24=True, client=None, root=None, log=None):
        if root is None:
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            root = Path(tmp.name)
        self.client = client if client is not None else Client()
        self.log = log if log is not None else Log()
        ticks = iter(range(10 ** 9))
        tg = {"client": self.client, "tg_inbox": TgInbox(), "delivery_log": self.log, "chat_id": 4242,
              "redact": lambda text: str(text).replace(TOKEN, "<redacted>")}
        parts = {"store": _store, "brain": Brain, "clock": lambda: float(next(ticks)), "wall": lambda: NOW,
                 "serve": _serve, "server_options": {}, "dictation": _no_home_dictation, "tts": _no_tts,
                 "telegram": lambda *_a: tg, "phone_step": lambda *_a, **_k: None}
        self.said = []
        host = service_host.build(root, service_config.ServiceConfig(telegram_enabled=k24), parts)
        self.assertIsNone(host.start(self.said.append))
        self.addCleanup(host.stop, 5.0)
        return host, root

    def sent_chip(self, host, **kw):
        """One PC turn through the service, then a file bound to it; the attachment id once a view shows it."""
        svc = host._service
        self.assertEqual(type(svc.send({"name": "send_text", "text": "hi"}, device=port.LOCAL_DEVICE)),
                         port.Command)
        def rows():
            return [r for r in svc.view(port.LOCAL_DEVICE).rows if str(r.entry_id).startswith("in:pc:")]
        self.assertTrue(until(rows))
        aid = add(host._attach, bind=False, **kw)
        host._attach.bind(port.LOCAL_DEVICE, rows()[0].entry_id)
        svc._inner._phone_redraw()  # a bind outside the service: redraw as the send path does
        return aid

    def remote(self, host):
        h = Harness(self, service=host._service)
        h.dev, key = h.pair("nitro")
        return h, key

    def remote_view(self, h, key):
        status, body = h.ask(req("GET", "/view?since=0", key=key))
        self.assertEqual(status, 200)
        return wire.decode_view(body)[2], body

    def remote_send(self, h, key, aid):
        raw = wire.encode_command(port.Command(name="attachment_to_phone", attachment_id=aid))
        status, body = h.ask(req("POST", "/command", raw, key))
        return wire.decode_command_response(body)[0]

    @staticmethod
    def chip(view, aid):
        return next((c for r in view.rows for c in r.chips if c.attachment_id == aid), None)

    def test_k24_on_both_windows_one_upload_sending_then_sent(self):
        host, _root = self.host(client=Gate())
        aid = self.sent_chip(host)
        h, key = self.remote(host)
        local = host._service.view(port.LOCAL_DEVICE)
        far = self.remote_view(h, key)[0]
        self.assertIs(local.phone_ready, True)
        self.assertIs(far.phone_ready, True)
        self.assertEqual(self.chip(far, aid).phone, "")
        self.assertEqual(type(host._service.send({"name": "attachment_to_phone", "attachment_id": aid},
                                                 device=port.LOCAL_DEVICE)), port.Command)  # ATTOWN1: owner sends
        self.assertTrue(self.client.entered.wait(5))
        self.assertEqual(self.chip(host._service.view(port.LOCAL_DEVICE), aid).phone, "sending")
        self.assertEqual(self.chip(self.remote_view(h, key)[0], aid).phone, "sending")
        again = host._service.send({"name": "attachment_to_phone", "attachment_id": aid}, device=port.LOCAL_DEVICE)
        self.assertEqual(getattr(again, "reason", None), "already")
        self.client.go.set()
        self.assertTrue(until(lambda: self.chip(host._service.view(port.LOCAL_DEVICE), aid).phone == "sent"))
        self.assertEqual(self.chip(self.remote_view(h, key)[0], aid).phone, "sent")
        self.assertEqual(len(self.client.calls), 1)

    def test_local_window_sends_once(self):
        host, _root = self.host()
        aid = self.sent_chip(host)
        got = host._service.send({"name": "attachment_to_phone", "attachment_id": aid}, device=port.LOCAL_DEVICE)
        self.assertEqual(type(got), port.Command)
        self.assertTrue(until(lambda: self.chip(host._service.view(port.LOCAL_DEVICE), aid).phone == "sent"))
        self.assertEqual(len(self.client.calls), 1)

    def test_telegram_origin_refused_not_pc_both_windows(self):
        host, _root = self.host()
        aid = self.sent_chip(host, origin="telegram")
        h, key = self.remote(host)
        self.assertIsNotNone(self.chip(self.remote_view(h, key)[0], aid))
        got = host._service.send({"name": "attachment_to_phone", "attachment_id": aid}, device=port.LOCAL_DEVICE)
        self.assertEqual(getattr(got, "reason", None), "not_pc")
        self.assertEqual(getattr(self.remote_send(h, key, aid), "reason", None), "not_owner")  # ATTOWN1
        self.assertEqual(self.client.calls, [])
        self.assertEqual([r for r in self.log.rows if str(r.get("key", "")).startswith(talk_tg_wire.PHONE_KEY)], [])
        self.assertEqual(host._attach.get(aid).phone, "")

    def test_local_window_image_goes_as_photo(self):
        host, _root = self.host()
        aid = self.sent_chip(host, name="shot.png", data=b"\x89PNG\r\n\x1a\n" + bytes(8))
        self.assertEqual(type(host._service.send({"name": "attachment_to_phone", "attachment_id": aid},
                                                 device=port.LOCAL_DEVICE)), port.Command)  # ATTOWN1: owner sends
        self.assertTrue(until(lambda: host._attach.get(aid).phone == "sent"))
        self.assertEqual([c[0] for c in self.client.calls], ["sendPhoto"])

    def test_k24_off_not_ready_and_refused_without_upload(self):
        host, _root = self.host(k24=False)
        aid = self.sent_chip(host)
        h, key = self.remote(host)
        self.assertIs(host._service.view(port.LOCAL_DEVICE).phone_ready, False)
        self.assertIs(self.remote_view(h, key)[0].phone_ready, False)
        got = host._service.send({"name": "attachment_to_phone", "attachment_id": aid}, device=port.LOCAL_DEVICE)
        self.assertEqual(getattr(got, "reason", None), "kanal kapalı")
        far = host._service.send({"name": "attachment_to_phone", "attachment_id": aid}, device=h.dev)
        self.assertEqual(getattr(far, "reason", None), "kanal kapalı")
        # ATTINTAKE1R draws the turn's chip in the remote view, so over HTTP the service refuses
        self.assertEqual(self.remote_send(h, key, aid).reason, "kanal kapalı")
        # a chip in no row of this device's view is still refused by net_server before the service
        other = add(host._attach, name="other.txt", bind=False)
        self.assertIsNone(self.chip(self.remote_view(h, key)[0], other))
        self.assertEqual(self.remote_send(h, key, other).reason, "chip is not in this device's view")
        self.assertEqual(self.client.calls, [])
        self.assertEqual(host._attach.get(aid).phone, "")

    def test_race_local_and_remote_one_upload(self):
        host, _root = self.host(client=Gate())
        aid = self.sent_chip(host)
        h, key = self.remote(host)
        start, got = threading.Barrier(2), {}

        def local():
            start.wait(5)
            got["local"] = host._service.send({"name": "attachment_to_phone", "attachment_id": aid},
                                              device=port.LOCAL_DEVICE)

        def far():
            start.wait(5)
            got["remote"] = self.remote_send(h, key, aid)
        threads = [threading.Thread(target=local), threading.Thread(target=far)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.client.go.set()
        self.assertTrue(until(lambda: host._attach.get(aid).phone == "sent"))
        self.assertEqual(type(got["local"]), port.Command, got)
        self.assertEqual(getattr(got["remote"], "reason", None), "not_owner", got)  # ATTOWN1: not the binder
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(len([r for r in self.log.rows if r.get("kind") == "attempt"]), 1)

    def test_upload_fails_chip_failed_one_attempt_no_retry(self):
        host, _root = self.host(client=Client(answer="boom"))
        aid = self.sent_chip(host)
        h, key = self.remote(host)
        self.assertEqual(type(host._service.send({"name": "attachment_to_phone", "attachment_id": aid},
                                                 device=port.LOCAL_DEVICE)), port.Command)  # ATTOWN1: owner sends
        self.assertTrue(until(lambda: self.chip(host._service.view(port.LOCAL_DEVICE), aid).phone == "failed"))
        self.assertEqual(self.chip(self.remote_view(h, key)[0], aid).phone, "failed")
        host._service._inner._phone_redraw()
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(len([r for r in self.log.rows if r.get("kind") == "attempt"]), 1)

    def test_restart_while_sending_is_failed_on_reload(self):
        gate = Gate()
        self.addCleanup(gate.go.set)
        first, root = self.host(client=gate)
        aid = self.sent_chip(first)
        self.assertEqual(type(first._service.send({"name": "attachment_to_phone", "attachment_id": aid},
                                                  device=port.LOCAL_DEVICE)), port.Command)
        self.assertTrue(gate.entered.wait(5))
        first.stop(5.0)
        self.log.rows.insert(0, "not a record")  # a foreign line in the log never stops the recovery
        again, _root = self.host(client=Client(), root=root, log=self.log)
        self.assertEqual(again._attach.get(aid).phone, "failed")
        self.assertIs(again._service.view(port.LOCAL_DEVICE).phone_ready, True)
        self.assertEqual(self.client.calls, [])
        gate.go.set()  # let the stopped host's sender finish before the temp root is removed
        self.assertTrue(until(lambda: not any(t.name == "face-phone-send" and t.is_alive()
                                              for t in threading.enumerate())))

    def test_no_token_or_path_in_view_log_or_refusal(self):
        class Leaky(Client):
            def upload(self, method, chat_id, path, name):
                super().upload(method, chat_id, path, name)
                raise RuntimeError("https://api.telegram.org/bot" + TOKEN + "/sendDocument " + str(path))
        host, root = self.host(client=Leaky())
        aid = self.sent_chip(host)
        rel = host._attach.get(aid).rel_path
        h, key = self.remote(host)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            first = host._service.send({"name": "attachment_to_phone", "attachment_id": aid},
                                       device=port.LOCAL_DEVICE)  # ATTOWN1: owner sends
            self.assertTrue(until(lambda: host._attach.get(aid).phone == "failed"))
            refusals = [first, self.remote_send(h, key, aid), self.remote_send(h, key, "att_" + "0" * 16),
                        host._service.send({"name": "attachment_to_phone", "attachment_id": aid}),
                        host._service.send({"name": "attachment_to_phone", "attachment_id": "../" + rel})]
        body = self.remote_view(h, key)[1].decode("utf-8")
        seen = "\n".join([out.getvalue(), body, repr(host._service.view(port.LOCAL_DEVICE)), repr(refusals),
                          repr(self.log.rows), *map(str, h.lines), *map(str, self.said)])
        for secret in (TOKEN, "SECRET-TOKEN", Path(rel).name, root.name):  # no separators: escaped "\\" never hides a leak
            self.assertNotIn(secret, seen)


if __name__ == "__main__":
    unittest.main()
