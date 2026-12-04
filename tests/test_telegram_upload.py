"""TGUPLOAD1: Telegram file upload (sendPhoto / sendDocument). Fake transport only; sockets patched."""

import email.parser
import email.policy
import io
import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from jarvis import telegram_client as tc
from tests.adversarial import HOSTILE_TEXT, each

TOKEN = "123456:" + "ABC-DEF1234ghIkl-zyx57W2v1u123ew11"  # fake, test-only
SECRET = TOKEN.split(":", 1)[1]
CHAT = 123
PHOTO_CAP = 10 * 1024 * 1024
DOC_CAP = 20 * 1024 * 1024
_patches = []


def _no_network(*_args, **_kwargs):
    raise OSError("network disabled in tests")


def setUpModule():
    for name in ("socket", "create_connection"):
        patcher = mock.patch.object(socket, name, _no_network)
        patcher.start()
        _patches.append(patcher)


def tearDownModule():
    while _patches:
        _patches.pop().stop()


class FakeResponse:
    def __init__(self, body=b"", status=200):
        self.status, self.headers, self._data, self.served = status, {}, body, 0

    def read(self, n=-1):
        chunk = self._data[self.served:self.served + n]
        self.served += len(chunk)
        return chunk

    def close(self):
        pass


class FakeTransport:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, request, timeout):
        self.calls.append((request, timeout))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def ok(result=None):
    return FakeResponse(json.dumps({"ok": True, "result": result or {"message_id": 1}}).encode())


def http_error(code, body=b"", location=None):
    headers = {"Location": location} if location else {}
    return urllib.error.HTTPError("https://api.telegram.org/x", code, "err", headers,
                                  io.BytesIO(body))


def parts(request):
    """(name, filename, payload) of each multipart part of a captured request."""
    head = f"Content-Type: {request.get_header('Content-type')}\r\n\r\n".encode()
    message = email.parser.BytesParser(policy=email.policy.default).parsebytes(head + request.data)
    return [(p.get_param("name", header="content-disposition"), p.get_filename(),
             p.get_payload(decode=True)) for p in message.iter_parts()]


class _Store(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.store = self.base / "store"
        self.outside = self.base / "outside"
        self.store.mkdir()
        self.outside.mkdir()
        self.file = self.store / "pic.bin"
        self.file.write_bytes(b"\x89PNG data")

    def client(self, transport, root=None):
        return tc.TelegramClient(lambda: TOKEN, CHAT, transport=transport,
                                 store_root=str(self.store) if root is None else root)

    def refused(self, *args, root=None):
        """Upload with a transport that must never be called; return the reason."""
        transport = FakeTransport()
        result = self.client(transport, root).upload(*args)
        self.assertIsInstance(result, tc.Refused)
        self.assertEqual(transport.calls, [])
        return result.reason


class UploadBodyTests(_Store):
    def test_photo_and_document_send_chat_id_and_the_named_file_only(self):
        for method, field in (("sendPhoto", "photo"), ("sendDocument", "document")):
            with self.subTest(method=method):
                transport = FakeTransport(ok())
                result = self.client(transport).upload(method, CHAT, str(self.file), "a b.png")
                self.assertEqual(result, tc.Ok({"message_id": 1}))
                self.assertEqual(len(transport.calls), 1)
                request, timeout = transport.calls[0]
                self.assertEqual(timeout, tc.DEFAULT_TIMEOUT)
                self.assertEqual(request.full_url, f"https://api.telegram.org/bot{TOKEN}/{method}")
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(parts(request), [("chat_id", None, str(CHAT).encode()),
                                                  (field, "a b.png", b"\x89PNG data")])
                self.assertNotIn(b"caption", request.data)
                self.assertNotIn(b"parse_mode", request.data)

    def test_boundary_is_random_and_regenerated_when_it_occurs_in_the_data(self):
        self.file.write_bytes(b"x" * 32 + b"tail")
        transport = FakeTransport(ok())
        with mock.patch.object(tc.secrets, "token_hex", side_effect=["x" * 32, "b" * 32]) as hexes:
            self.assertIsInstance(
                self.client(transport).upload("sendPhoto", CHAT, str(self.file), "n"), tc.Ok)
        self.assertEqual(hexes.call_count, 2)
        request = transport.calls[0][0]
        self.assertEqual(request.get_header("Content-type"),
                         "multipart/form-data; boundary=" + "b" * 32)
        self.assertEqual(parts(request)[1][2], b"x" * 32 + b"tail")

    def test_a_boundary_that_keeps_colliding_is_refused(self):
        self.file.write_bytes(b"y" * 32)
        with mock.patch.object(tc.secrets, "token_hex", return_value="y" * 32):
            self.assertEqual(self.refused("sendPhoto", CHAT, str(self.file), "n"),
                             "boundary_collision")

    def test_a_file_exactly_at_each_cap_is_sent(self):
        for method, cap in (("sendPhoto", PHOTO_CAP), ("sendDocument", DOC_CAP)):
            with self.subTest(method=method):
                os.truncate(self.file, cap)
                transport = FakeTransport(ok())
                self.assertIsInstance(
                    self.client(transport).upload(method, CHAT, str(self.file), "n"), tc.Ok)
                self.assertEqual(len(parts(transport.calls[0][0])[1][2]), cap)


class UploadRefusalTests(_Store):
    def test_only_send_photo_and_send_document_are_accepted(self):
        for method in ("sendMessage", "forwardMessage", "sendVoice", "getUpdates", "getFile",
                       "sendphoto", "", None, 1):
            with self.subTest(method=method):
                self.assertEqual(self.refused(method, CHAT, str(self.file), "n"),
                                 "method_not_allowed")

    def test_header_breaking_display_names_are_refused(self):
        for name in ("a\rb", "a\nb", 'a"b', "a\x00b", "a\\b", "a\tb", "a\x7fb", "a\u2028b",
                     "\ud800", "", "x" * 256, None, b"n"):
            with self.subTest(name=repr(name)):
                self.assertEqual(self.refused("sendPhoto", CHAT, str(self.file), name),
                                 "bad_display_name")

    def test_hostile_text_names_are_refused_or_sent_as_one_header_line(self):
        def check(name):
            transport = FakeTransport(ok())
            result = self.client(transport).upload("sendDocument", CHAT, str(self.file), name)
            if isinstance(result, tc.Refused):
                self.assertEqual(result.reason, "bad_display_name")
                self.assertEqual(transport.calls, [])
            else:
                self.assertEqual(len(transport.calls), 1)
                line = b'filename="' + name.encode("utf-8") + b'"\r\n'
                self.assertIn(line, transport.calls[0][0].data)
                self.assertFalse(any(c in name for c in '\r\n"\x00'))
        each(self, HOSTILE_TEXT, check)

    def test_a_path_outside_the_store_is_refused(self):
        secret = self.outside / "secret.txt"
        secret.write_bytes(b"secret")
        for path in (str(secret), str(self.store / ".." / "outside" / "secret.txt"),
                     str(self.store), str(self.base), "rel/none.bin"):
            with self.subTest(path=path):
                self.assertEqual(self.refused("sendDocument", CHAT, path, "n"),
                                 "path_outside_store")

    def test_a_path_not_lexically_in_the_store_is_refused_before_any_filesystem_probe(self):
        # Every probe of a path outside the temp tree is recorded and never reaches the disk
        # or network; the store root itself (inside the temp tree) is still probed for real.
        allowed = {os.path.normcase(p) for p in (str(self.base), os.path.realpath(self.base))}
        allowed |= {"\\\\?\\" + p for p in allowed}
        probes = []

        def recorder(real):
            def probe(p, *args, **kwargs):
                if isinstance(p, int) or os.path.normcase(os.fspath(p)).startswith(tuple(allowed)):
                    return real(p, *args, **kwargs)
                probes.append((real.__name__, os.fspath(p)))
                raise OSError("probe refused by test")
            return probe

        patches = [mock.patch.object(os, n, recorder(getattr(os, n))) for n in ("stat", "lstat", "open")]
        patches += [mock.patch.object(os.path, n, recorder(getattr(os.path, n)))
                    for n in ("realpath", "_getfinalpathname", "_getfinalpathname_nonstrict")
                    if hasattr(os.path, n)]
        inside = str(self.file)
        for path in (r"\\host\share\pic.bin", "//host/share/pic.bin", r"\/host/share/pic.bin",
                     r"\\HOST\SHARE\pic.bin", r"\\?\UNC\host\share\pic.bin",
                     r"\\.\UNC\host\share\pic.bin", "\\\\?\\" + inside, "\\\\.\\" + inside,
                     "NUL", "CON", str(self.store) + "-evil\\pic.bin",
                     str(self.store) + "\\..\\" * 40 + r"host\share", "", "pic.bin",
                     inside + "\x00"):
            with self.subTest(path=path):
                probes.clear()
                for p in patches:
                    p.start()
                try:
                    reason = self.refused("sendDocument", CHAT, path, "n")
                finally:
                    for p in reversed(patches):
                        p.stop()
                # a NUL is refused even earlier, by the upload guard
                self.assertEqual(reason, "invalid_input" if "\x00" in path else "path_outside_store")
                self.assertEqual(probes, [])

    def test_a_path_like_is_read_once_so_a_changing_fspath_cannot_swap_the_checked_path(self):
        values = [r"\\host\share\pic.bin"]  # first answer outside, every later one inside

        class Flip:
            def __fspath__(self_inner):
                return values.pop(0) if values else str(self.file)

        self.assertEqual(self.refused("sendDocument", CHAT, Flip(), "n"), "path_outside_store")

    def test_an_inside_path_in_another_case_or_a_root_with_a_trailing_separator_is_sent(self):
        for root, path in ((None, str(self.file).upper()),
                           (str(self.store) + os.sep, str(self.file))):
            with self.subTest(root=root, path=path):
                transport = FakeTransport(ok())
                result = self.client(transport, root).upload("sendDocument", CHAT, path, "n")
                self.assertIsInstance(result, tc.Ok)
                self.assertEqual(parts(transport.calls[0][0])[1][2], b"\x89PNG data")

    def test_a_link_inside_the_store_pointing_out_is_refused(self):
        secret = self.outside / "secret.txt"
        secret.write_bytes(b"secret")
        made = []
        try:
            os.symlink(secret, self.store / "link.txt")
            made.append(self.store / "link.txt")
        except (OSError, NotImplementedError) as err:
            print(f"symlink not creatable here: {err!r}", file=sys.stderr)
        if sys.platform == "win32":
            import _winapi
            try:  # a directory junction needs no privilege on Windows
                _winapi.CreateJunction(str(self.outside), str(self.store / "junction"))
                made.append(self.store / "junction" / "secret.txt")
            except OSError as err:
                print(f"junction not creatable here: {err!r}", file=sys.stderr)
        for path in made:  # no skip: only links the OS allowed are checked
            with self.subTest(path=str(path)):
                self.assertEqual(self.refused("sendDocument", CHAT, str(path), "n"),
                                 "path_outside_store")

    def test_a_file_swapped_after_the_containment_check_is_refused(self):
        secret = self.outside / "secret.txt"
        secret.write_bytes(b"secret")
        real_open = os.open
        with mock.patch.object(tc.os, "open", lambda _path, flags: real_open(secret, flags)):
            self.assertEqual(self.refused("sendDocument", CHAT, str(self.file), "n"),
                             "path_outside_store")

    def test_files_over_the_cap_are_refused_before_any_request(self):
        for method, cap in (("sendPhoto", PHOTO_CAP), ("sendDocument", DOC_CAP)):
            with self.subTest(method=method):
                os.truncate(self.file, cap + 1)  # sparse where the file system allows
                self.assertEqual(self.refused(method, CHAT, str(self.file), "n"),
                                 "file_over_cap")

    def test_bad_store_root_chat_and_file_are_refused(self):
        self.assertEqual(self.refused("sendPhoto", CHAT, str(self.file), "n", root=""),
                         "bad_store_root")
        self.assertEqual(tc.TelegramClient(lambda: TOKEN, CHAT, transport=FakeTransport())
                         .upload("sendPhoto", CHAT, str(self.file), "n"),
                         tc.Refused("bad_store_root"))
        self.assertEqual(self.refused("sendPhoto", CHAT + 1, str(self.file), "n"),
                         "chat_id_mismatch")
        self.assertEqual(self.refused("sendPhoto", True, str(self.file), "n"),
                         "bad_chat_id_type")
        self.assertEqual(self.refused("sendPhoto", CHAT, str(self.store / "none"), "n"),
                         "file_unreadable")
        (self.store / "dir").mkdir()
        self.assertIn(self.refused("sendPhoto", CHAT, str(self.store / "dir"), "n"),
                      ("file_unreadable", "not_a_file"))
        (self.store / "empty").write_bytes(b"")
        self.assertEqual(self.refused("sendPhoto", CHAT, str(self.store / "empty"), "n"),
                         "empty_file")
        self.assertEqual(self.refused("sendPhoto", CHAT, 5, "n"), "bad_path")


class UploadTransportTests(_Store):
    def outcome(self, answer):
        transport = FakeTransport(answer)
        with self.assertLogs("jarvis.telegram_client", "INFO") as logs:
            result = self.client(transport).upload("sendDocument", CHAT, str(self.file), "n")
        self.assertEqual(len(transport.calls), 1)
        self.assertIsInstance(result, tc.Refused)
        for text in (repr(result), "\n".join(logs.output)):
            self.assertNotIn(SECRET, text)
        return result.reason

    def test_failures_are_refused_after_exactly_one_request(self):
        cases = (
            (TimeoutError("slow"), "timeout"),
            (urllib.error.URLError(TimeoutError()), "timeout"),
            (http_error(429, b'{"parameters":{"retry_after":5}}'), "http_status_429"),
            (FakeResponse(b"", 500), "http_status_500"),
            (http_error(302, location="https://evil.example/"), "http_status_302"),
            (FakeResponse(b"", 301), "http_status_301"),
            (FakeResponse(b'{"ok":false}'), "bad_response"),
        )
        for answer, reason in cases:
            with self.subTest(reason=reason, answer=type(answer).__name__):
                self.assertEqual(self.outcome(answer), reason)

    def test_a_token_echoed_by_the_server_or_the_transport_is_redacted(self):
        echo = f'{{"ok":false,"description":"bad bot{TOKEN}"}}'.encode()
        self.assertEqual(self.outcome(http_error(400, echo)), "http_status_400")
        self.assertEqual(self.outcome(OSError(f"refused https://api.telegram.org/bot{TOKEN}/x")),
                         "network")
        self.assertEqual(self.outcome(FakeResponse(echo)), "bad_response")


if __name__ == "__main__":
    unittest.main()
