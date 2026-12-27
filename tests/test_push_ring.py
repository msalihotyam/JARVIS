"""PUSHRING1: the Pushover ring, through fake transports, readers and stores only.

No test opens a socket or the real credential store: _Base puts a refusing mock in both places
and asserts afterwards that neither was called.
"""

import ast
import copy
import inspect
import io
import json
import logging
import pathlib
import pickle
import traceback
import unittest
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from unittest import mock

from jarvis import push_ring, telegram_token
from jarvis.push_ring import (Failed, Keys, Refused, Ringing, Stopped, https_transport,
                              read_keys, ring, stop)
from jarvis.telegram_token import Token
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

SOURCE = pathlib.Path(push_ring.__file__)
APP = "a" + "Zx9Qw" * 5 + "7Lm2"
USER = "u" + "Kp4Rt" * 5 + "8Nb3"
RECEIPT = "r" + "Hd6Vc" * 5 + "1Jf5"
SENTENCE = "JARVIS: acil uyarı var. Ayrıntı Telegram'da."
MESSAGES_URL = "https://api.pushover.net/1/messages.json"
CANCEL_URL = f"https://api.pushover.net/1/receipts/{RECEIPT}/cancel.json"
NOW = 1_800_000_000
MINUTE = 60
HOUR = 3600


class Answer:
    def __init__(self, body=None, status=200):
        self.status = status
        self.closed = 0
        self.asked = []
        if body is None:
            body = {"status": 1, "request": "x", "receipt": RECEIPT}
        self.body = body if type(body) is bytes else json.dumps(body).encode()

    def read(self, size):
        self.asked.append(size)
        return self.body[:size]

    def close(self):
        self.closed += 1


class Wire:
    """A transport: records each request; hands out one answer or raises."""

    def __init__(self, answer=None):
        self.answer = Answer() if answer is None else answer
        self.requests = []
        self.timeouts = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        self.timeouts.append(timeout)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def form(self):
        return urllib.parse.parse_qsl(self.requests[-1].data.decode("ascii"),
                                      strict_parsing=True)


class Store:
    """The caller's side: the saved state, with a compare-and-set as claim."""

    def __init__(self, state=()):
        self.state = state
        self.claims = 0

    def claim(self, old, new):
        self.claims += 1
        if self.state != old:
            return False
        self.state = new
        return True


def http_error(status, headers=()):
    message = Message()
    for name, value in headers:
        message[name] = value
    return urllib.error.HTTPError(MESSAGES_URL, status, "x", message, io.BytesIO(b"{}"))


class _Base(unittest.TestCase):
    def setUp(self):
        self.keys = Keys(Token(APP), Token(USER))
        for owner, name in ((telegram_token, "_cred_read"),
                            (urllib.request.OpenerDirector, "open")):
            patcher = mock.patch.object(owner, name, side_effect=AssertionError("real door"))
            door = patcher.start()
            self.addCleanup(patcher.stop)
            self.addCleanup(lambda door=door: self.assertEqual(door.call_count, 0))

    def ring(self, wire, store=None, now=NOW, keys=None):
        store = store or Store()
        return ring(keys or self.keys, wire, state=store.state, now=now, claim=store.claim)


class RingTests(_Base):
    def test_neg_no_parameter_reaches_the_text(self):
        self.assertEqual(list(inspect.signature(ring).parameters),
                         ["keys", "transport", "state", "now", "claim"])
        self.assertEqual(list(inspect.signature(stop).parameters),
                         ["keys", "receipt", "transport"])
        for name in ("message", "text", "title", "url", "url_title", "attachment", "sound"):
            with self.subTest(name=name), self.assertRaises(TypeError):
                ring(self.keys, Wire(), state=(), now=NOW, claim=Store().claim, **{name: "x"})
        for state, now in (((), NOW), ((NOW - HOUR,), NOW + 7)):
            wire = Wire()
            self.ring(wire, Store(state), now)
            self.assertEqual(dict(wire.form())["message"], SENTENCE)

    def test_ring_sends_the_fixed_sentence_with_priority_two(self):
        wire = Wire()
        self.assertEqual(self.ring(wire), Ringing(RECEIPT))
        self.assertEqual(len(wire.requests), 1)
        self.assertEqual(wire.requests[0].full_url, MESSAGES_URL)
        self.assertEqual(wire.requests[0].get_method(), "POST")
        self.assertEqual(wire.timeouts, [10])
        self.assertEqual(sorted(wire.form()), sorted([
            ("token", APP), ("user", USER), ("message", SENTENCE),
            ("priority", "2"), ("retry", "60"), ("expire", "3000")]))
        self.assertEqual(wire.answer.closed, 1)

    def test_neg_keys_of_another_type_are_refused(self):
        for keys in (None, (APP, USER), {"app": APP}, Refused("missing"), mock.Mock()):
            wire, store = Wire(), Store()
            result = ring(keys, wire, state=(), now=NOW, claim=store.claim)
            self.assertEqual(result, Refused("invalid_keys"))
            self.assertEqual(stop(keys, RECEIPT, wire), Refused("invalid_keys"))
            self.assertEqual((wire.requests, store.claims), ([], 0))

    def test_neg_an_answer_without_a_good_receipt_is_no_ringing(self):
        def check(receipt):
            wire = Wire(Answer({"status": 1, "receipt": receipt}))
            self.assertEqual(self.ring(wire), Failed("bad_response"))
        each(self, (None, 7, "", RECEIPT[:-1], RECEIPT + "x", RECEIPT + "\n", "../" + RECEIPT[3:],
                    [RECEIPT], "ı" * 30, *(t for t in HOSTILE_TEXT if len(t) < 1000)), check)
        self.assertEqual(self.ring(Wire(Answer({"status": 1}))), Failed("bad_response"))


class AnswerTests(_Base):
    """How an answer or trouble on the way is read; the same for ring and stop."""

    def both(self, make, expected):
        for act in (self.ring, lambda wire: stop(self.keys, RECEIPT, wire)):
            wire = Wire(make())
            self.assertEqual(act(wire), expected)
            self.assertEqual(len(wire.requests), 1, "tried again")
            if isinstance(wire.answer, Answer):
                self.assertEqual(wire.answer.closed, 1)

    def test_neg_a_client_error_is_not_retried(self):
        for status in (400, 401, 404, 413, 429, 499):
            with self.subTest(status=status):
                self.both(lambda s=status: http_error(s), Refused("client_error", status))
                self.both(lambda s=status: Answer(status=s), Refused("client_error", status))

    def test_neg_another_host_or_a_redirect_is_refused(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                self.both(lambda s=status: http_error(s, [("Location", "https://evil.example/")]),
                          Refused("redirect", status))
        for url in ("https://evil.example/1/messages.json",
                    "https://api.pushover.net.evil.example/1/messages.json",
                    "https://api.pushover.net:444/1/messages.json",
                    "https://x@api.pushover.net/1/messages.json",
                    "http://api.pushover.net/1/messages.json",
                    "file://api.pushover.net/1/messages.json",
                    "https://api.pushover.net/1/users/validate.json",
                    "https://api.pushover.net/1/messages.json?message=x",
                    "https://api.pushover.net/1/receipts/x/cancel.json"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                https_transport(urllib.request.Request(url, data=b"", method="POST"), 10)

    def test_the_real_transport_opens_its_two_paths(self):
        for url in (MESSAGES_URL, CANCEL_URL):
            request = urllib.request.Request(url, data=b"", method="POST")
            opener = mock.Mock()
            with mock.patch.object(push_ring, "default_opener", return_value=opener):
                self.assertIs(https_transport(request, 10), opener.open.return_value)
            opener.open.assert_called_once_with(request, timeout=10)

    def test_the_opener_has_no_proxy_no_redirect_and_no_http(self):
        with mock.patch.dict("os.environ", {"HTTPS_PROXY": "http://127.0.0.1:9"}):
            opener = push_ring.default_opener()
        names = {type(handler).__name__ for handler in opener.handlers}
        self.assertLessEqual(names, {"ProxyHandler", "HTTPSHandler", "HTTPDefaultErrorHandler",
                                     "HTTPErrorProcessor"})
        self.assertEqual(set(opener.handle_open), {"https"})
        self.assertEqual(set(opener.process_response), {"https", "http"})
        https = opener.handle_open["https"]
        self.assertEqual([type(h).__name__ for h in https], ["HTTPSHandler"])
        self.assertTrue(https[0]._context.check_hostname)
        with self.assertRaises(urllib.error.HTTPError):  # what a 302 meets
            opener.error("http", urllib.request.Request(MESSAGES_URL), io.BytesIO(), 302, "x",
                         Message())

    def test_neg_server_and_network_trouble_is_failed(self):
        for status in (500, 503, 599):
            self.both(lambda s=status: http_error(s), Failed("http_status", status))
        for status in (100, 201, 204, 600):
            self.both(lambda s=status: Answer(status=s), Failed("http_status", status))
        self.both(TimeoutError, Failed("timeout"))
        self.both(lambda: urllib.error.URLError(TimeoutError()), Failed("timeout"))
        self.both(lambda: urllib.error.URLError(OSError("x")), Failed("network"))
        self.both(lambda: ConnectionResetError("x"), Failed("network"))
        self.both(lambda: RuntimeError("x"), Failed("network"))

    def test_neg_trouble_while_reading_is_failed(self):
        def broken(err):
            answer = Answer()
            answer.read = mock.Mock(side_effect=err)
            return answer
        self.both(lambda: broken(TimeoutError()), Failed("timeout"))
        self.both(lambda: broken(ConnectionResetError()), Failed("network"))

    def test_neg_a_close_that_raises_does_not_escape(self):
        wire = Wire()
        wire.answer.close = mock.Mock(side_effect=OSError("x"))
        self.assertEqual(self.ring(wire), Ringing(RECEIPT))

    def test_neg_an_odd_status_is_failed(self):
        for status in (None, True, "200", 200.0):
            self.both(lambda s=status: Answer(status=s), Failed("bad_response"))

    def test_neg_a_long_answer_is_cut(self):
        good = json.dumps({"status": 1, "receipt": RECEIPT}).encode()
        cap = push_ring.MAX_ANSWER_BYTES
        self.both(lambda: Answer(good.ljust(cap + 1)), Failed("too_large"))
        wire = Wire(Answer(good.ljust(cap)))
        self.assertEqual(self.ring(wire), Ringing(RECEIPT))
        self.assertEqual(wire.answer.asked, [cap + 1])

    def test_neg_an_odd_body_is_failed(self):
        twice = f'{{"status": 0, "status": 1, "receipt": "{RECEIPT}"}}'
        bodies = (b"", b"\xff", b"[]", b"1", twice.encode(), deep_json().encode(),
                  *(text.encode() for text in HOSTILE_JSON),
                  *(json.dumps({"status": status, "receipt": RECEIPT}).encode()
                    for status in (0, 2, True, 1.0, "1", None, [1])))
        each(self, bodies,
             lambda body: self.both(lambda: Answer(body), Failed("bad_response")))


class StopTests(_Base):
    def test_stop_cancels_by_receipt(self):
        wire = Wire(Answer({"status": 1, "request": "x"}))
        self.assertEqual(stop(self.keys, RECEIPT, wire), Stopped())
        self.assertEqual(len(wire.requests), 1)
        self.assertEqual(wire.requests[0].full_url, CANCEL_URL)
        self.assertEqual(wire.requests[0].get_method(), "POST")
        self.assertEqual(wire.form(), [("token", APP)])
        self.assertEqual(wire.timeouts, [10])

    def test_neg_a_bad_receipt_is_never_sent(self):
        wire = Wire()

        def check(receipt):
            self.assertEqual(stop(self.keys, receipt, wire), Refused("invalid_receipt"))
        each(self, ("", RECEIPT[:-1], RECEIPT + "x", RECEIPT + "\n", RECEIPT[:-1] + "/",
                    "../" + RECEIPT[3:], RECEIPT[:-1] + "?", "%2e" * 10, "ı" * 30,
                    RECEIPT.encode(), [RECEIPT], *HOSTILE_NUMBERS, *HOSTILE_TEXT), check)
        self.assertEqual(wire.requests, [])


class LimitTests(_Base):
    def refused(self, store, reason, now=NOW):
        wire, before = Wire(), store.state
        self.assertEqual(self.ring(wire, store, now), Refused(reason))
        self.assertEqual(wire.requests, [])
        self.assertEqual(store.state, before)

    def test_neg_a_second_ring_within_five_minutes_is_refused(self):
        store = Store()
        self.assertEqual(self.ring(Wire(), store), Ringing(RECEIPT))
        self.assertEqual(store.state, (NOW,))
        for later in (0, 1, 5 * MINUTE - 1):
            self.refused(store, "too_soon", NOW + later)
        self.assertEqual(self.ring(Wire(), store, NOW + 5 * MINUTE), Ringing(RECEIPT))
        self.assertEqual(store.state, (NOW, NOW + 5 * MINUTE))

    def test_neg_a_clock_that_went_back_does_not_open_the_limit(self):
        self.refused(Store((NOW + HOUR,)), "too_soon")
        self.refused(Store((NOW + 24 * HOUR,)), "too_soon")

    def test_future_ring_time_does_not_silence(self):
        far = NOW + 24 * HOUR + 1  # further ahead than a day: written by a wrong clock
        self.refused(Store((NOW - 1, far)), "too_soon")  # the real times still count
        self.refused(Store((*(NOW - n * HOUR for n in range(11, 0, -1)), NOW - 5 * MINUTE)), "day_limit")
        for state, kept in (((far,), ()), ((NOW - HOUR, NOW + 9000 * HOUR), (NOW - HOUR,)),
                            ((far,) * 12, ())):
            with self.subTest(state=state[:2]):
                store, wire = Store(state), Wire()
                self.assertEqual(self.ring(wire, store), Ringing(RECEIPT))
                self.assertEqual((store.state, len(wire.requests)), ((*kept, NOW), 1))
                self.refused(store, "too_soon", NOW + 1)

    def test_neg_the_thirteenth_ring_of_a_day_is_refused(self):
        store = Store()
        for n in range(12):
            self.assertEqual(self.ring(Wire(), store, NOW + n * HOUR), Ringing(RECEIPT))
        self.refused(store, "day_limit", NOW + 12 * HOUR)
        self.refused(store, "day_limit", NOW + 24 * HOUR - 1)
        self.assertEqual(self.ring(Wire(), store, NOW + 24 * HOUR), Ringing(RECEIPT))
        self.assertEqual(len(store.state), 12)  # the first one has left the state

    def test_neg_an_odd_state_or_time_is_refused(self):
        old = NOW - 48 * HOUR
        each(self, (None, [], [old], {}, "", (str(old),), (True,), (float(old),), (None,),
                    (old,) * 13),
             lambda state: self.refused(Store(state), "invalid_state"))
        each(self, (None, True, float(NOW), str(NOW), float("nan")),
             lambda now: self.refused(Store(), "invalid_time", now))

    def test_neg_a_second_caller_between_check_and_send_is_refused(self):
        store, inner = Store(), []

        class Racing(Wire):
            def __call__(wire, request, timeout):
                inner.append(ring(self.keys, other, state=(), now=NOW, claim=store.claim))
                return super().__call__(request, timeout)
        other, first = Wire(), Racing()
        self.assertEqual(ring(self.keys, first, state=(), now=NOW, claim=store.claim),
                         Ringing(RECEIPT))
        self.assertEqual(inner, [Refused("not_claimed")])
        self.assertEqual((len(first.requests), len(other.requests)), (1, 0))

    def test_neg_only_true_is_a_claim(self):
        for answer in (False, None, 1, "yes", (NOW,)):
            wire = Wire()
            result = ring(self.keys, wire, state=(), now=NOW, claim=lambda old, new: answer)
            self.assertEqual((result, wire.requests), (Refused("not_claimed"), []))

    def test_neg_a_store_that_raises_stops_the_ring(self):
        wire = Wire()
        result = ring(self.keys, wire, state=(), now=NOW, claim=mock.Mock(side_effect=OSError))
        self.assertEqual((result, wire.requests), (Refused("claim_failed"), []))

    def test_bad_transport_is_refused_before_the_claim(self):
        for n, transport in enumerate((None, 7, "https", {}, [Wire()], object())):
            with self.subTest(n=n):
                store = Store((NOW - HOUR,))
                self.assertEqual(self.ring(transport, store), Refused("invalid_transport"))
                self.assertEqual((store.claims, store.state), (0, (NOW - HOUR,)))
                self.assertEqual(self.ring(Wire(), store), Ringing(RECEIPT))  # the slot is still free

    def test_neg_the_claim_is_kept_whatever_the_send_brings(self):
        for answer in (TimeoutError(), RuntimeError(), http_error(503), http_error(400),
                       Answer(b"")):
            store = Store()
            self.assertNotIsInstance(self.ring(Wire(answer), store), Ringing)
            self.assertEqual((store.state, store.claims), ((NOW,), 1))
            self.refused(store, "too_soon", NOW + 1)


class KeyTests(_Base):
    def test_the_two_entries_are_read(self):
        entries, asked = {"pushover-app": APP, "pushover-user": USER}, []
        keys = read_keys(lambda target: asked.append(target) or entries[target])
        self.assertEqual(asked, ["pushover-app", "pushover-user"])
        self.assertEqual((keys.app.value(), keys.user.value()), (APP, USER))

    def test_neg_a_missing_key_is_refused(self):
        for target in ("pushover-app", "pushover-user"):
            entries = {"pushover-app": APP, "pushover-user": USER, target: None}
            self.assertEqual(read_keys(entries.get), Refused("missing"))

            def check(raw, target=target):
                odd = {"pushover-app": APP, "pushover-user": USER, target: raw}
                self.assertEqual(read_keys(odd.get), Refused("malformed"))
            each(self, ("", APP[:-1], APP + "x", APP + "\n", " " + APP[1:], APP[:-1] + "-",
                        "ı" * 30, APP.encode(), 7, *HOSTILE_TEXT), check)
        self.assertEqual(read_keys(mock.Mock(side_effect=OSError(APP))), Refused("read_error"))

    def test_the_default_reader_is_the_one_of_telegram_token(self):
        blobs = {"pushover-app": APP.encode("utf-16-le"), "pushover-user": USER.encode("utf-16-le")}
        with mock.patch.object(telegram_token, "_cred_read",
                               side_effect=lambda t: telegram_token.decode_blob(blobs[t])), \
                mock.patch("sys.platform", "win32"):
            keys = read_keys()
            self.assertEqual((keys.app.value(), keys.user.value()), (APP, USER))
            blobs["pushover-user"] = USER.encode("utf-8")
            self.assertEqual(read_keys(), Refused("malformed"))
        with mock.patch("sys.platform", "linux"):
            self.assertEqual(read_keys(), Refused("not_windows"))

    def test_neg_keys_holds_only_good_tokens(self):
        for app, user in ((APP, Token(USER)), (Token(APP), USER), (Token(APP[1:]), Token(USER)),
                          (Token(APP), Token(None))):
            with self.assertRaises(ValueError) as caught:
                Keys(app, user)
            self.assertNotIn(USER, str(caught.exception))

    def test_neg_keys_are_in_no_repr_log_or_error(self):
        records, seen = [], []
        handler = logging.Handler(level=0)
        handler.emit = lambda record: records.append(record.getMessage())
        root, level = logging.getLogger(), logging.getLogger().level
        root.addHandler(handler)
        root.setLevel(0)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, handler)
        seen += [repr(self.keys), str(self.keys), f"{self.keys}", repr(copy.deepcopy(self.keys))]
        with self.assertRaises(TypeError) as caught:
            pickle.dumps(self.keys)
        seen += traceback.format_exception(caught.exception)
        echo = {"status": 1, "receipt": APP, "token": APP, "user": USER}
        for answer in (Answer(), Answer(echo), Answer({**echo, "receipt": USER}),
                       RuntimeError(APP + USER), urllib.error.URLError(APP), http_error(400),
                       http_error(500), Answer(APP.encode())):
            seen.append(repr(self.ring(Wire(answer))))
            seen.append(repr(stop(self.keys, RECEIPT, Wire(answer))))
        for key in (APP, USER):  # a key has the form of a receipt: it must not become a path
            wire = Wire()
            seen.append(repr(stop(self.keys, key, wire)))
            self.assertEqual(wire.requests, [])
        for text in seen + records:
            self.assertFalse(APP in text or USER in text, "a key is in a text form")


class StaticTests(unittest.TestCase):
    def test_the_module_neither_logs_nor_writes_nor_reads_a_clock(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
                    for alias in node.names}
        imported |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        self.assertEqual(imported, {
            "contextlib", "json", "re", "ssl", "sys", "urllib.error", "urllib.parse",
            "urllib.request", "collections.abc", "dataclasses", "jarvis",
            "jarvis.telegram_token"})
        names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        self.assertFalse(names & {"open", "print", "exec", "eval", "__import__"})


if __name__ == "__main__":
    unittest.main()
