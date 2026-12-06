"""FACESPEAKBIND1A: the shared speech_available flag and the speech chunk fetch (remote and local).

Fakes only: a scripted opener (no sockets), an in-memory outbox, a fake speaker. Nothing touches disk
except the temp dirs ls.Case makes for its log.
"""

from __future__ import annotations

import ast
import threading
import unittest
from pathlib import Path

from jarvis.face import net_client, outbox, port, wire
from tests import test_face_local_service as ls
from tests import test_face_speak_port as sp
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]
KEY = "K" * 32
JOB = "%032x" % 7
CAP = net_client.MAX_SPEECH_BYTES
A = sp.A
B = getattr(sp, "B", port.LOCAL_DEVICE)
BAD_JOBS = tuple(HOSTILE_TEXT) + ("0" * 31, "0" * 33, "A" * 32, "0" * 31 + "\n", "０" * 32, "../" + "0" * 29,
                                  b"0" * 32, None, 7)
BAD_INDEXES = tuple(HOSTILE_NUMBERS) + (-1, 256, 1.0, "0")


class Resp:
    """http.client.HTTPResponse stand-in: a status, an optional Content-Length, size bytes made on demand."""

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


class Opener:
    def __init__(self, *answers):
        self.answers, self.reqs = list(answers), []

    @property
    def calls(self):
        return len(self.reqs)

    def open(self, req, timeout=None):
        self.reqs.append(req)
        answer = self.answers[min(len(self.reqs), len(self.answers)) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def remote(*answers, key=KEY):
    opener = Opener(*answers)
    return net_client.RemoteService("127.0.0.1", 47123, key, opener=opener), opener


def envelope(view):
    for boot in ("0" * 32, "0" * 16, "a" * 8, "boot"):
        try:
            return wire.encode_view(boot, 1, view)
        except wire.WireError:
            continue
    raise AssertionError("no boot accepted")


class RemoteFetchTests(unittest.TestCase):
    def test_bad_job_or_index_refused_before_any_request(self):  # negative 2
        svc, opener = remote(Resp(200, 3))
        each(self, BAD_JOBS, lambda job: self.assertIs(type(svc.fetch_speech(job, 0)), port.Refusal))
        each(self, BAD_INDEXES, lambda i: self.assertIs(type(svc.fetch_speech(JOB, i)), port.Refusal))
        self.assertEqual(opener.calls, 0)

    def test_one_get_to_the_outbox_route_with_the_key(self):
        svc, opener = remote(Resp(200, 3))
        self.assertEqual(svc.fetch_speech(JOB, 3), b"sss")
        req = opener.reqs[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertTrue(req.full_url.endswith("/blob/out/speech/%s/3" % JOB))
        self.assertIsNone(req.data)
        self.assertEqual(req.get_header("Authorization"), "Bearer " + KEY)

    def test_no_cache_two_fetches_two_requests(self):
        svc, opener = remote(Resp(200, 2), Resp(200, 2))
        self.assertEqual(svc.fetch_speech(JOB, 0), b"ss")
        self.assertEqual(svc.fetch_speech(JOB, 0), b"ss")
        self.assertEqual(opener.calls, 2)

    def test_gone_after_exactly_one_request(self):  # negative 3, acceptance 2
        for status in (404, 410):
            with self.subTest(status=status):
                svc, opener = remote(Resp(status), Resp(200, 1))
                self.assertEqual(svc.fetch_speech(JOB, 0), port.Refusal("gone"))
                self.assertEqual(opener.calls, 1)

    def test_status_map_never_retried(self):
        for status, reason in ((409, "not_ready"), (429, "busy"), (500, "status"), (204, "status")):
            with self.subTest(status=status):
                svc, opener = remote(Resp(status), Resp(200, 1))
                self.assertEqual(svc.fetch_speech(JOB, 0), port.Refusal(reason))
                self.assertEqual(opener.calls, 1)

    def test_401_unpairs_once(self):
        svc, opener = remote(Resp(401), Resp(200, 1))
        self.assertEqual(svc.fetch_speech(JOB, 0), port.Refusal("unpaired"))
        self.assertIsNone(svc._key)
        self.assertEqual(svc.fetch_speech(JOB, 0), port.Refusal("unpaired"))
        self.assertEqual(opener.calls, 1)

    def test_unpaired_makes_no_request(self):
        svc, opener = remote(Resp(200, 1), key=None)
        self.assertEqual(svc.fetch_speech(JOB, 0), port.Refusal("unpaired"))
        self.assertEqual(opener.calls, 0)

    def test_content_length_over_cap_reads_nothing(self):  # negative 4
        resp = Resp(200, 10, length=str(CAP + 1))
        svc, _ = remote(resp)
        self.assertEqual(svc.fetch_speech(JOB, 0), port.Refusal("too_large"))
        self.assertEqual(resp.reads, 0)

    def test_streamed_body_stops_at_the_cap(self):  # negative 4
        resp = Resp(200, CAP + 8 * net_client._CHUNK)
        svc, _ = remote(resp)
        self.assertEqual(svc.fetch_speech(JOB, 0), port.Refusal("too_large"))
        self.assertLessEqual(resp.served, CAP + net_client._CHUNK)

    def test_exactly_the_cap_is_bytes(self):
        svc, _ = remote(Resp(200, CAP, length=str(CAP)))
        self.assertEqual(len(svc.fetch_speech(JOB, 0)), CAP)

    def test_transport_failure_is_a_refusal(self):
        for exc in (OSError("down"), RuntimeError("odd"), ValueError("bad")):
            with self.subTest(exc=type(exc).__name__):
                svc, opener = remote(exc)
                self.assertEqual(svc.fetch_speech(JOB, 0), port.Refusal("unreachable"))
                self.assertEqual(opener.calls, 1)


class LocalFetchTests(ls.Case):
    def setUp(self):
        self.assertTrue(port.is_device(A) and port.is_device(B) and A != B)
        self.svc = self.service(outbox=outbox.Outbox(clock=lambda: 0.0))

    def test_own_chunk_is_bytes(self):
        self.assertIs(self.svc.outbox.put(A, "speech", JOB, 0, b"abc"), True)
        self.assertEqual(self.svc.fetch_speech(A, JOB, 0), b"abc")

    def test_other_device_job_answers_like_a_missing_one(self):  # negative 5, acceptance 3
        self.assertIs(self.svc.outbox.put(A, "speech", JOB, 0, b"abc"), True)
        theirs = self.svc.fetch_speech(B, JOB, 0)
        self.assertEqual(theirs, port.Refusal("gone"))
        self.assertEqual(theirs, self.svc.fetch_speech(A, "%032x" % 8, 0))

    def test_announced_chunk_is_not_ready(self):
        self.assertIs(self.svc.outbox.put(A, "speech", JOB, 0, None), True)
        self.assertEqual(self.svc.fetch_speech(A, JOB, 0), port.Refusal("not_ready"))

    def test_bad_input_is_malformed(self):
        self.svc.outbox.put(A, "speech", JOB, 0, b"abc")
        malformed = port.Refusal("malformed")
        each(self, BAD_JOBS, lambda job: self.assertEqual(self.svc.fetch_speech(A, job, 0), malformed))
        each(self, BAD_INDEXES, lambda i: self.assertEqual(self.svc.fetch_speech(A, JOB, i), malformed))
        each(self, tuple(HOSTILE_TEXT) + tuple(HOSTILE_NUMBERS),
             lambda d: self.assertIs(type(self.svc.fetch_speech(d, JOB, 0)), port.Refusal))

    def test_busy_when_reads_are_exhausted(self):
        self.svc.outbox.put(A, "speech", JOB, 0, b"abc")
        held = [self.svc.outbox.acquire(A) for _ in range(outbox.MAX_CONCURRENT)]
        self.assertEqual(held, [True] * outbox.MAX_CONCURRENT)
        try:
            self.assertEqual(self.svc.fetch_speech(A, JOB, 0), port.Refusal("busy"))
        finally:
            for _ in held:
                self.svc.outbox.release(A)
        self.assertEqual(self.svc.fetch_speech(A, JOB, 0), b"abc")


class SpeechFlagTests(ls.Case):
    def test_no_speaker_no_flag_on_the_wire(self):  # negative 1
        view = self.service().view()
        self.assertIs(view.speech_available, False)
        self.assertNotIn(b"speech_available", envelope(view))

    def test_speaker_flag_is_shared_and_round_trips(self):  # acceptance 1
        svc = self.service(speaker=sp.FakeSpeaker([]), said=[], outbox=outbox.Outbox(clock=lambda: 0.0),
                           speak_wait=0.0)
        for device in (None, A, B):
            with self.subTest(device=device):
                view = svc.view(device)
                self.assertIs(view.speech_available, True)
                self.assertIs(wire.decode_view(envelope(view))[2].speech_available, True)


class FetchRaceTests(ls.Case):  # CK10: readers above MAX_CONCURRENT while the job is replaced
    def test_concurrent_fetch_and_replace(self):
        svc = self.service(outbox=outbox.Outbox(clock=lambda: 0.0))
        svc.outbox.put(A, "speech", JOB, 0, b"x" * 10)
        results, errors, gate = [], [], threading.Barrier(9)

        def reader():
            gate.wait(10)
            for _ in range(60):
                try:
                    results.append(svc.fetch_speech(A, JOB, 0))
                except Exception as exc:  # noqa: BLE001 - recorded and asserted empty
                    errors.append(exc)

        def writer():
            gate.wait(10)
            for i in range(60):
                svc.outbox.put(A, "speech", "%032x" % (i + 100), 0, b"y")
                svc.outbox.put(A, "speech", JOB, 0, b"x" * 10)

        threads = [threading.Thread(target=reader) for _ in range(8)] + [threading.Thread(target=writer)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
            self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8 * 60)
        for r in results:
            self.assertTrue(r == b"x" * 10 or (type(r) is port.Refusal and r.reason in ("busy", "gone", "not_ready")),
                            r)
        self.assertEqual(svc.outbox._reading, {})


class NoDiskTests(unittest.TestCase):  # negative 6, acceptance 4: no file write, no log in the fetch paths
    BANNED_CALLS = {"open", "print"}
    BANNED_ATTRS = {"write", "write_bytes", "write_text", "writelines", "dump", "mkstemp", "NamedTemporaryFile",
                    "debug", "info", "warning", "error", "exception", "log", "critical"}
    BANNED_NAMES = {"logging", "tempfile", "shutil", "os"}

    def functions(self, rel, names):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        found = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name in names}
        self.assertEqual(set(found), set(names), rel)
        return found.values()

    def test_fetch_paths_never_touch_disk_or_logs(self):
        for fn in (*self.functions("jarvis/face/net_client.py", {"fetch_speech", "_call", "_read"}),
                   *self.functions("jarvis/face/local_service.py", {"fetch_speech"})):
            for node in ast.walk(fn):
                with self.subTest(fn=fn.name, line=getattr(node, "lineno", 0)):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                        self.assertNotIn(node.func.id, self.BANNED_CALLS)
                    if isinstance(node, ast.Attribute):
                        self.assertNotIn(node.attr, self.BANNED_ATTRS)
                    if isinstance(node, ast.Name):
                        self.assertNotIn(node.id, self.BANNED_NAMES)


if __name__ == "__main__":
    unittest.main()
