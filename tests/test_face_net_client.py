"""FACENETC1C: the window's remote service against a fake face-port server on 127.0.0.1.

The only network is a fake http.server bound to 127.0.0.1 on an ephemeral port that
answers wire-encoded bodies; hostile answers come from tests.adversarial. No real
talk/ directory, no database, no connector or model call.
"""

import ast
import contextlib
import http.server
import io
import json
import os
import socket
import threading
import time
import traceback
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import jarvis.face.connect as connect
import jarvis.face.keystore as keystore
import jarvis.face.net_client as net_client
import jarvis.face.net_server as net_server
import jarvis.face.port as face_port
import jarvis.face.wire as wire
from tests import adversarial

KEY = "K" * 32
KEY2 = "Nitro-key_" + "7" * 22
CODE = "12345678"
TEXT = {"name": "send_text", "text": "gizli mesaj 4711"}
VIEW = face_port.ViewModel(rows=(), ring="idle", focus_label="", mode="sesli", window="ring", link="ok")
Unavailable = net_client.ServiceUnavailable


def answers(*items):
    """Route answering items in order; the last one repeats; a callable item gets the request."""
    items = list(items)

    def route(seen):
        item = items.pop(0) if len(items) > 1 else items[0]
        return item(seen) if callable(item) else item
    return route


def held(hold):
    """A long-poll answer the server holds until the test ends."""
    def answer(seen):
        hold.wait(10)
        return 204, {}, b""
    return answer


def stream(data, pause=0.0):
    """Body writer without Content-Length (read to EOF), optionally trickling."""
    def write(out):
        step = 1 if pause else 64 * 1024
        for i in range(0, len(data), step):
            out.write(data[i:i + step])
            out.flush()
            if pause:
                time.sleep(pause)
    return write


def auth(seen):
    return [v for k, v in seen["headers"].items() if k.lower() == "authorization"]


class _Fake:
    """Scriptable face-port server: routes map a path to (status, headers, body) or a route function."""

    def __init__(self, case):
        self.requests, self.routes = [], {}
        self.changed = threading.Condition()
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self):
                path, _, query = self.path.partition("?")
                size = int(self.headers.get("Content-Length") or 0)
                seen = {"method": self.command, "path": path, "query": query,
                        "headers": dict(self.headers.items()), "body": self.rfile.read(size)}
                with fake.changed:
                    fake.requests.append(seen)
                    fake.changed.notify_all()
                answer = fake.routes.get(path, (404, {}, b""))
                status, headers, body = answer(seen) if callable(answer) else answer
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                if type(body) is bytes:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if type(body) is bytes:
                    self.wfile.write(body)
                else:
                    body(self.wfile)

            do_GET = do_POST = _answer

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.handle_error = lambda request, address: None  # client hang-ups on capped bodies are expected
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        case.addCleanup(self.server.server_close)
        case.addCleanup(self.server.shutdown)

    def seen(self, path):
        return [r for r in self.requests if r["path"] == path]

    def wait(self, path, count):
        with self.changed:
            assert self.changed.wait_for(lambda: len(self.seen(path)) >= count, timeout=10)


class _Spy:
    """The real opener, recording each request's URL, method and timeout."""

    def __init__(self):
        self.inner, self.calls = net_client.build_opener(), []

    def open(self, req, timeout):
        self.calls.append((req.full_url, req.get_method(), timeout))
        return self.inner.open(req, timeout=timeout)


class _Base(unittest.TestCase):
    def service(self, fake, key=KEY, **kwargs):
        svc = net_client.RemoteService("127.0.0.1", fake.port, key, **kwargs)
        self.addCleanup(svc.close)
        return svc

    def closer(self, svc):
        """Route answer that stops the long poll after this request."""
        def answer(seen):
            svc.close()
            return 204, {}, b""
        return answer

    def refused(self, *args):
        with self.assertRaises(net_client.RemoteRefused) as caught:
            net_client.RemoteService(*args)
        return caught.exception.refusal

    def assertRefusal(self, value, reason):
        self.assertIs(type(value), face_port.Refusal)
        self.assertEqual(value.reason, reason)


class ConstructionTests(_Base):
    def test_only_loopback_or_tailscale_ipv4_with_a_valid_port_is_accepted(self):
        bad = (("8.8.8.8", 8765), ("192.168.1.5", 8765), ("localhost", 8765), ("nitro.local", 8765),
               ("::1", 8765), ("[::1]", 8765), ("127.000.000.001", 8765), ("127.0.0.1 ", 8765),
               ("127.0.0.1", 0), ("127.0.0.1", 80), ("127.0.0.1", 70000), ("127.0.0.1", "8765"),
               ("127.0.0.1", True), (None, 8765))
        adversarial.each(self, bad, lambda server: self.assertRefusal(self.refused(*server), "bad_server"))
        self.assertIn("http://127.0.0.1:8765", repr(net_client.RemoteService("127.0.0.1", 8765)))
        self.assertIn("100.64.0.1", repr(net_client.RemoteService("100.64.0.1", 8765)))

    def test_a_bad_key_refuses_construction_and_no_key_appears_in_repr(self):
        adversarial.each(self, ("short", "K" * 15, "K" * 513, KEY + " ", KEY + "/", 1, b"K" * 32), lambda key: (
            self.assertRefusal(self.refused("127.0.0.1", 8765, key), "bad_key")))
        self.assertNotIn(KEY, repr(net_client.RemoteService("127.0.0.1", 8765, KEY)))

    def test_the_opener_has_no_proxy_redirect_or_error_handler(self):
        handlers = net_client.build_opener().handlers
        self.assertEqual([type(h) for h in handlers], [net_client._Handler])
        for kind in (urllib_request.ProxyHandler, urllib_request.HTTPRedirectHandler,
                     urllib_request.HTTPErrorProcessor, urllib_request.HTTPSHandler):
            self.assertFalse(any(isinstance(h, kind) for h in handlers))

    def test_connect_gets_three_seconds_then_the_route_timeout(self):
        for route_timeout in (net_client.VIEW_TIMEOUT, net_client.CALL_TIMEOUT):
            conn, sock = net_client._Conn("127.0.0.1", 8765, timeout=route_timeout), mock.Mock()
            conn._create_connection = mock.Mock(return_value=sock)
            conn.connect()
            self.assertEqual(conn._create_connection.call_args.args[1], 3)
            sock.settimeout.assert_called_with(route_timeout)
        self.assertEqual((net_client.CONNECT_TIMEOUT, net_client.VIEW_TIMEOUT, net_client.CALL_TIMEOUT), (3, 30, 10))


class CallTests(_Base):
    def test_pair_then_submit_upload_and_view_carry_the_key_only_after_pairing(self):
        fake, spy = _Fake(self), _Spy()
        fake.routes = {"/pair": (200, {}, wire.encode_pair_response("dev1", KEY2)),
                       "/command": (200, {}, wire.encode_command_response(face_port.Command("talk_cancel"),
                                                                          "remote", "talk_cancel")),
                       "/blob": (200, {}, wire.encode_blob_response("blob1")),
                       "/view": (200, {}, wire.encode_view("b1", 2, VIEW))}
        svc = self.service(fake, key=None, opener=spy)
        self.assertEqual(svc.pair(CODE, "Nitro"), ("dev1", KEY2))
        self.assertEqual(svc.submit({"name": "talk_cancel"}), face_port.Command("talk_cancel"))
        self.assertEqual(svc.upload("file", "not 1.txt", b"\x00data"), "blob1")
        self.assertTrue(svc._fetch(KEY2))
        pair, command, blob, view = fake.requests
        self.assertEqual(auth(pair), [])
        self.assertEqual(wire.decode_pair_request(pair["body"]), (CODE, "Nitro"))
        for seen in (command, blob, view):
            self.assertEqual(auth(seen), ["Bearer " + KEY2])
        self.assertEqual(wire.decode_command(command["body"]), face_port.Command("talk_cancel"))
        self.assertEqual(wire.decode_blob_headers(blob["headers"]), ("file", "not 1.txt"))
        self.assertEqual(blob["body"], b"\x00data")
        base = "http://127.0.0.1:%d/" % fake.port
        self.assertEqual([(url.split("?")[0], method, t) for url, method, t in spy.calls],
                         [(base + "pair", "POST", 10), (base + "command", "POST", 10),
                          (base + "blob", "POST", 10), (base + "view", "GET", 30)])

    def test_without_a_key_only_pair_sends_anything(self):
        fake = _Fake(self)
        fake.routes["/pair"] = (401, {}, b"")
        svc = self.service(fake, key=None)
        self.assertRefusal(svc.view(), "unpaired")
        self.assertRefusal(svc.submit(TEXT), "unpaired")
        self.assertRefusal(svc.upload("file", "a.txt", b"x"), "unpaired")
        self.assertIsNone(svc._thread)
        self.assertEqual(fake.requests, [])
        self.assertRefusal(svc.pair(CODE, "Nitro"), "unpaired")  # pair_form keys the wrong-code message on it
        self.assertEqual([r["path"] for r in fake.requests], ["/pair"])
        self.assertRefusal(svc.pair("123", "Nitro"), "malformed")
        self.assertEqual(len(fake.requests), 1)

    def test_a_pair_key_outside_the_keystore_rule_is_unavailable_and_leaves_it_unpaired(self):
        fake = _Fake(self)
        fake.routes["/pair"] = (200, {}, wire.encode_pair_response("dev1", "short"))
        svc = self.service(fake, key=None)
        self.assertRaises(Unavailable, svc.pair, CODE, "Nitro")
        self.assertRefusal(svc.submit(TEXT), "unpaired")

    def test_a_401_for_an_older_key_keeps_the_key_a_concurrent_pair_stored(self):
        fake = _Fake(self)
        svc = self.service(fake)

        def pair_meanwhile(seen):
            self.assertEqual(svc.pair(CODE, "Nitro"), ("dev1", KEY2))
            return 401, {}, b""
        fake.routes = {"/command": answers(pair_meanwhile), "/pair": (200, {}, wire.encode_pair_response("dev1", KEY2))}
        self.assertRefusal(svc.submit(TEXT), "unpaired")
        self.assertIsNot(type(svc.view()), face_port.Refusal)  # still paired with KEY2

    def test_401_unpairs_and_nothing_is_retried_until_pair_succeeds(self):
        fake = _Fake(self)
        fake.routes = {"/command": (401, {}, b""), "/pair": (200, {}, wire.encode_pair_response("dev1", KEY2))}
        svc = self.service(fake)
        self.assertRefusal(svc.submit(TEXT), "unpaired")
        self.assertRefusal(svc.submit(TEXT), "unpaired")
        self.assertRefusal(svc.view(), "unpaired")
        self.assertEqual([r["path"] for r in fake.requests if r["path"] != "/view"], ["/command"])  # the poll goes on
        svc.pair(CODE, "Nitro")
        fake.routes["/command"] = (200, {}, wire.encode_command_response(face_port.Command("send_text", text="x"),
                                                                         "remote", "send_text"))
        self.assertEqual(svc.submit(TEXT).name, "send_text")
        self.assertEqual(auth(fake.seen("/command")[-1]), ["Bearer " + KEY2])

    def test_refusals_are_typed_port_refusals(self):
        fake = _Fake(self)
        fake.routes = {"/command": (200, {}, wire.encode_command_response(face_port.Refusal("busy"), "remote", "x")),
                       "/blob": (200, {}, wire.encode_blob_response(face_port.Refusal("too big")))}
        svc = self.service(fake)
        self.assertRefusal(svc.submit(TEXT), "busy")
        self.assertRefusal(svc.upload("audio", "a.wav", b"x"), "too big")
        tailnet = net_client.RemoteService("100.64.0.1", fake.port, KEY, opener=_Spy())
        self.assertRefusal(tailnet.submit({"name": "pair_code"}), "local_only")  # not loopback: port.validate, never sent
        self.assertEqual(tailnet._opener.calls, [])
        self.assertRefusal(svc.submit({"name": "nope"}), "unknown command")
        self.assertRefusal(svc.upload("exe", "a.txt", b"x"), "malformed")
        self.assertRefusal(svc.upload("file", "a.txt", "text"), "malformed")
        self.assertEqual(len(fake.requests), 2)

    def test_connection_errors_and_non_200_statuses_are_unavailable(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
        probe.close()
        self.assertRaises(Unavailable, net_client.RemoteService("127.0.0.1", closed, KEY).submit, TEXT)
        fake = _Fake(self)
        svc = self.service(fake)
        for status in (500, 502, 503, 400, 404, 204, 418):
            with self.subTest(status=status):
                fake.routes = {p: (status, {}, b"") for p in ("/command", "/blob", "/pair", "/view")}
                self.assertRaises(Unavailable, svc.submit, TEXT)
                self.assertRaises(Unavailable, svc.upload, "file", "a.txt", b"x")
                self.assertRaises(Unavailable, svc.pair, CODE, "Nitro")
                if status != 204:
                    self.assertRaises(Unavailable, svc._fetch, KEY)

    def test_no_key_and_no_message_text_in_logs_or_errors(self):
        fake = _Fake(self)
        fake.routes = {"/pair": (200, {}, wire.encode_pair_response("dev1", KEY2)), "/command": (500, {}, b""),
                       "/view": (200, {}, b"{" + KEY2.encode()), "/blob": (200, {}, wire.encode_blob_response("b"))}
        svc = self.service(fake, key=None)
        with self.assertNoLogs(level="DEBUG"):
            svc.pair(CODE, "Nitro")
            errors = []
            for call, arg in ((svc.submit, TEXT), (svc._fetch, KEY2)):
                with self.assertRaises(Unavailable) as caught:
                    call(arg)
                errors.append(caught.exception)
            svc.upload("file", "a.txt", b"x")
        for text in (*map(str, errors), *map(repr, errors), repr(svc)):
            self.assertNotIn(KEY2, text)
            self.assertNotIn(TEXT["text"], text)
        self.assertTrue(all(e.__cause__ is None for e in errors))


class ViewPollTests(_Base):
    def test_view_returns_the_latest_view_from_the_background_long_poll(self):
        fake, hold = _Fake(self), threading.Event()
        self.addCleanup(hold.set)
        fake.routes["/view"] = answers((200, {}, wire.encode_view("b1", 3, VIEW)), held(hold))
        svc = self.service(fake)
        self.assertIsNone(svc.view())
        fake.wait("/view", 2)
        self.assertEqual(svc.view(), VIEW)
        self.assertEqual([wire.parse_view_query(r["query"]) for r in fake.seen("/view")], [(0, None), (3, "b1")])
        self.assertEqual([r["method"] for r in fake.seen("/view")], ["GET", "GET"])

    def test_204_keeps_the_view_and_the_query_tracks_boot_and_version(self):
        fake = _Fake(self)
        svc = self.service(fake)
        fake.routes["/view"] = answers((200, {}, wire.encode_view("boot.2", 7, VIEW)), (204, {}, b""),
                                       self.closer(svc))
        svc._poll()
        self.assertEqual(svc.view(), VIEW)
        self.assertEqual([wire.parse_view_query(r["query"]) for r in fake.seen("/view")],
                         [(0, None), (7, "boot.2"), (7, "boot.2")])

    def test_failures_back_off_1_2_4_to_30_seconds_with_injected_jitter(self):
        fake, delays, jittered = _Fake(self), [], []
        fake.routes["/view"] = (500, {}, b"")

        def clock(delay):
            delays.append(delay)
            if len(delays) == 8:
                svc.close()
        svc = self.service(fake, clock=clock, jitter=lambda d: jittered.append(d) or d + 0.25)
        svc._poll()
        self.assertEqual(jittered, [1, 2, 4, 8, 16, 30, 30, 30])
        self.assertEqual(delays, [d + 0.25 for d in jittered])
        self.assertRaises(Unavailable, svc.view)

    def test_a_success_clears_the_failure_and_resets_the_backoff(self):
        fake, delays = _Fake(self), []
        svc = self.service(fake, clock=delays.append)
        fake.routes["/view"] = answers((500, {}, b""), (500, {}, b""), (200, {}, wire.encode_view("b", 1, VIEW)),
                                       (503, {}, b""), self.closer(svc))
        svc._poll()
        self.assertEqual(delays, [1, 2, 1])
        self.assertEqual(svc.view(), VIEW)

    def test_a_refused_poll_asks_slower_than_a_lockout_and_a_new_key_is_asked_with_at_once(self):
        fake, waits, told = _Fake(self), [], []

        def clock(delay):
            waits.append(delay)
            told.append(svc._refused_key is not None and svc._key is None)
            if len(waits) == 2:
                svc.pair(CODE, "Nitro")
        svc = self.service(fake, clock=clock)
        good = (200, {}, wire.encode_view("b", 1, VIEW))
        fake.routes = {"/view": answers(*[(401, {}, b"")] * 2, good, (401, {}, b""), good, self.closer(svc)),
                       "/pair": (200, {}, wire.encode_pair_response("dev1", KEY2))}
        svc._poll()
        self.assertEqual(waits, [330, 660, 330])  # an accepted answer starts it anew
        self.assertGreater(min(waits), net_server.LOCK_SECONDS)  # a request inside a lockout could make it longer
        self.assertEqual(told, [True] * 3)
        self.assertEqual(svc.view(), VIEW)
        self.assertEqual([auth(seen) for seen in fake.seen("/view")],
                         [["Bearer " + KEY]] * 2 + [["Bearer " + KEY2]] * 4)

    # NITROWORD1FIX2 F2: the asks with a refused key are counted, so they never lock this address out

    def stopped(self, seen=3, key=KEY, **kwargs):
        """(fake, service, waits) after the automatic asks with a refused key are used up."""
        fake, waits = _Fake(self), []

        def clock(delay):
            waits.append(delay)
            if len(waits) > 10:  # the old endless loop ends here instead of hanging the test
                svc.close()
        svc = self.service(fake, key=key, clock=clock, **kwargs)
        fake.routes["/view"] = (401, {}, b"")
        svc._poll()
        self.assertEqual(len(fake.seen("/view")), seen)
        return fake, svc, waits

    def looked(self, svc, times=3):
        """The window's timer: view() again and again, each poll it starts run to its end."""
        for _ in range(times):
            answer = svc.view()
            poll = svc._thread
            if poll is not None:
                poll.join(30)
                self.assertFalse(poll.is_alive())
        return answer

    def test_neg_a_refused_key_is_asked_with_three_times_and_then_no_more(self):
        fake, svc, waits = self.stopped()
        self.assertEqual(waits, [330, 660])
        self.assertRefusal(self.looked(svc), "unpaired")
        self.assertEqual((len(fake.seen("/view")), waits), (3, [330, 660]))
        with mock.patch.object(net_client.threading, "Thread") as thread:  # a stopped poll is not started for nothing
            self.assertRefusal(svc.view(), "unpaired")
        thread.assert_not_called()
        self.assertEqual((svc._key, svc._refused_key), (None, KEY))  # it can still be paired over

    def test_ask_again_asks_once_more_and_the_total_stays_below_the_lockout(self):
        fake, svc, waits = self.stopped()
        self.assertIs(svc.can_ask_again(), True)
        svc.ask_again()
        self.assertRefusal(self.looked(svc), "unpaired")
        self.assertEqual(len(fake.seen("/view")), 4)
        self.assertIs(svc.can_ask_again(), False)  # CLREV F1: no ask is left, so the window offers no button
        for _ in range(5):
            svc.ask_again()
            self.assertRefusal(self.looked(svc), "unpaired")
        self.assertEqual((len(fake.seen("/view")), waits), (4, [330, 660]))
        self.assertLess(4, net_server.MAX_FAILURES)

    def test_ask_again_shows_the_view_when_the_key_is_good_again(self):
        fake, svc, _ = self.stopped()
        fake.routes["/view"] = answers((200, {}, wire.encode_view("b", 1, VIEW)), self.closer(svc))
        svc.ask_again()
        self.looked(svc, 1)
        self.assertEqual((svc.view(), svc._key, svc._refused_key), (VIEW, KEY, None))

    def test_ask_again_after_an_unreachable_server_can_be_pressed_again(self):
        fake, svc, _ = self.stopped()
        for status in (500, 503, 500):  # no refusal, so nothing is used up
            fake.routes["/view"] = (status, {}, b"")
            svc.ask_again()
            self.assertRefusal(self.looked(svc), "unpaired")
        self.assertEqual(len(fake.seen("/view")), 6)

    def test_ask_again_ends_a_running_wait(self):
        fake = _Fake(self)
        svc = self.service(fake)  # the real wait: 330 s, so only an early end lets the test go on
        fake.routes["/view"] = (401, {}, b"")
        svc.view()
        fake.wait("/view", 1)
        self.until_refused(svc)
        svc.ask_again()
        fake.wait("/view", 2)

    def until_refused(self, svc):
        end = time.monotonic() + 30
        while svc._refused_key is None:
            self.assertLess(time.monotonic(), end)
            time.sleep(0.01)

    def test_neg_ask_again_without_a_refused_key_does_nothing(self):
        for key in (KEY, None):
            with self.subTest(paired=key is not None):
                svc = self.service(_Fake(self), key=key)
                svc.ask_again()
                self.assertEqual((svc._again, svc._wake.is_set(), svc._key), (False, False, key))

    def test_a_new_key_after_the_stop_is_asked_with_and_counted_from_the_start(self):
        fake, svc, waits = self.stopped()
        svc.take_key(KEY2)
        self.assertRefusal(self.looked(svc), "unpaired")
        self.assertEqual([auth(seen) for seen in fake.seen("/view")],
                         [["Bearer " + KEY]] * 3 + [["Bearer " + KEY2]] * 3)
        self.assertEqual(waits, [330, 660] * 2)

    def test_a_window_opened_anew_asks_anew(self):
        for _ in range(2):
            self.stopped()

    def test_neg_a_refused_command_counts_as_one_of_the_asks(self):
        fake = _Fake(self)
        svc = self.service(fake, clock=lambda delay: len(fake.requests) < 10 or svc.close())
        fake.routes = {"/command": (401, {}, b""), "/view": (401, {}, b"")}
        self.assertRefusal(svc.submit(TEXT), "unpaired")
        svc._poll()
        self.assertEqual(len(fake.requests), 3)

    def test_neg_race_an_answer_older_than_a_refusal_does_not_start_the_count_again(self):
        fake = _Fake(self)
        svc = self.service(fake, clock=lambda delay: len(fake.requests) < 10 or svc.close())

        def late(seen):  # the long poll was let in, then the window was removed and a command was refused
            self.assertRefusal(svc.submit(TEXT), "unpaired")
            return 204, {}, b""
        fake.routes = {"/command": (401, {}, b""), "/view": answers(late, (401, {}, b""))}
        svc._poll()
        self.assertEqual((len(fake.seen("/command")), len(fake.seen("/view"))), (1, 3))  # three refusals, not four
        self.assertRefusal(svc.view(), "unpaired")

    def test_a_new_key_ends_a_running_wait_and_so_does_close(self):
        fake, hold = _Fake(self), threading.Event()
        self.addCleanup(hold.set)
        svc = self.service(fake)  # the real wait: 330 s, so only an early end lets the test go on
        fake.routes = {"/view": answers((401, {}, b""), (401, {}, b""), held(hold)),
                       "/pair": (200, {}, wire.encode_pair_response("dev1", KEY2))}
        svc.view()
        fake.wait("/view", 1)
        svc.pair(CODE, "Nitro")
        fake.wait("/view", 2)
        self.assertEqual(auth(fake.seen("/view")[1]), ["Bearer " + KEY2])
        poll = svc._thread
        svc.close()
        poll.join(10)
        self.assertFalse(poll.is_alive())


class HostileAnswerTests(_Base):
    def test_redirects_are_never_followed_and_count_as_failure(self):
        fake, other = _Fake(self), _Fake(self)
        svc = self.service(fake)
        targets = ("http://127.0.0.1:%d/command" % other.port, "https://127.0.0.1:%d/command" % fake.port,
                   "/elsewhere", "http://example.invalid/view")
        for status in (301, 302, 303, 307, 308):
            for location in targets:
                with self.subTest(status=status, location=location):
                    fake.routes = {p: (status, {"Location": location}, b"") for p in ("/command", "/view", "/pair", "/blob")}
                    before = len(fake.requests)
                    self.assertRaises(Unavailable, svc.submit, TEXT)
                    self.assertRaises(Unavailable, svc._fetch, KEY)
                    self.assertRaises(Unavailable, svc.upload, "file", "a.txt", b"x")
                    self.assertRaises(Unavailable, svc.pair, CODE, "Nitro")
                    self.assertEqual([r["path"] for r in fake.requests[before:]], ["/command", "/view", "/blob", "/pair"])
        self.assertEqual(other.requests, [])

    def test_environment_proxies_are_ignored(self):
        fake, proxy = _Fake(self), _Fake(self)
        fake.routes["/command"] = (200, {}, wire.encode_command_response(face_port.Command("talk_cancel"),
                                                                         "remote", "talk_cancel"))
        url = "http://127.0.0.1:%d" % proxy.port
        env = {n: url for n in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")}
        with mock.patch.dict(os.environ, {**env, "NO_PROXY": "", "no_proxy": ""}):
            svc = self.service(fake)
            self.assertEqual(svc.submit({"name": "talk_cancel"}).name, "talk_cancel")
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual(proxy.requests, [])

    def valid_cases(self, svc):
        """(path, cap, valid wire body, call) per route; a body that passes wire alone isolates net_client's checks."""
        return (("/command", wire.MAX_COMMAND_BYTES,
                 wire.encode_command_response(face_port.Command("talk_cancel"), "remote", "talk_cancel"),
                 lambda: svc.submit({"name": "talk_cancel"})),
                ("/view", wire.MAX_VIEW_BYTES, wire.encode_view("b1", 1, VIEW), lambda: svc._fetch(KEY)),
                ("/pair", wire.MAX_COMMAND_BYTES, wire.encode_pair_response("dev1", KEY2),
                 lambda: svc.pair(CODE, "Nitro")))

    def reason(self, call):
        with self.assertRaises(Unavailable) as caught:
            call()
        return str(caught.exception)

    def test_huge_bodies_declared_or_streamed_are_too_large(self):
        fake = _Fake(self)
        svc = self.service(fake)
        for path, cap, body, call in self.valid_cases(svc):
            with self.subTest(path=path, control=True):  # the same valid body, lightly padded, is accepted
                fake.routes[path] = (200, {}, stream(b" " * 16 + body))
                self.assertNotIsInstance(call(), face_port.Refusal)
            for answer in ((200, {"Content-Length": str(cap + 1)}, stream(b"")),
                           (200, {"Content-Length": "1e9"}, stream(b"")),
                           (200, {"Content-Length": "9" * 5000}, stream(b"")),  # past int()'s 4300-digit limit
                           (200, {"Content-Length": "0" * 5000 + "1"}, stream(b"")),
                           (200, {}, stream(b" " * cap + body))):
                with self.subTest(path=path, headers=answer[1]):
                    fake.routes[path] = answer
                    self.assertEqual(self.reason(call), "too_large")

    def test_a_slow_body_cannot_hold_the_call_past_its_timeout(self):
        fake = _Fake(self)
        svc = self.service(fake)

        def slow(body):
            def write(out):
                stream(b" " * 10, pause=0.1)(out)  # about 1 s of valid padding, then the whole valid body
                out.write(body)
            return write
        with mock.patch.object(net_client, "CALL_TIMEOUT", 0.5), mock.patch.object(net_client, "VIEW_TIMEOUT", 0.5):
            for path, _, body, call in self.valid_cases(svc)[:2]:
                with self.subTest(path=path):
                    fake.routes[path] = (200, {}, slow(body))
                    self.assertEqual(self.reason(call), "slow")

    def test_a_bad_chunk_size_line_is_unavailable_on_every_route(self):
        fake = _Fake(self)
        svc = self.service(fake)
        calls = {"/command": lambda: svc.submit({"name": "talk_cancel"}), "/view": lambda: svc._fetch(KEY),
                 "/blob": lambda: svc.upload("file", "a.txt", b"x"), "/pair": lambda: svc.pair(CODE, "Nitro")}
        for line in (b"-100000000000000000000", b"-1", b"ffffffffffffffffffffffff", b"zz", b""):
            for path, call in calls.items():
                with self.subTest(path=path, line=line):  # OverflowError, ValueError, IncompleteRead: never escape
                    fake.routes[path] = (200, {"Transfer-Encoding": "chunked"},
                                         stream(line + b"\r\n" + b"{}" * 8 + b"\r\n"))
                    self.assertRaises(Unavailable, call)

    def test_an_unexpected_poll_exit_lets_the_next_view_start_a_fresh_poll(self):
        fake = _Fake(self)
        fake.routes["/view"], go = (500, {}, b""), threading.Event()
        self.addCleanup(go.set)

        def jitter(delay):
            go.wait(10)  # holds the poll alive until the test has its thread
            raise RuntimeError("unexpected")
        svc = self.service(fake, clock=lambda d: None, jitter=jitter)
        with mock.patch.object(threading, "excepthook", lambda args: None):
            self.assertIsNone(svc.view())
            first = svc._thread
            go.set()
            first.join(10)
        self.assertFalse(first.is_alive())
        self.assertIsNone(svc._thread)
        svc._jitter = lambda d: d
        fake.routes["/view"] = self.closer(svc)
        self.assertRaises(Unavailable, svc.view)  # still failed, and a new poll starts
        fake.wait("/view", 2)

    def test_an_unexpected_fetch_error_is_a_failure_with_backoff(self):
        fake, delays = _Fake(self), []
        svc = self.service(fake, clock=delays.append)
        fake.routes["/view"] = answers((200, {}, wire.encode_view("b", 1, VIEW)), self.closer(svc))
        real = svc._fetch
        errors = [OverflowError("x"), RuntimeError("y")]
        svc._fetch = lambda key: (_ for _ in ()).throw(errors.pop(0)) if errors else real(key)
        svc._poll()
        self.assertEqual(delays, [1, 2])
        self.assertEqual(svc.view(), VIEW)

    def test_bad_utf8_bad_or_deep_json_is_unavailable_on_every_route(self):
        fake = _Fake(self)
        svc = self.service(fake)
        bodies = (b"", b"{", b"\xff\xfe", b'\xef\xbb\xbf{"wire":1,"ok":true}', b'{"wire":1,"ok":true,"x":"\xc3"}',
                  b'{"wire":1,"ok":' + b"[" * 20 + b"true" + b"]" * 20 + b"}", adversarial.deep_json().encode(),
                  b'{"wire":2,"ok":true}', b'{"wire":1,"ok":1.5}', b"[]",
                  *(text.encode() for text in adversarial.HOSTILE_JSON))
        calls = {"/command": lambda: svc.submit(TEXT), "/view": lambda: svc._fetch(KEY),
                 "/blob": lambda: svc.upload("file", "a.txt", b"x"), "/pair": lambda: svc.pair(CODE, "Nitro")}

        def check(body):
            for path, call in calls.items():
                fake.routes[path] = (200, {}, body)
                self.assertRaises(Unavailable, call)
        adversarial.each(self, bodies, check)

    def test_every_view_field_with_a_wrong_shape_is_unavailable_only(self):
        fake = _Fake(self)
        svc = self.service(fake)
        current = [b""]
        fake.routes["/view"] = lambda seen: (200, {}, current[0])
        good = json.loads(wire.encode_view("b1", 1, VIEW))
        shapes = {
            "rows": (None, "x", {}, [{}], [1], [None], [[]]),
            "ring": (None, 1, "", "asleep", ["idle"], "IDLE"),
            "focus_label": (None, 1, ["x"], "a\u202eb", "x" * 10000, "a\x00b"),
            "mode": (None, 0, "", "loud", ["sesli"]),
            "window": (None, 1, "", "huge", ["ring"]),
            "open_cards": (None, "x", {}, ["a"], [1], ["b", "a"]),
            "link": (None, 1, "", "down", ["ok"]),
            "transcripts": (None, "x", [], [{}], [1], {}),
            "board": (None, "x", [], {"bogus": 1}, {"lanes_running": -1}),
            "remaining": ("x", [], {}, {"v": 2, "title": "", "updated": 0, "rows": []},
                          {"v": 1, "title": "", "updated": 0,
                           "rows": [{"part": "p", "work": "w", "status": "s", "tone": "normal"}] * 21}),
            "topics": (None, "x", [], {"group": "", "topics": [{"id": "a", "title": "t", "summary": "",
                                                              "current": False, "needs_you": False}] * 2}),
            "topic_switch": (None, 0, 1, "x", []),
            "recap": (None, 0, 1, "x", []),
            "draft_chips": (None, "x", {}, [], [{}], [1], [None]),
            "phone_ready": (None, 0, 1, "x", []),
            "speech": (None, "x", 1, [], {}, {"job": "A" * 32, "state": "done", "ready": 0, "error": None},
                       {"job": "a" * 32, "state": "x", "ready": 0, "error": None},
                       {"job": "a" * 32, "state": "done", "ready": 256, "error": None},
                       {"job": "a" * 32, "state": "done", "ready": True, "error": None},
                       {"job": "a" * 32, "state": "done", "ready": 0, "error": "e" * 41},
                       {"job": "a" * 32, "state": "done", "ready": 0, "error": None, "x": 1}),  # SPEAKPORT1: null or a non-speech shape
            "jobs": (None, "x", 1, [], {}, {"skipped": 0}),  # FACEJOBS1: an explicit null or a non-JOBVIEW1 value
            "speech_available": (None, 0, 1, "x", []),  # FACESPEAKBIND1A: a view flag, bool or absent
            "conveyor_requests": (None, [], "x", 1, [{"id": "x"}]),  # FACECONVCTL1: present means a non-empty canonical list
            "folded": (None, True, 1.5, -1, "x", 2**53 + 1),  # FACECILA4C: a plain int 0..MAX_SIZE or absent
            "newer": (None, True, 1.5, -1, "x", 2**53 + 1),  # FACECILA4D K72: a plain int or absent
            "proposals": (None, [], "x", 1, [{"id": "x"}]),  # REMAININGADD1: absent or a non-empty list
            "waiting": (None, True, 1.5, -1, "x", 4),  # TURNQUEUE1R: a plain int 0..3 or absent
            "remaining_ids": (None, [], "x", 1, ["A" * 16], ["a" * 15]),  # REMAININGADD1Q: absent or non-empty ids
            "dictation_available": (None, 0, 1, "x", []),  # DICTAVAIL1: a view flag, bool or absent
            "job_detail": (None, [], "x", 1, [{"id": "x"}]),  # AC3PORT1: absent or a non-empty list of exact rows
            "warm": (None, "x", 1, [], {}, {"on": True}, {"on": 1, "minutes": 5}, {"on": True, "minutes": 31},
                     {"on": False, "minutes": 5}, {"on": True, "minutes": 5, "session": "x"}),  # E1SHOW1: absent or exact
            "alert": (None, "x", 1, [], {}, {"id": "a:1"}, {"id": "a:1", "tier": "D", "text": "t", "step": "ring"},
                      {"id": "a 1", "tier": "A", "text": "t", "step": "ring"},
                      {"id": "a:1", "tier": "A", "text": "t" * 201, "step": "ring"},
                      {"id": "a:1", "tier": "A", "text": "t", "step": "voice"},
                      {"id": "a:1", "tier": "A", "text": "t", "step": "ring", "x": 1}),  # E3PORT1: absent or exact
            "sent_ids": (None, "x", 1, {}, [1], ["A" * 32], ["a" * 31], ["a" * 32] * 2,
                         ["%032x" % n for n in range(face_port.SENT_IDS + 1)]),  # NITROONCE1FIX: absent or a few ids
            "holo": (None, "x", 1, [], {}, {"kind": "text", "title": "a.md"},  # E2WIRE1: absent or the exact card
                     {"kind": "image", "title": "a", "text": "t"}, {"kind": "text", "title": "a", "text": " "},
                     {"kind": "text", "title": "a", "text": "t", "x": 1}),
            "can_start": (None, 0, 1, "x", []),  # OWNWIN1: a view flag, bool or absent
        }
        self.assertEqual(set(shapes), set(face_port.ViewModel.__slots__))
        cases = []
        for field, values in shapes.items():
            cases += [{**good, "view": {**good["view"], field: v}} for v in values]
            if field not in ("transcripts", "board", "remaining", "topics", "topic_switch", "recap",
                             "draft_chips", "phone_ready", "speech", "jobs",
                             "speech_available", "conveyor_requests", "folded", "newer", "proposals", "waiting", "remaining_ids",
                             "dictation_available", "job_detail", "warm", "alert", "sent_ids", "holo", "can_start"):  # the optional keys (FACEPORTGAP3; FACECILA4D K72 newer)
                cases.append({**good, "view": {k: v for k, v in good["view"].items() if k != field}})
        cases += [{**good, "view": {**good["view"], "extra": 1}}, {**good, "extra": 1}, {**good, "view": []},
                  {k: v for k, v in good.items() if k != "boot"}, {k: v for k, v in good.items() if k != "view"}]
        cases += [{**good, "boot": b} for b in ("", "a b", None, 1, "x" * 129)]
        cases += [{**good, "version": v} for v in (-1, None, "1", True, 2**54)]

        def check(case):
            current[0] = json.dumps(case).encode()
            self.assertRaises(Unavailable, svc._fetch, KEY)
        adversarial.each(self, cases, check)
        current[0] = json.dumps(good).encode()
        self.assertTrue(svc._fetch(KEY))  # the matrix is not vacuous: the untouched envelope parses


class PairCodeLoopbackTests(_Base):
    """PAIRCODELOCAL2: pair_code is sent only from the exact loopback literal; the server still decides."""

    def pair_code_answer(self, fake, *items):
        fake.routes = {"/command": answers(*items)}
        return self.service(fake).submit({"name": "pair_code"})

    def test_the_loopback_literal_is_the_servers(self):
        import jarvis.face.net_server as net_server
        self.assertEqual(net_client._LOOPBACK, net_server.LOOPBACK)

    def test_loopback_sends_pair_code_and_returns_the_decoded_result(self):
        fake = _Fake(self)
        good = {"code": CODE, "expires_in": 120}
        body = wire.encode_command_response(face_port.Command("pair_code"), "local", "pair_code", good)
        self.assertEqual(self.pair_code_answer(fake, (200, {}, body)), good)
        self.assertEqual(wire.decode_command(fake.seen("/command")[0]["body"]), face_port.Command("pair_code"))

    def test_a_server_local_only_refusal_is_returned_as_that_refusal(self):
        fake = _Fake(self)
        body = wire.encode_command_response(face_port.Refusal("local_only"), "remote", "pair_code")
        self.assertRefusal(self.pair_code_answer(fake, (200, {}, body)), "local_only")
        self.assertEqual(len(fake.requests), 1)

    def test_a_junk_oversized_or_malformed_result_is_a_malformed_refusal(self):
        fake = _Fake(self)
        ok = {"wire": wire.WIRE, "ok": True}
        results = [{"code": CODE}, {"code": CODE, "expires_in": 0}, {"code": CODE, "expires_in": 301},
                   {"code": CODE, "expires_in": True}, {"code": "1234567", "expires_in": 60},
                   {"code": CODE + "9", "expires_in": 60}, {"code": "abcdefgh", "expires_in": 60},
                   {"code": CODE, "expires_in": 60, "x": 1}, [CODE, 60], None]
        bodies = [json.dumps({**ok, "result": r}).encode() for r in results]
        bodies += [json.dumps(ok).encode(), b"", b"\xff\xfe", adversarial.deep_json().encode()]
        bodies += [text.encode() for text in adversarial.HOSTILE_JSON]
        bodies += [b" " * (wire.MAX_COMMAND_BYTES + 1), stream(b"x" * (wire.MAX_COMMAND_BYTES + 1))]
        adversarial.each(self, bodies, lambda body: self.assertRefusal(
            self.pair_code_answer(fake, (200, {}, body)), "malformed"))

    def test_any_over_cap_or_unparsable_content_length_is_a_malformed_refusal(self):
        fake = _Fake(self)
        lengths = ["9" * 5000, "0" * 5000 + "1", "9" * 4301, "9" * 4300, str(wire.MAX_COMMAND_BYTES + 1),
                   "1e9", "-1", "", "²"]  # header values are latin-1: wider unicode never reaches the client
        adversarial.each(self, lengths, lambda length: self.assertRefusal(
            self.pair_code_answer(fake, (200, {"Content-Length": length}, stream(b""))), "malformed"))

    def test_transport_failures_stay_unavailable_and_other_commands_are_unchanged(self):
        fake = _Fake(self)
        for status in (500, 302):
            self.assertRaises(Unavailable, self.pair_code_answer, fake, (status, {}, b""))
        fake.routes = {"/command": (200, {}, b"junk")}
        self.assertRaises(Unavailable, self.service(fake).submit, TEXT)  # non-pair commands raise as before

    def test_non_loopback_addresses_never_send_pair_code(self):
        fake = _Fake(self)
        for address in ("192.168.1.5", "10.0.0.1", "localhost", "::ffff:127.0.0.1", "127.0.0.1 "):
            with self.subTest(address=address):
                self.assertRefusal(self.refused(address, fake.port, KEY), "bad_server")
        for address in ("127.0.0.2", "100.64.0.1"):
            with self.subTest(address=address):
                svc = net_client.RemoteService(address, fake.port, KEY, opener=_Spy())
                self.assertRefusal(svc.submit({"name": "pair_code"}), "local_only")
                self.assertEqual(svc._opener.calls, [])
        self.assertEqual(fake.requests, [])

    def test_other_command_bodies_are_identical_on_loopback_and_remote(self):
        fake = _Fake(self)
        fake.routes = {"/command": (200, {}, wire.encode_command_response(face_port.Command("talk_cancel"), "remote", "x"))}
        loopback = self.service(fake)
        sent = []
        tailnet = net_client.RemoteService("100.64.0.1", fake.port, KEY)
        tailnet._post = lambda route, body, *rest: sent.append(body) or b""  # records the body, sends nothing
        for command in (TEXT, {"name": "talk_cancel"}, {"name": "set_mode", "mode": "sesli"}):
            with self.subTest(command=command["name"]):
                self.assertNotIsInstance(loopback.submit(command), face_port.Refusal)
                self.assertRaises(Unavailable, tailnet.submit, command)  # b"" decodes as malformed, as before
                self.assertEqual(sent[-1], fake.seen("/command")[-1]["body"])
        for command in ({"name": "nope"}, {"name": "send_text", "text": 1}):
            with self.subTest(command=command["name"]):
                self.assertEqual(loopback.submit(command), tailnet.submit(command))

    def test_the_code_never_appears_in_reprs_refusals_or_logs(self):
        fake = _Fake(self)
        secret = "87654321"
        good = wire.encode_command_response(face_port.Command("pair_code"), "local", "pair_code",
                                            {"code": secret, "expires_in": 60})
        junk = json.dumps({"wire": wire.WIRE, "ok": True, "result": {"code": secret, "expires_in": 999}}).encode()
        svc = self.service(fake)
        fake.routes = {"/command": answers((200, {}, good), (200, {}, junk))}
        with self.assertNoLogs(level="DEBUG"):
            self.assertEqual(svc.submit({"name": "pair_code"})["code"], secret)
            refusal = svc.submit({"name": "pair_code"})
        self.assertRefusal(refusal, "malformed")
        for text in (repr(svc), str(svc), repr(refusal), refusal.reason):
            self.assertNotIn(secret, text)


class BusyRegistryTests(unittest.TestCase):
    """DEVREGFIX2: the real server and client over loopback while another writer holds the registry."""

    def until(self, ready):
        for _ in range(3000):  # a bound, not a measure: every pass waits for a state, none asserts a duration
            if ready():
                return
            time.sleep(0.01)
        self.fail("the state never came")

    def test_a_held_registry_costs_no_key_and_no_lockout_and_the_client_goes_on_after_it(self):
        import http.client
        import tempfile

        from jarvis.face import devices, net_server
        from tests.test_face_net_server import NOW, VIEW, DeviceFake
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        busy = threading.Semaphore(0)

        class Watched(devices.Registry):
            def check(self, key, now):
                found = super().check(key, now)
                if found == devices.Refusal("registry_busy"):
                    busy.release()
                return found
        registry, now = Watched(temp.name), [NOW]
        paired = registry.pair(registry.issue_code(NOW), "phone", NOW)
        key = paired.key
        server = net_server.serve(DeviceFake((VIEW,)), registry, net_server.LOOPBACK, 0, (), None, max_connections=4,
                                  auth_delay=0, read_timeout=3, view_wait=0.01, clock=lambda: now[0],
                                  log=lambda line: None)
        self.addCleanup(server.stop)
        self.assertTrue(server.listening.wait(30))
        service = net_client.RemoteService("127.0.0.1", server.port, key, jitter=lambda delay: 0)
        self.addCleanup(service.close)

        def seen():
            try:
                return type(service.view()) is face_port.ViewModel
            except Unavailable:
                return False

        def status(bearer):
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
            try:
                conn.request("GET", "/view?since=0", headers={"Authorization": "Bearer " + bearer})
                return conn.getresponse().status
            finally:
                conn.close()
        self.until(seen)
        other = devices.Registry(temp.name)
        with mock.patch.object(devices, "LOCK_WAIT", 0.02):
            with other._locked():
                now[0] = NOW + devices.SEEN_EVERY
                for _ in range(net_server.MAX_FAILURES + 1):  # the client itself asks again and again
                    self.assertTrue(busy.acquire(timeout=60))
                self.until(lambda: not seen())  # shown as unreachable for now, never as unpaired
                self.assertEqual(status(key), 503)
                self.assertEqual((service._key, server.counts["unauthorized"]), (key, 0))
                self.assertEqual(status(key[:-1] + ("A" if key[-1] != "A" else "Q")), 401)
                self.assertEqual(server.counts["unauthorized"], 1)
            self.until(seen)
        self.assertEqual((service._key, server.counts["unauthorized"]), (key, 1))
        self.assertEqual([d.id for d in registry.list() if not d.revoked], [paired.device.id])

    def test_neg_a_removed_window_never_locks_its_own_address_out(self):  # NITROWORD1FIX2 F2
        import tempfile

        from jarvis.face import devices
        from tests.test_face_net_server import NOW, VIEW, DeviceFake
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        registry, later, waits = devices.Registry(temp.name), [0.0], []
        paired = registry.pair(registry.issue_code(NOW), "Nitro", NOW)
        server = net_server.serve(DeviceFake((VIEW,)), registry, net_server.LOOPBACK, 0, (), None, max_connections=4,
                                  auth_delay=0, read_timeout=30, view_wait=0.5, clock=lambda: NOW,
                                  monotonic=lambda: time.monotonic() + later[0], log=lambda line: None)
        self.addCleanup(server.stop)
        self.assertTrue(server.listening.wait(30))

        def clock(seconds):
            waits.append(seconds)
            later[0] += seconds
            if len(waits) == 5:  # where the old endless loop had locked this address
                service.close()
        service = net_client.RemoteService("127.0.0.1", server.port, paired.key, clock=clock)
        self.addCleanup(service.close)
        registry.revoke(paired.device.id)
        service._poll()
        for _ in range(4):  # "Yeniden dene", more often than it is allowed to ask
            getattr(service, "ask_again", lambda: None)()
            service._poll()
        self.assertEqual(server.counts["unauthorized"], 4)
        code = registry.issue_code(NOW)
        result = service.pair(code, "Nitro")
        self.assertIs(type(result), tuple, result)  # a right code is not told as a wrong one
        self.assertEqual(service._fetch(result[1]), True)

    def test_race_a_lockout_by_another_caller_ends_by_itself_and_costs_no_key(self):  # NITROWORD1FIX F2
        import http.client
        import tempfile

        from jarvis.face import devices
        from tests.test_face_net_server import NOW, VIEW, DeviceFake
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        registry, later = devices.Registry(temp.name), [0.0]
        key = registry.pair(registry.issue_code(NOW), "Nitro", NOW).key
        server = net_server.serve(DeviceFake((VIEW,)), registry, net_server.LOOPBACK, 0, (), None, max_connections=4,
                                  auth_delay=0, read_timeout=30, view_wait=0.5, clock=lambda: NOW,
                                  monotonic=lambda: time.monotonic() + later[0], log=lambda line: None)
        self.addCleanup(server.stop)
        self.assertTrue(server.listening.wait(30))
        refused, go, waits = threading.Event(), threading.Event(), []
        self.addCleanup(go.set)

        def clock(seconds):  # the wait after a refusal passes on the server's clock, when the test says so
            if seconds >= net_client.REFUSED_WAIT:
                waits.append(seconds)
                refused.set()
                go.wait(60)
                later[0] += seconds
        service = net_client.RemoteService("127.0.0.1", server.port, key, clock=clock)
        self.addCleanup(service.close)

        def state():
            try:
                answer = service.view()
            except Unavailable:
                return "down"
            return "view" if type(answer) is face_port.ViewModel else getattr(answer, "reason", "none yet")
        self.until(lambda: state() == "view")
        wrong = key[:-1] + ("A" if key[-1] != "A" else "Q")

        def locked():  # another program at this window's address; a poll taken in between starts the count again
            for _ in range(net_server.MAX_FAILURES):
                conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
                conn.request("GET", "/view?since=0", headers={"Authorization": "Bearer " + wrong})
                self.assertEqual(conn.getresponse().status, 401)
                conn.close()
            return refused.wait(1)
        self.until(locked)  # the right key is answered 401 now
        self.assertEqual((state(), service._refused_key), ("unpaired", key))
        go.set()
        self.until(lambda: state() == "view")
        self.assertEqual((service._key, waits), (key, [net_client.REFUSED_WAIT]))  # one longer wait was enough


class StaticTests(unittest.TestCase):
    def test_only_the_allowed_imports_and_no_subprocess(self):
        source = Path(net_client.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertEqual(imported, {"http.client", "threading", "time", "urllib.request",
                                    "jarvis.face.keystore", "jarvis.face.port", "jarvis.face.wire"})
        self.assertFalse(any(isinstance(n, ast.ImportFrom) for n in ast.walk(tree)))
        self.assertFalse(any(part.startswith(("talk", "brain")) for name in imported for part in name.split(".")))
        for word in ("subprocess", "project_folders", "def heartbeat", "jarvis.db", "logging", "print("):
            self.assertNotIn(word, source)


urllib_request = net_client.urllib.request

class FakeAnswer:
    """One answer of size bytes, counted: status, an optional Content-Length, read1 as http.client gives it."""

    def __init__(self, status, size=0, length=None):
        self.status, self.size, self.length, self.served, self.reads = status, size, length, 0, 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def getheader(self, name):
        return self.length if name == "Content-Length" else None

    def read1(self, n):
        self.reads += 1
        part = min(n, self.size - self.served)
        self.served += part
        return b"s" * part


class FakeOpener:
    def __init__(self, answer):
        self.answer, self.reqs = answer, []

    def open(self, request, timeout=None):
        self.reqs.append(request)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


class CutAnswer(FakeAnswer):
    """An answer with this status whose declared length is not (or is) the length of its body."""

    def __init__(self, status, body, length):
        super().__init__(status, length=str(length))
        self.left = body

    def read1(self, n):
        part, self.left = self.left[:n], self.left[n:]
        return part


class MemoryStore:
    """A keystore in memory: what connect.choose loads and clears; nothing on disk."""

    def __init__(self, port, key=KEY):
        self.key, self.port, self.cleared = keystore.DeviceKey(key), port, 0

    def load(self):
        return self.key

    def load_address(self):
        return "127.0.0.1", self.port

    def clear(self):
        self.cleared += 1
        self.key = keystore.Refusal("no key")


def body_with(**changes):
    """The bytes of a good view answer with envelope fields replaced (view= is a function on the view dict)."""
    told = json.loads(wire.encode_view("b1", 3, VIEW))
    change = changes.pop("view", None)
    if change is not None:
        told["view"] = change(told["view"])
    told.update(changes)
    return json.dumps(told).encode("utf-8")


class OtherVersionTests(_Base):  # NITROWORD1 fault 1
    def told(self, *route):
        """The args view() raises after these /view answers."""
        fake = _Fake(self)
        svc = self.service(fake, clock=lambda delay: svc.close())
        fake.routes["/view"] = answers(*route)
        svc._poll()
        with self.assertRaises(Unavailable) as caught:
            svc.view()
        self.assertTrue(caught.exception.__suppress_context__ or caught.exception.__context__ is None)
        return caught.exception.args

    def test_neg_a_cut_answer_is_still_unreachable(self):
        good = wire.encode_view("b1", 3, VIEW)
        newer = body_with(wire=wire.WIRE + 1)

        def without(field):
            told = json.loads(newer)
            del told[field]
            return json.dumps(told).encode()
        for name, data in (("half", good[:len(good) // 2]), ("last byte", good[:-1]), ("empty", b""),
                           ("newer half", newer[:-5]), ("not utf-8", b"\xff\xfe"), ("html", b"<html>x</html>"),
                           ("a list", b"[1]"), ("null", b"null"), ("no wire", b"{}"), ("wire text", b'{"wire":"2"}'),
                           ("wire true", b'{"wire":true}'), ("deep", b"[" * 100_000),
                           ("only a wire", b'{"wire":2}'), ("only an old wire", b'{"wire":0}'),
                           ("wire zero", body_with(wire=0)), ("wire below zero", body_with(wire=-1)),
                           ("view is a list", body_with(wire=2, view=lambda v: [1])),
                           ("view is null", body_with(view=lambda v: None)), ("view is a number", body_with(view=lambda v: 7)),
                           ("no boot", without("boot")), ("boot null", body_with(wire=2, boot=None)),
                           ("boot odd", body_with(wire=2, boot="a b")), ("boot number", body_with(wire=2, boot=1)),
                           ("no version", without("version")), ("version text", body_with(wire=2, version="3")),
                           ("version true", body_with(wire=2, version=True)),
                           ("version below zero", body_with(wire=2, version=-1)), ("no view", without("view"))):
            with self.subTest(name=name):
                self.assertEqual(self.told((200, {}, stream(data))), ("unreachable",))
                self.assertEqual(net_client._other_version(data), ("malformed",))  # answered, not raised

    def test_neg_a_body_shorter_than_its_length_is_unreachable_even_when_it_reads_whole(self):
        data = body_with(wire=wire.WIRE + 1)
        for length, want in ((len(data) + 9, "unreachable"), (len(data), "wire_version")):
            with self.subTest(length=length):
                svc = net_client.RemoteService("127.0.0.1", 47123, KEY, opener=FakeOpener(CutAnswer(200, data, length)),
                                               clock=lambda delay: svc.close())
                svc._poll()
                with self.assertRaises(Unavailable) as caught:
                    svc.view()
                self.assertEqual(caught.exception.args[0], want)

    def test_neg_a_server_fault_or_a_refused_connection_is_unreachable(self):
        for status in (400, 404, 500, 503):
            with self.subTest(status=status):
                self.assertEqual(self.told((status, {}, body_with(wire=wire.WIRE + 1))), ("unreachable",))

    def test_a_newer_view_is_told_as_another_version(self):
        gone = sorted(set(face_port.ViewModel.__slots__) - wire._OPTIONAL)[0]

        def without(view):
            return {k: v for k, v in view.items() if k != gone}
        for name, data, older in (
                ("new field", body_with(view=lambda v: {**v, "field_of_tomorrow": 1}), "here"),
                ("higher wire", body_with(wire=wire.WIRE + 1), "here"),
                ("missing field", body_with(view=without), "there"),
                ("one more and one less", body_with(view=lambda v: {**without(v), "field_of_tomorrow": 1}), ""),
                ("same fields and an unknown value", body_with(view=lambda v: {**v, "ring": 7}), "")):
            with self.subTest(name=name):
                self.assertEqual(self.told((200, {}, data)), ("wire_version", older))
        older = body_with()
        with mock.patch.object(wire, "WIRE", wire.WIRE + 1):  # this window after the next change of the wire
            self.assertEqual(self.told((200, {}, older)), ("wire_version", "there"))

    def test_a_later_failure_replaces_the_version_and_a_good_view_ends_it(self):
        fake = _Fake(self)
        svc = self.service(fake, clock=lambda delay: seen.append(self.why(svc)))
        seen = []
        fake.routes["/view"] = answers((200, {}, body_with(wire=wire.WIRE + 1)), (500, {}, b""),
                                       (200, {}, wire.encode_view("b", 1, VIEW)), self.closer(svc))
        svc._poll()
        self.assertEqual(seen, [("wire_version", "here"), ("unreachable",)])
        self.assertEqual(svc.view(), VIEW)

    def why(self, svc):
        with mock.patch.object(svc, "_thread", threading.current_thread()):
            try:
                return svc.view()
            except Unavailable as exc:
                return exc.args

    UNKNOWN = wire.encode_command_response(face_port.Refusal("unknown command"), "remote", "send_text")

    def test_an_unknown_command_is_told_as_another_version(self):
        fake = _Fake(self)
        svc = self.service(fake)
        self.assertEqual(face_port.validate({"name": "x"}, None, "local"), face_port.Refusal("unknown command"))
        fake.routes["/command"] = (400, {}, self.UNKNOWN)
        with self.assertRaises(Unavailable) as caught:
            svc.submit(TEXT)
        self.assertEqual(caught.exception.args, ("wire_version", ""))

    def test_neg_a_400_without_the_services_own_refusal_tells_no_version(self):
        fake = _Fake(self)
        svc = self.service(fake)
        busy = wire.encode_command_response(face_port.Refusal("busy"), "remote", "send_text")
        good = wire.encode_command_response(face_port.Command("send_text", text="x"), "remote", "send_text")
        for name, body in (("empty, as today's service answers", b""), ("another refusal", busy), ("accepted", good),
                           ("html", b"<html>unknown command</html>"), ("text", b"unknown command"),
                           ("reason as a list", b'{"wire":1,"refused":["unknown command"]}'),
                           ("no wire", b'{"refused":"unknown command"}'), ("half", self.UNKNOWN[:-2])):
            fake.routes["/command"] = (400, {}, body)
            with self.subTest(name=name), self.assertRaises(Unavailable) as caught:
                svc.submit(TEXT)
            self.assertEqual(caught.exception.args, ("status",))

    def test_neg_only_a_command_and_only_a_400_say_another_version(self):
        fake = _Fake(self)
        svc = self.service(fake)
        for status in (404, 500, 503):
            fake.routes["/command"] = (status, {}, self.UNKNOWN)
            with self.subTest(status=status), self.assertRaises(Unavailable) as caught:
                svc.submit(TEXT)
            self.assertEqual(caught.exception.args, ("status",))
        with mock.patch.object(svc, "_call", return_value=(400, self.UNKNOWN)), \
                self.assertRaises(Unavailable) as caught:
            svc._post("/upload", b"x", "application/octet-stream", KEY)
        self.assertEqual(caught.exception.args, ("status",))

    def test_neg_a_cut_answer_is_no_refusal_and_no_version_on_any_route(self):
        calls = (("submit", lambda svc: svc.submit(TEXT)), ("pair", lambda svc: svc.pair(CODE, "Nitro")),
                 ("pair code", lambda svc: svc.submit({"name": "pair_code"})),
                 ("upload", lambda svc: svc.upload("file", "a.txt", b"x")),
                 ("speech", lambda svc: svc.fetch_speech("a" * 32, 0)), ("output", lambda svc: svc.fetch_output("a" * 32)),
                 ("view", lambda svc: svc._fetch(KEY)))
        for name, call in calls:
            for status, body in ((401, b""), (401, b"x"), (400, self.UNKNOWN), (200, b"x"), (204, b"")):
                with self.subTest(call=name, status=status, body=len(body)):
                    svc = net_client.RemoteService("127.0.0.1", 47123, KEY,
                                                   opener=FakeOpener(CutAnswer(status, body, len(body) + 1)))
                    try:
                        outcome = call(svc)
                    except Unavailable as exc:
                        outcome = face_port.Refusal(exc.args[0])
                    self.assertRefusal(outcome, "unreachable")
                    self.assertEqual((svc._key, svc._refused_key), (KEY, None))


class RemovedWindowTests(_Base):  # NITROWORD1 fault 3; NITROWORD1FIX: a 401 never costs the stored key
    GOOD = (200, {}, wire.encode_view("b", 1, VIEW))
    NO = (401, {}, b"")

    def chosen(self, fake, store):
        """What the window opens with; its poll ends at the first wait, so a refusal stays as it is."""
        choice = connect.choose(store, net_client.RemoteService, lambda: None)
        self.assertEqual(choice.mode, "remote")
        self.addCleanup(choice.service.close)
        choice.service._sleep = lambda delay: choice.service.close()
        return choice

    def kept(self, store, key=KEY):
        self.assertEqual((store.cleared, store.load().reveal() == key), (0, True))

    def test_neg_no_401_ever_clears_the_stored_key(self):
        calls = (("submit", "/command", lambda svc: svc.submit(TEXT)),
                 ("pair code", "/command", lambda svc: svc.submit({"name": "pair_code"})),
                 ("upload", "/blob", lambda svc: svc.upload("file", "a.txt", b"x")),
                 ("speech", "/blob/out/speech/%s/0" % ("a" * 32), lambda svc: svc.fetch_speech("a" * 32, 0)),
                 ("output", "/blob/out/output/%s/0" % ("a" * 32), lambda svc: svc.fetch_output("a" * 32)),
                 ("view", "/view", lambda svc: svc._poll()))
        for name, path, call in calls:
            for before in ((), (self.GOOD,)):  # the first 401 of a session, and one after an accepted view
                with self.subTest(call=name, accepted=len(before)):
                    fake = _Fake(self)
                    store = MemoryStore(fake.port)
                    svc = self.chosen(fake, store).service
                    if before:
                        self.assertTrue(self.fetched(fake, svc))
                    fake.routes[path] = self.NO
                    call(svc)
                    svc.close()
                    self.assertRefusal(svc.view(), "unpaired")
                    self.assertEqual(repr(svc)[-13:], "paired=False)")
                    self.kept(store)
                    self.assertEqual((svc._key, svc._refused_key), (None, KEY))

    def fetched(self, fake, svc):
        fake.routes["/view"] = self.GOOD
        return svc._fetch(KEY)

    def test_neg_another_key_is_never_cleared(self):
        fake = _Fake(self)
        store = MemoryStore(fake.port)
        svc = self.chosen(fake, store).service
        store.key = keystore.DeviceKey(KEY2)  # another window paired again in between
        fake.routes["/view"] = answers(self.GOOD, self.NO)
        svc._poll()
        self.assertRefusal(svc.view(), "unpaired")
        self.kept(store, KEY2)

    def test_a_later_accepted_answer_ends_the_refusal_by_itself(self):
        for name, last in (("a view", self.GOOD), ("no change", (204, {}, b""))):
            with self.subTest(name=name):
                fake, told = _Fake(self), []
                store = MemoryStore(fake.port)
                svc = self.chosen(fake, store).service
                svc._sleep = lambda delay: told.append(OtherVersionTests.why(self, svc))
                fake.routes["/view"] = answers(self.GOOD, self.NO, self.NO, last, self.closer(svc))
                svc._poll()
                self.assertEqual(told, [face_port.Refusal("unpaired")] * 2)
                self.assertEqual(svc.view(), VIEW)
                self.kept(store)

    def test_neg_a_failure_between_two_refusals_does_not_end_them(self):
        fake, told = _Fake(self), []
        svc = self.chosen(fake, MemoryStore(fake.port)).service
        svc._sleep = lambda delay: told.append(OtherVersionTests.why(self, svc)) or len(told) < 3 or svc.close()
        fake.routes["/view"] = answers(self.NO, (500, {}, b""), (200, {}, b"x"))
        svc._poll()
        self.assertEqual(told, [face_port.Refusal("unpaired")] * 3)

    def test_an_accepted_view_of_another_version_ends_the_refusal_too(self):
        fake, told = _Fake(self), []
        svc = self.chosen(fake, MemoryStore(fake.port)).service
        svc._sleep = lambda delay: told.append(OtherVersionTests.why(self, svc)) or len(told) < 2 or svc.close()
        fake.routes["/view"] = answers(self.NO, (200, {}, body_with(wire=9)))
        svc._poll()
        self.assertEqual(told[0], face_port.Refusal("unpaired"))
        self.assertEqual(told[1][:1], ("wire_version",))  # the key is good: pairing again is not the answer
        self.assertEqual((svc._key, svc._refused_key), (KEY, None))

    def test_neg_only_the_poll_sends_a_refused_key(self):
        fake = _Fake(self)
        svc = self.chosen(fake, MemoryStore(fake.port)).service
        fake.routes["/view"] = self.NO
        svc._poll()
        for outcome in (svc.submit(TEXT), svc.submit({"name": "pair_code"}), svc.upload("file", "a.txt", b"x"),
                        svc.fetch_speech("a" * 32, 0), svc.fetch_output("a" * 32)):
            self.assertRefusal(outcome, "unpaired")
        self.assertEqual([seen["path"] for seen in fake.requests], ["/view"])

    def test_neg_race_a_late_401_for_the_old_key_keeps_the_key_a_pairing_just_stored(self):
        fake = _Fake(self)
        store = MemoryStore(fake.port)
        svc = self.chosen(fake, store).service
        svc._sleep = lambda delay: None
        fake.routes["/pair"] = (200, {}, wire.encode_pair_response("dev1", KEY2))

        def late(seen):  # the old key's long poll is open while the pairing runs to its end
            svc.pair(CODE, "Nitro")
            store.key = keystore.DeviceKey(KEY2)
            told.append(OtherVersionTests.why(self, svc))
            return 401, {}, b""
        told = []
        fake.routes["/view"] = answers(self.GOOD, late, self.GOOD, self.closer(svc))
        svc._poll()
        self.assertEqual((told, svc.view()), ([None], VIEW))  # nothing yet: the old key's view is not shown
        self.kept(store, KEY2)
        self.assertEqual(auth(fake.seen("/view")[-1]), ["Bearer " + KEY2])

    def test_neg_race_a_late_good_answer_to_the_old_key_does_not_end_the_refusal_of_the_new_one(self):
        fake, told = _Fake(self), []
        svc = self.chosen(fake, MemoryStore(fake.port)).service

        def late(seen):  # answered to the old key while the new one is already refused
            svc.take_key(KEY2)
            svc._unpair(KEY2)
            return self.GOOD

        def then(seen):
            told.append(OtherVersionTests.why(self, svc))
            return self.closer(svc)(seen)
        fake.routes["/view"] = answers(late, then)
        svc._poll()
        self.assertEqual(told, [face_port.Refusal("unpaired")])

    def test_neg_the_key_is_in_no_text(self):
        fake, err = _Fake(self), io.StringIO()
        store = MemoryStore(fake.port)
        told = []
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(err):
            svc = self.chosen(fake, store).service
            svc._sleep = lambda delay: told.append(OtherVersionTests.why(self, svc)) or len(told) < 4 or svc.close()
            echo = body_with(wire=2, boot=KEY, view=lambda v: {**v, KEY: KEY})
            fake.routes["/view"] = answers((200, {}, echo), (200, {}, KEY.encode()), self.GOOD, (401, {}, KEY.encode()))
            fake.routes["/command"] = (400, {}, KEY.encode())
            try:
                svc.submit(TEXT)
            except Unavailable:
                told.append(traceback.format_exc())
            svc._poll()
            told += [svc.view(), svc, vars(svc)["_failure"], svc.pair_over("127.0.0.1", 1, KEY, KEY)]
        self.assertRefusal(svc.view(), "unpaired")
        self.kept(store)
        self.assertNotIn(KEY, repr(told) + str(told) + err.getvalue())

    def test_a_removed_window_is_told_and_offers_pairing_again(self):
        fake = _Fake(self)
        store = MemoryStore(fake.port)
        fake.routes["/view"] = self.NO
        for start in ("the day it was removed", "every later start"):
            with self.subTest(start=start):
                svc = self.chosen(fake, store).service
                svc._poll()
                self.assertRefusal(svc.view(), "unpaired")
                self.assertRefusal(svc.submit(TEXT), "unpaired")
                self.kept(store)
        with mock.patch.object(svc, "pairing", return_value="paired") as over:
            self.assertEqual(svc.pair_over("127.0.0.1", fake.port, CODE, "Nitro"), "paired")
        over.assert_called_once_with("127.0.0.1", fake.port, CODE, "Nitro")

    def test_neg_a_key_in_use_is_not_paired_over(self):
        fake = _Fake(self)
        svc = self.chosen(fake, MemoryStore(fake.port)).service
        with mock.patch.object(svc, "pairing") as over:
            self.assertRefusal(svc.pair_over("127.0.0.1", fake.port, CODE, "Nitro"), "unavailable")
        over.assert_not_called()
        svc._unpair(KEY)
        svc.pairing = None  # a service that connect.choose did not make
        self.assertRefusal(svc.pair_over("127.0.0.1", fake.port, CODE, "Nitro"), "unavailable")

    def test_neg_an_odd_key_is_not_taken(self):
        svc = self.service(_Fake(self))
        svc._unpair(KEY)
        for key in ("short", KEY + " ", None, 7, KEY.encode()):
            svc.take_key(key)
            self.assertEqual((svc._key, svc._refused_key), (None, KEY))


class FetchOutputTests(unittest.TestCase):
    """CHATFILEGATE1: fetch_output is one capped GET of this device's own output job; no network here."""

    JOB = "0123456789abcdef" * 2

    def client(self, answer, key=KEY):
        opener = FakeOpener(answer)
        return net_client.RemoteService("127.0.0.1", 47123, key, opener=opener), opener

    def test_bad_job_refused_before_any_request(self):
        svc, opener = self.client(FakeAnswer(200, 3))
        bad = ("0" * 31, "0" * 33, "A" * 32, "0" * 31 + "\n", "\uff10" * 32, "../" + "0" * 29, "", b"0" * 32, None, 7)
        for job in bad + tuple(adversarial.HOSTILE_TEXT):
            with self.subTest(job=repr(job)[:40]):
                self.assertEqual(svc.fetch_output(job), face_port.Refusal("malformed"))

        class Job(str):
            pass

        self.assertEqual(svc.fetch_output(Job(self.JOB)), face_port.Refusal("malformed"))
        self.assertEqual(opener.reqs, [])

    def test_unpaired_sends_nothing(self):
        svc, opener = self.client(FakeAnswer(200, 3), key=None)
        self.assertEqual(svc.fetch_output(self.JOB), face_port.Refusal("unpaired"))
        self.assertEqual(opener.reqs, [])

    def test_client_stops_at_cap(self):
        cap = net_client.MAX_OUTPUT_BYTES
        self.assertEqual(cap, 2 * 1024 * 1024)
        told = FakeAnswer(200, cap + 1, str(cap + 1))
        svc, opener = self.client(told)
        self.assertEqual(svc.fetch_output(self.JOB), face_port.Refusal("too_large"))
        self.assertEqual((told.reads, len(opener.reqs)), (0, 1))
        for size in (cap + 1, cap * 4):  # no Content-Length: the read itself stops
            with self.subTest(size=size):
                streamed = FakeAnswer(200, size)
                svc, opener = self.client(streamed)
                self.assertEqual(svc.fetch_output(self.JOB), face_port.Refusal("too_large"))
                self.assertLessEqual(streamed.served, cap + net_client._CHUNK)
                self.assertEqual(len(opener.reqs), 1)
        svc, _opener = self.client(FakeAnswer(200, cap, str(cap)))
        self.assertEqual(len(svc.fetch_output(self.JOB)), cap)

    def test_every_refusal_is_typed_and_never_retried(self):
        for status, reason in ((404, "gone"), (410, "gone"), (409, "not_ready"), (429, "busy"), (500, "status"), (302, "status")):
            with self.subTest(status=status):
                svc, opener = self.client(FakeAnswer(status))
                self.assertEqual(svc.fetch_output(self.JOB), face_port.Refusal(reason))
                self.assertEqual(len(opener.reqs), 1)
        for exc in (OSError("C:/gizli"), RuntimeError("C:/gizli")):
            with self.subTest(exc=type(exc).__name__):
                svc, opener = self.client(exc)
                self.assertEqual(svc.fetch_output(self.JOB), face_port.Refusal("unreachable"))
                self.assertEqual(len(opener.reqs), 1)

    def test_an_error_below_the_call_is_a_refusal_not_a_raise(self):
        for exc in (RuntimeError("C:/gizli"), net_client.ServiceUnavailable(), net_client.ServiceUnavailable(5)):
            with self.subTest(exc=repr(exc)):
                svc, _opener = self.client(FakeAnswer(200, 3))
                svc._call = mock.Mock(side_effect=exc)
                self.assertEqual(svc.fetch_output(self.JOB), face_port.Refusal("unreachable"))
                svc._call.assert_called_once()

    def test_401_unpairs(self):
        svc, opener = self.client(FakeAnswer(401))
        self.assertIsInstance(svc.fetch_output(self.JOB), face_port.Refusal)
        self.assertEqual(svc.fetch_output(self.JOB), face_port.Refusal("unpaired"))
        self.assertEqual(len(opener.reqs), 1)

    def test_one_get_of_the_output_path_with_the_key(self):
        svc, opener = self.client(FakeAnswer(200, 5, "5"))
        self.assertEqual(svc.fetch_output(self.JOB), b"sssss")
        (request,) = opener.reqs
        self.assertEqual((request.get_method(), request.selector), ("GET", "/blob/out/output/%s/0" % self.JOB))
        self.assertIn(KEY, " ".join(request.headers.values()))

    def test_a_body_that_is_not_its_declared_length_is_refused(self):
        for size, length in ((5, "100"), (5, "6"), (0, "1"), (5, "4"), (5, "0"), (5, "05000"), (5, None), (0, None)):
            with self.subTest(size=size, length=length):
                svc, opener = self.client(FakeAnswer(200, size, length))
                self.assertEqual(svc.fetch_output(self.JOB), face_port.Refusal("unreachable"))
                self.assertEqual(len(opener.reqs), 1)
        for size, length in ((5, "5"), (5, "0005"), (0, "0")):
            with self.subTest(size=size, length=length, good=True):
                svc, _opener = self.client(FakeAnswer(200, size, length))
                self.assertEqual(svc.fetch_output(self.JOB), b"s" * size)

    def test_a_cut_off_download_over_a_real_socket_is_refused(self):
        def chunks(*parts):
            return lambda out: out.write(b"".join(b"%x\r\n%s\r\n" % (len(p), p) for p in parts))

        fake = _Fake(self)
        svc = net_client.RemoteService("127.0.0.1", fake.port, KEY)
        self.addCleanup(svc.close)
        route = "/blob/out/output/%s/0" % self.JOB
        big = b"x" * (net_client._CHUNK + 1)
        chunked = {"Transfer-Encoding": "chunked"}
        cases = {"early close": ({"Content-Length": "100"}, stream(b"hello")),
                 "one byte short": ({"Content-Length": "6"}, stream(b"hello")),
                 "short after a full chunk": ({"Content-Length": str(len(big) + 1)}, stream(big)),
                 "nothing sent": ({"Content-Length": "5"}, stream(b"")),
                 "no length": ({}, stream(b"hello")),
                 "chunked, whole, no length": (chunked, chunks(b"hello", b"")),
                 "chunked, cut": (chunked, chunks(b"hello"))}
        for name, (headers, body) in cases.items():
            with self.subTest(name=name):
                fake.routes[route] = (200, headers, body)
                self.assertEqual(svc.fetch_output(self.JOB), face_port.Refusal("unreachable"))
        for body in (b"hello", big, b""):
            with self.subTest(size=len(body)):
                fake.routes[route] = (200, {}, body)
                self.assertEqual(svc.fetch_output(self.JOB), body)
        self.assertEqual(len(fake.seen(route)), len(cases) + 3)  # one GET each, no retry

    def test_speech_and_refused_answers_need_no_length(self):  # only a 200 output body is compared
        svc, _opener = self.client(FakeAnswer(200, 5))
        self.assertEqual(svc.fetch_speech(self.JOB, 0), b"sssss")
        svc, _opener = self.client(FakeAnswer(404, 5))
        self.assertEqual(svc.fetch_output(self.JOB), face_port.Refusal("gone"))
        svc, _opener = self.client(FakeAnswer(404, 5, "100"))  # NITROWORD1FIX F6: a cut 404 is no answer
        self.assertEqual(svc.fetch_output(self.JOB), face_port.Refusal("unreachable"))


if __name__ == "__main__":
    unittest.main()


class BareUnavailableTests(unittest.TestCase):  # SPEAKPOL1: no except site reads a missing or non-str reason
    BARE = ((), (5,), (None,), ("",), (b"malformed",))

    def service(self):
        return net_client.RemoteService("127.0.0.1", 8765, KEY, opener=_Spy())

    def test_pair_code_site(self):  # negative 4
        for args in self.BARE:
            with self.subTest(args=args):
                svc = self.service()
                svc._post = mock.Mock(side_effect=net_client.ServiceUnavailable(*args))
                self.assertEqual(svc.submit({"name": "pair_code"}), face_port.Refusal("unreachable"))
                svc._post.assert_called_once()
        svc = self.service()
        svc._post = mock.Mock(side_effect=net_client.ServiceUnavailable("too_large"))
        self.assertEqual(svc.submit({"name": "pair_code"}), face_port.Refusal("malformed"))  # unchanged

    def test_fetch_speech_site(self):  # negative 4
        for args in self.BARE:
            with self.subTest(args=args):
                svc = self.service()
                svc._call = mock.Mock(side_effect=net_client.ServiceUnavailable(*args))
                self.assertEqual(svc.fetch_speech("a" * 32, 0), face_port.Refusal("unreachable"))
                svc._call.assert_called_once()
        svc = self.service()
        svc._call = mock.Mock(side_effect=net_client.ServiceUnavailable("slow"))
        self.assertEqual(svc.fetch_speech("a" * 32, 0), face_port.Refusal("slow"))  # unchanged

    def test_why_reads_only_a_non_empty_str(self):  # the shared guard both sites use
        each = [(net_client.ServiceUnavailable(*args), None) for args in self.BARE]
        each += [(net_client.ServiceUnavailable("x", 1), "x")]
        for exc, want in each:
            with self.subTest(args=exc.args):
                self.assertEqual(net_client._why(exc), want)


ONCE = {"name": "send_text", "text": "kay\u0131p", "send_id": "a" * 32}
DONE = wire.encode_command_response(face_port.Command("send_text", text="x"), "remote", "send_text")


class SendIdTests(_Base):  # NITROONCE1: the id goes out, and an older service that refuses it still gets the text
    def ids(self, fake):
        """The send_id of each /command that went out, or None where the field was left out."""
        return [json.loads(seen["body"])["fields"].get("send_id") for seen in fake.seen("/command")]

    def old(self, seen):
        return (400, {}, b"") if b"send_id" in seen["body"] else (200, {}, DONE)

    def test_the_id_goes_out_with_the_text(self):
        fake = _Fake(self)
        svc = self.service(fake)
        fake.routes["/command"] = (200, {}, DONE)
        svc.submit(ONCE), svc.submit(ONCE), svc.submit(TEXT)
        self.assertEqual(self.ids(fake), ["a" * 32, "a" * 32, None])
        self.assertIs(net_client.RemoteService.takes_send_id, True)

    def seen_view(self, fake, svc, boot="b1", sent_ids=None):
        """The window has read one view: of an older service (no sent_ids) or of one that tells the ids."""
        view = face_port.ViewModel(**{**{s: getattr(VIEW, s) for s in face_port.ViewModel.__slots__}, "sent_ids": sent_ids})
        fake.routes["/view"] = (200, {}, wire.encode_view(boot, 1, view))
        svc._fetch(KEY)

    def test_an_older_service_known_by_its_view_gets_no_id_from_the_first_send_on(self):
        fake = _Fake(self)
        svc = self.service(fake)
        self.seen_view(fake, svc)
        fake.routes["/command"] = self.old
        for _ in range(2):
            self.assertIs(type(svc.submit(ONCE)), face_port.Command)
        self.assertEqual(self.ids(fake), [None, None])
        heads = {k.lower(): v for k, v in fake.seen("/view")[0]["headers"].items()}
        self.assertEqual(heads.get("x-face-sends"), "1")  # the field is asked for
        self.assertEqual(heads.get("x-face-starts"), "1")  # OWNWIN1: so is can_start
        self.assertEqual(heads.get("x-face-pictures"), "1")  # ASIMAGE2: and as_picture

    def test_neg_no_answer_to_a_post_is_sent_again_or_takes_the_id_off(self):
        for status in (400, 401, 404, 409, 429, 500, 503):  # CDX F2: a 400 may come from the transport
            with self.subTest(status=status):
                fake = _Fake(self)
                svc = self.service(fake)
                fake.routes["/command"] = (status, {}, b"")
                try:
                    self.assertRefusal(svc.submit(ONCE), "unpaired")
                except Unavailable:
                    self.assertNotEqual(status, 401)
                self.assertEqual(self.ids(fake), ["a" * 32])

    def test_neg_a_lost_answer_is_not_sent_again_by_itself(self):
        def cut(seen):
            raise OSError("reset")
        fake = _Fake(self)
        svc = self.service(fake)
        fake.routes["/command"] = cut
        self.assertRaises(Unavailable, svc.submit, ONCE)
        self.assertEqual(self.ids(fake), ["a" * 32])

    def test_neg_a_400_after_a_lost_answer_keeps_the_id_for_every_further_press(self):
        answers_ = [OSError("reset"), (400, {}, b""), (400, {}, b""), (200, {}, DONE)]  # CDX F2: the slow-sender 400

        def line(seen):
            got = answers_.pop(0)
            if type(got) is OSError:
                raise got
            return got
        fake = _Fake(self)
        svc = self.service(fake)
        self.seen_view(fake, svc, sent_ids=())
        fake.routes["/command"] = line
        for _ in range(3):
            self.assertRaises(Unavailable, svc.submit, ONCE)
        self.assertIs(type(svc.submit(ONCE)), face_port.Command)
        self.assertEqual(self.ids(fake), ["a" * 32] * 4)

    def test_only_the_view_of_this_boot_says_whether_the_id_goes_out(self):
        fake = _Fake(self)
        svc = self.service(fake)
        fake.routes["/command"] = (400, {}, b"")  # CDX F6: a refused post, bare or not, tells nothing about the service
        for boot, tells, sent in (("b1", None, None), ("b2", (), "a" * 32), ("b3", None, None), ("b4", ("b" * 32,), "a" * 32)):
            self.seen_view(fake, svc, boot, tells)
            before = len(self.ids(fake))
            self.assertRaises(Unavailable, svc.submit, ONCE)
            self.assertEqual(self.ids(fake)[before:], [sent])  # CDX F4: nothing an earlier boot answered stays


class LockedCodeTests(_Base):  # NITROONCE1: a locked address is told apart from a wrong code
    def test_a_locked_address_is_told_the_minutes(self):
        fake = _Fake(self)
        svc = self.service(fake, key=None)
        for minutes in (1, 5, wire.MAX_LOCK_MINUTES):
            fake.routes["/pair"] = (429, {}, wire.encode_pair_locked(minutes))
            self.assertRefusal(svc.pair(CODE, "Nitro"), "locked:%d" % minutes)
        self.assertRefusal(svc.view(), "unpaired")

    def test_neg_an_odd_answer_is_no_lock_and_no_wrong_code(self):
        fake = _Fake(self)
        svc = self.service(fake, key=None)
        for status, body in ((429, b""), (429, b"{}"), (429, b'{"wire":1,"locked":0}'), (429, b'{"wire":1,"locked":true}'),
                             (400, b""), (500, b""), (503, wire.encode_pair_locked(5))):
            with self.subTest(status=status, body=body):
                fake.routes["/pair"] = (status, {}, body)
                with self.assertRaises(Unavailable) as caught:
                    svc.pair(CODE, "Nitro")
                self.assertEqual(str(caught.exception), "malformed" if status == 429 else "status")


class PairAgainTests(_Base):  # PK5NET1: a pairing over a refused key starts clean and the asks stay below the lockout
    def asked(self, svc):
        """The window's timer once, with the poll it starts run to its end."""
        answer = svc.view()
        poll = svc._thread
        if poll is not None:
            poll.join(30)
            self.assertFalse(poll.is_alive())
        return answer

    def restarted(self, fake, kept, waits, key=KEY):
        """A window opened anew over the store that holds kept[-1]."""
        svc = self.service(fake, key=key, clock=lambda delay: waits.append(delay) or len(waits) > 10 and svc.close())
        svc.keep = kept.append
        if kept:
            svc.recall(kept[-1])
        return svc

    def test_new_key_never_shows_the_old_view(self):
        fake, hold = _Fake(self), threading.Event()
        self.addCleanup(hold.set)
        svc = self.service(fake, clock=lambda delay: svc.close())
        fake.routes["/view"] = answers((200, {}, wire.encode_view("b1", 3, VIEW)), (401, {}, b""))
        svc._poll()
        self.assertEqual((svc._view, svc._refused_key), (VIEW, KEY))
        svc = self.service(fake)
        svc._view, svc._boot, svc._version = VIEW, "b1", 3
        svc.take_key(KEY2)
        fake.routes["/view"] = held(hold)
        self.assertIsNone(svc.view())  # as before the first answer, not the view of the old pairing
        fake.wait("/view", 3)
        self.assertEqual(wire.parse_view_query(fake.seen("/view")[-1]["query"]), (0, None))

    def test_restart_with_a_refused_key_does_not_ask_again(self):
        fake, kept, waits = _Fake(self), [], []
        fake.routes["/view"] = (401, {}, b"")
        svc = self.restarted(fake, kept, waits)
        self.assertRefusal(self.asked(svc) or self.asked(svc), "unpaired")
        self.assertEqual((len(fake.seen("/view")), waits), (3, [330, 660]))
        for _ in range(5):
            svc = self.restarted(fake, kept, waits)
            self.assertRefusal(self.asked(svc), "unpaired")
        self.assertEqual(len(fake.seen("/view")), 3)
        self.assertIs(svc.can_ask_again(), True)
        for _ in range(3):  # the button's one ask is counted over the restarts too
            svc.ask_again()
            self.asked(svc)
            svc = self.restarted(fake, kept, waits)
        self.assertEqual(len(fake.seen("/view")), net_client.REFUSED_MOST)
        self.assertLess(net_client.REFUSED_MOST, net_server.MAX_FAILURES)
        self.assertIs(svc.can_ask_again(), False)
        self.assertFalse([text for text in kept if KEY in text])

    def test_neg_a_restart_after_one_refusal_waits_before_it_asks(self):
        fake, kept = _Fake(self), []
        fake.routes["/view"] = (401, {}, b"")
        first = self.service(fake, clock=lambda delay: first.close())
        first.keep = kept.append
        first._poll()
        self.assertEqual(len(fake.seen("/view")), 1)
        asked = []
        svc = self.service(fake, clock=lambda delay: asked.append((delay, len(fake.seen("/view")))) or svc.close())
        svc.recall(kept[-1])
        svc._poll()
        self.assertEqual((asked, len(fake.seen("/view"))), ([(330, 1)], 1))
        svc = self.service(fake, clock=lambda delay: svc.close())
        svc.recall(kept[-1])
        svc.ask_again()  # the button does not wait
        svc._poll()
        self.assertEqual(len(fake.seen("/view")), 2)

    def test_a_new_pairing_ends_the_wait_of_a_restart(self):
        fake, waits = _Fake(self), []
        svc = self.restarted(fake, [net_client._mark(KEY, 1)], waits)
        svc.take_key(KEY2)
        fake.routes["/view"] = self.closer(svc)
        svc._poll()
        self.assertEqual((waits, [auth(seen) for seen in fake.seen("/view")]), ([], [["Bearer " + KEY2]]))

    def test_neg_a_mark_of_another_key_or_no_mark_counts_nothing(self):
        good = net_client._mark(KEY, 3)
        adversarial.each(self, ("", None, 7, b"x", good.encode(), good + "0", good + " ", good[:-1] + "-1", good[:-1] + "0",
                                good[:-1] + "9" * 5000, good[:-1] + "\u0663", "\ud800", net_client._mark(KEY2, 3), [good]),
                         lambda text: self.assertEqual(self.recalled(text), (KEY, None, 0)))
        self.assertEqual(self.recalled(good), (None, KEY, 3))
        self.assertEqual(self.recalled(good, key=None), (None, None, 0))

    def recalled(self, text, key=KEY):
        svc = net_client.RemoteService("127.0.0.1", 8765, key)
        svc.recall(text)
        return svc._key, svc._refused_key, svc._refusals

    def test_neg_more_refusals_than_asks_are_kept_as_used_up(self):
        kept = []
        svc = self.restarted(_Fake(self), kept, [])
        for _ in range(net_client.REFUSED_MOST + 2):  # commands on their way are refused beside the poll
            svc._unpair(KEY)
        self.assertEqual(self.recalled(kept[-1]), (None, KEY, net_client.REFUSED_MOST))

    def test_an_accepted_key_empties_the_mark(self):
        fake, kept = _Fake(self), [net_client._mark(KEY, 3)]
        svc = self.restarted(fake, kept, [])
        fake.routes["/view"] = answers((200, {}, wire.encode_view("b", 1, VIEW)), self.closer(svc))
        svc.ask_again()
        self.asked(svc)
        self.assertEqual((kept[1:], svc._key), ([""], KEY))  # written once, not at each answer

    def test_only_an_accepted_key_empties_a_mark_that_could_not_be_read(self):
        good = (200, {}, wire.encode_view("b", 1, VIEW))
        for name, first, mark, written in (("accepted", good, None, [""]), ("no mark", good, "", []),
                                           ("failed", (503, {}, b""), None, [])):
            with self.subTest(answer=name):
                fake, kept = _Fake(self), []
                svc = self.service(fake, clock=lambda delay: svc.close())
                svc.keep = kept.append
                svc.recall(mark)
                fake.routes["/view"] = answers(first, self.closer(svc))
                svc._poll()
                self.assertEqual(kept, written)  # once, not at each answer

    def test_neg_a_mark_that_cannot_be_kept_is_tried_again_and_never_raises(self):
        for name, fail in (("raises", mock.Mock(side_effect=OSError)), ("refused", mock.Mock(return_value=7))):
            with self.subTest(keep=name):
                svc = net_client.RemoteService("127.0.0.1", 8765, KEY)
                svc.keep = fail
                self.assertRefusal(svc._unpair(KEY), "unpaired")
                svc.keep = mock.Mock(return_value=None)
                svc._remember()
                svc.keep.assert_called_once_with(net_client._mark(KEY, 1))

    def test_neg_race_two_refusals_at_once_leave_the_higher_count_in_the_store(self):
        svc = net_client.RemoteService("127.0.0.1", 8765, KEY)
        kept, writing, go = [], threading.Event(), threading.Event()

        def keep(text):
            if not writing.is_set():  # the first write is slow
                writing.set()
                go.wait(10)
            kept.append(text)
        svc.keep = keep
        threads = [threading.Thread(target=svc._unpair, args=(KEY,), daemon=True) for _ in range(2)]
        threads[0].start()
        self.assertTrue(writing.wait(10))
        threads[1].start()
        end = time.monotonic() + 10
        while svc._refusals < 2 and time.monotonic() < end:
            time.sleep(0.01)
        threads[1].join(0.2)  # without the order the second write would be done here, before the first
        go.set()
        for thread in threads:
            thread.join(10)
        self.assertEqual(kept[-1], net_client._mark(KEY, 2))

    def test_old_key_poll_does_not_fail_the_new_pairing(self):
        for name, route in (("500", (500, {}, b"")), ("cut", (200, {"Content-Length": "9"}, stream(b"x")))):
            with self.subTest(answer=name):
                fake, shown, waits = _Fake(self), [], []
                svc = self.service(fake, clock=lambda delay: waits.append(delay) or svc.close())

                def pair_meanwhile(seen):
                    svc.take_key(KEY2)
                    return route

                def look(seen):
                    shown.append((svc.view(), svc._failed, svc._refusals))
                    svc.close()
                    return 204, {}, b""
                fake.routes["/view"] = answers(pair_meanwhile, look)
                svc._thread = threading.current_thread()  # view() starts no second poll
                svc._poll()
                self.assertEqual((shown, waits), ([(None, False, 0)], []))
                self.assertEqual(auth(fake.seen("/view")[-1]), ["Bearer " + KEY2])

    def test_unanswered_asks_are_counted(self):
        def drop(seen):
            raise ConnectionResetError
        for name, route in (("dropped", drop), ("cut", (401, {"Content-Length": "9"}, stream(b"x")))):
            with self.subTest(answer=name):
                fake, kept, waits = _Fake(self), [], []
                fake.routes["/view"] = answers((401, {}, b""), route)
                svc = self.restarted(fake, kept, waits)
                svc._poll()
                self.assertEqual((len(fake.seen("/view")), waits), (3, [330, 660]))
                self.assertEqual(kept[-1], net_client._mark(KEY, 3))
                svc.ask_again()
                self.assertRefusal(self.asked(svc), "unpaired")
                self.assertEqual((len(fake.seen("/view")), svc.can_ask_again()), (4, False))

    def test_neg_an_ask_that_never_left_or_a_whole_answer_is_not_counted(self):
        fake = _Fake(self)
        for name, opener in (("off", mock.Mock(open=mock.Mock(side_effect=urllib.error.URLError("refused")))), ("503", None)):
            with self.subTest(server=name):
                svc = self.service(fake, opener=opener, clock=lambda delay: svc.close())
                svc.recall(net_client._mark(KEY, 3))
                fake.routes["/view"] = (503, {}, b"")
                svc.ask_again()
                svc._poll()
                self.assertEqual((svc._refusals, svc.can_ask_again()), (3, True))

    def test_neg_an_unanswered_ask_with_a_key_in_use_is_no_refusal(self):
        svc = self.service(_Fake(self), opener=mock.Mock(open=mock.Mock(side_effect=TimeoutError)),
                           clock=lambda delay: svc.close())
        svc._poll()
        self.assertEqual((svc._key, svc._refusals, svc._failed), (KEY, 0, True))


class LatePollTests(_Base):  # NITROONCE1: an answer to a poll that went out with the old key, after a new pairing
    def state(self, svc):
        return svc._key, svc._refused_key, svc._view, svc._boot, svc._version, svc._failed

    def late(self, answer):
        """The state right after the new pairing, and the state once the old key's answer came in."""
        fake = _Fake(self)
        svc = self.service(fake)
        kept = {}

        def pair_meanwhile(seen):
            self.assertEqual(svc.pair(CODE, "Nitro"), ("dev1", KEY2))
            kept["paired"] = self.state(svc)
            return answer

        def stop(seen):
            kept["late"] = self.state(svc)
            svc.close()
            return 204, {}, b""
        fake.routes = {"/view": answers(pair_meanwhile, stop), "/pair": (200, {}, wire.encode_pair_response("dev1", KEY2))}
        svc._poll()
        self.assertEqual([auth(seen) for seen in fake.seen("/view")], [["Bearer " + KEY], ["Bearer " + KEY2]])
        return kept["paired"], kept["late"]

    def test_neg_the_old_keys_answer_changes_nothing(self):
        for status, body in ((200, wire.encode_view("old", 9, VIEW)), (401, b""), (500, b""), (200, b"?")):
            with self.subTest(status=status, body=body[:1]):
                paired, late = self.late((status, {}, body))
                self.assertEqual(late, paired)
                self.assertEqual(late[:2], (KEY2, None))


class BrainPollTests(_Base):
    """PK6NET1: the brain chip's read beside a running poll; the waits are ended by events, never by a guess of time."""

    SHOWN = face_port.ViewModel(rows=(), ring="idle", focus_label="", mode="sesli", window="ring", link="ok", sent_ids=())
    OLD = {"family": "opus", "effort": "high", "menu": {"opus": ["low", "high"], "haiku": []}}
    NEW = {**OLD, "family": "haiku", "effort": ""}

    def setUp(self):
        self.fake, self.hold, self.picks, self.during = _Fake(self), threading.Event(), [], None
        self.addCleanup(self.hold.set)
        self.pick, self.shown, self.then = self.OLD, self.SHOWN, (204, {}, b"")
        self.fake.routes["/view"] = self.answer

    def answer(self, seen):
        """The first view at once, then a poll that stays open until hold; the pick on its own header."""
        if wire.VIEW_BRAIN_HEADER.lower() in {name.lower() for name in seen["headers"]}:
            self.picks.append(auth(seen))
            body, (during, self.during) = wire.encode_brain(self.pick), (self.during, None)
            if during is not None:
                during()
            return 200, {}, body
        if wire.parse_view_query(seen["query"])[0] == 0:
            return 200, {}, wire.encode_view("b1", 3, self.shown)
        self.hold.wait(10)
        then, self.then = self.then, (204, {}, b"")
        return then

    def until(self, told):
        deadline = time.monotonic() + 10
        while not told():
            self.assertLess(time.monotonic(), deadline, "nothing came")
            time.sleep(0.005)

    def started(self, follow=True):
        """A window whose poll showed its view and now waits at the service."""
        svc = self.service(self.fake)
        if follow:
            svc.follow_brain(True)
        svc.view()
        self.until(lambda: svc._version == 3 and len(self.fake.seen("/view")) == 2 + len(self.picks))
        return svc

    def aside(self, svc, passed=0):
        """brain_ahead() as the window asks it, on a thread of its own, after `passed` bounds of its wait ran out."""
        got, waits, rounds = [], threading.Event(), []
        ready = svc._pick_ready
        real = ready.wait

        def wait(most):
            rounds.append(most)
            if len(rounds) <= passed:
                return False
            waits.set()
            return real(most)

        def ask():
            try:
                got.append(svc.brain_ahead())
            except Unavailable as exc:
                got.append(exc.args)
        patch = mock.patch.object(ready, "wait", wait)
        patch.start()
        self.addCleanup(patch.stop)
        thread = threading.Thread(target=ask, daemon=True)
        thread.start()
        self.assertTrue(waits.wait(10))
        return got, thread

    def test_neg_a_pick_of_an_old_key_is_not_returned(self):
        svc = self.service(self.fake)
        svc._view = self.SHOWN
        self.during = lambda: svc.take_key(KEY2)
        with self.assertRaisesRegex(Unavailable, "no brain pick"):
            svc.brain_pick()
        self.assertIsNone(svc._pick)
        svc._view = self.SHOWN
        self.assertEqual(svc.brain_pick(), self.OLD)  # the new key's own ask

    def test_a_late_read_tells_the_view(self):
        begun, let = threading.Event(), threading.Event()
        self.addCleanup(let.set)
        self.during = lambda: (begun.set(), let.wait(10))
        svc = self.service(self.fake)
        svc.follow_brain(True)
        svc.view()
        self.assertTrue(begun.wait(10))
        with mock.patch.object(net_client, "CONNECT_TIMEOUT", 0.01):  # of the window's wait; the read has its own 3 s
            got, thread = self.aside(svc)
            thread.join(0.1)
            self.assertEqual(got, [])  # the read is still on its way, and the window still waits for it
            let.set()
            thread.join(10)
        self.assertEqual(got, [self.OLD])
        self.assertEqual(len(self.picks), 1)

    def test_neg_no_second_get_beside_the_poll(self):
        svc = self.started()
        self.assertEqual(svc.brain_ahead(), self.OLD)
        self.pick = self.NEW
        svc.follow_brain(True)  # the window begins again while the poll waits at the service
        got, thread = self.aside(svc)
        thread.join(0.3)
        self.assertEqual((got, len(self.picks)), ([], 1))  # it waits, and asked nothing beside the held poll
        self.hold.set()  # the poll's wait ends: it reads the pick before its next one
        thread.join(10)
        self.assertEqual(got, [self.NEW])
        self.assertEqual(len(self.picks), 2)

    def test_neg_without_a_following_window_the_running_poll_still_gets_no_get_beside_it(self):
        svc = self.started(follow=False)
        with self.assertRaisesRegex(Unavailable, "no brain pick"):
            svc.brain_ahead()
        self.assertEqual(self.picks, [])

    def test_race_a_window_that_begins_again_during_the_polls_read_waits_for_the_next_one(self):
        """The Nitro window: the answer on its way was asked for the window before."""
        begun, let = threading.Event(), threading.Event()
        self.addCleanup(let.set)
        self.during = lambda: (begun.set(), let.wait(10))
        svc = self.service(self.fake)
        svc.follow_brain(True)
        svc.view()
        self.assertTrue(begun.wait(10))
        svc.follow_brain(True)
        self.pick = self.NEW
        got, thread = self.aside(svc)
        let.set()
        self.until(lambda: len(self.fake.seen("/view")) == 3)  # view, pick, and the poll waits again
        self.assertFalse(svc._pick_ready.is_set())  # what the waiter waits for, so no thread has to run first
        self.assertEqual(got, [])
        self.hold.set()
        thread.join(10)
        self.assertEqual(got, [self.NEW])

    def test_neg_an_older_service_is_never_asked_for_a_window_that_begins_again(self):
        self.shown = VIEW  # no sent_ids
        svc = self.started()
        svc.follow_brain(True)
        self.assertFalse(svc._pick_due)
        self.hold.set()
        self.until(lambda: len(self.fake.seen("/view")) >= 4)
        self.assertEqual(self.picks, [])

    def test_neg_a_window_that_begins_before_the_poll_or_its_first_view_has_nothing_due(self):
        """PK6NET1FIX F7: each check of follow_brain on its own."""
        svc = self.service(self.fake)
        svc._view = self.SHOWN
        svc.follow_brain(True)  # a view, and no poll that could read: the window's own ask does
        self.assertEqual((svc._pick_due, svc._pick_ready.is_set()), (False, True))
        self.assertEqual(svc.brain_ahead(), self.OLD)
        svc._view, svc._thread = None, threading.current_thread()
        svc.follow_brain(True)  # a poll, and no view yet: its first answer plans the read
        self.assertEqual((svc._pick_due, svc._pick_ready.is_set()), (False, True))

    def test_a_read_later_than_the_wait_still_reaches_the_window(self):
        """PK6NET1FIX F2: the bound passes, the poll's next round fails, and the window still hears of the pick."""
        for then in ((204, {}, b""), (500, {}, b"")):
            with self.subTest(round=then[0]):
                self.setUp()  # a service and a count of its own
                svc = self.started()
                svc._jitter = lambda _most: 0
                svc.follow_brain(True)
                asked = len(self.picks)
                got, thread = self.aside(svc, passed=3)
                self.assertEqual((got, len(self.picks)), ([], asked))
                self.pick, self.then = self.NEW, then
                self.hold.set()
                thread.join(10)
                self.assertEqual((got, len(self.picks)), ([self.NEW], asked + 1))
                svc.close()

    def test_neg_the_wait_ends_when_no_poll_will_read(self):
        """PK6NET1FIX F2: a poll that ended, a refused key or a link still down ends the wait at the next bound."""
        for gone, now in (("_thread", None), ("_key", None), ("_failed", True)):
            with self.subTest(gone=gone):
                svc = self.service(self.fake)
                svc._view, svc._thread = self.SHOWN, threading.current_thread()
                svc.follow_brain(True)
                rounds = []

                def passed(most):
                    rounds.append(most)
                    self.assertLess(len(rounds), 3)
                    if len(rounds) == 2:
                        setattr(svc, gone, now)
                    return False
                with mock.patch.object(svc._pick_ready, "wait", passed), \
                        self.assertRaisesRegex(Unavailable, "no brain pick"):
                    svc.brain_ahead()
                self.assertEqual(len(rounds), 2)
        self.assertEqual(self.picks, [])

    def test_race_a_new_pairing_drops_the_read_that_was_due_for_the_old_key(self):
        """PK6NET1FIX F3: the held poll's late answer asks nothing with the replaced key; the new key reads its own."""
        svc = self.started()
        self.assertEqual(svc.brain_ahead(), self.OLD)
        svc.follow_brain(True)
        got, thread = self.aside(svc)
        self.pick = self.NEW
        svc.take_key(KEY2)
        self.assertFalse(svc._pick_due)  # the new key's first view asks for its own
        self.hold.set()
        thread.join(10)
        self.assertEqual(got, [self.NEW])
        self.assertEqual([KEY2 in str(sent) for sent in self.picks], [False, True])

    def test_neg_a_read_due_for_the_key_in_use_is_not_made_with_an_older_one(self):
        svc = self.service(self.fake)
        svc._view, svc._thread = self.SHOWN, threading.current_thread()
        svc.follow_brain(True)
        for key in (KEY2, None):  # paired anew, refused
            with self.subTest(paired=key is not None):
                svc._key = key
                svc._read_ahead(KEY)
                self.assertEqual((self.picks, svc._pick_due, svc._pick_ready.is_set()), ([], True, False))

    def test_neg_an_older_service_in_its_place_is_not_asked_for_a_read_that_was_due(self):
        """PK6NET1FIX F4: the newer view has no sent_ids, so the read is dropped and the wait for it ends."""
        svc = self.started()
        self.assertEqual(svc.brain_ahead(), self.OLD)
        svc.follow_brain(True)
        got, thread = self.aside(svc)
        self.then = 200, {}, wire.encode_view("b2", 4, VIEW)
        self.hold.set()
        thread.join(10)
        self.assertEqual(got, [("no brain pick",)])
        self.until(lambda: len(self.fake.seen("/view")) >= 5)  # view, pick, the older view, and polls after it
        self.assertEqual(len(self.picks), 1)

    def test_neg_a_closed_service_asks_for_no_pick_any_more(self):
        """PK6NET1FIX F5: the held poll ends after close(), with no change or with the link back; no read follows."""
        for then in ((204, {}, b""), (200, {}, wire.encode_view("b2", 4, self.SHOWN))):
            with self.subTest(answer=then[0]):
                self.setUp()  # a service and a count of its own
                svc = self.started()
                self.assertEqual(svc.brain_ahead(), self.OLD)
                svc.follow_brain(True)
                svc._failed = True  # so the late answer itself would plan a read too
                poll, asked = svc._thread, len(self.picks)
                svc.close()
                svc.follow_brain(True)  # a window that begins again too late
                self.assertEqual((svc._pick_due, svc._pick_ready.is_set()), (False, True))
                self.then = then
                self.hold.set()
                poll.join(10)
                self.assertFalse(poll.is_alive())
                self.assertEqual(len(self.picks), asked)

    def test_closing_ends_the_wait_for_the_pick(self):
        svc = self.started()
        svc.follow_brain(True)
        got, thread = self.aside(svc)
        svc.close()
        thread.join(5)  # the poll is still held at the service
        self.assertEqual(got, [("no brain pick",)])
