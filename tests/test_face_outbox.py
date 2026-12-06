"""SPEAKBLOB0: per-device outbox, its wire path, the net route and the local in-process fetch."""
import ast
import glob
import pathlib
import threading
import unittest
from types import SimpleNamespace

from jarvis.face import outbox, wire
from jarvis.face.local_service import LocalService
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each
from tests.test_face_net_server import LINE, TAIL, FakeConn, Harness, req

JOB = "0123456789abcdef0123456789abcdef"
JOB2 = "fedcba9876543210fedcba9876543210"
ROOT = pathlib.Path(__file__).resolve().parent.parent


def path(job=JOB, index="0", kind="speech"):
    return f"/blob/out/{kind}/{job}/{index}"


class OutboxTest(unittest.TestCase):
    def setUp(self):
        self.t = [0.0]
        self.ob = outbox.Outbox(clock=lambda: self.t[0])

    def test_put_get_never_deletes_and_new_job_replaces(self):
        self.assertIs(self.ob.put("a", "speech", JOB, 0, b"wav"), True)
        self.assertEqual(self.ob.get("a", "speech", JOB, 0), b"wav")
        self.assertEqual(self.ob.get("a", "speech", JOB, 0), b"wav")
        self.assertIs(self.ob.put("a", "speech", JOB2, 0, b"new"), True)
        self.assertEqual(self.ob.get("a", "speech", JOB, 0), outbox.Refused("not_found"))
        self.assertEqual(self.ob.get("a", "speech", JOB2, 0), b"new")

    def test_other_device_missing_and_not_ready(self):
        self.ob.put("a", "speech", JOB, 0, b"x")
        self.ob.put("a", "speech", JOB, 1, None)
        self.assertEqual(self.ob.get("b", "speech", JOB, 0), outbox.Refused("not_found"))
        self.assertEqual(self.ob.get("a", "speech", JOB, 2), outbox.Refused("not_found"))
        self.assertEqual(self.ob.get("a", "speech", JOB, 1), outbox.Refused("not_ready"))
        self.assertEqual(outbox.status(self.ob.get("a", "speech", JOB, 1)), 409)
        self.assertEqual(outbox.status(outbox.Refused("busy")), 429)
        self.assertEqual(outbox.status(None), 404)

    def test_caps_refuse_the_put(self):
        big = b"x" * outbox.ITEM_CAP
        self.assertEqual(self.ob.put("a", "speech", JOB, 0, big + b"x"), outbox.Refused("too_big"))
        for i in range(8):
            self.assertIs(self.ob.put("a", "speech", JOB, i, big), True)
        self.assertEqual(self.ob.put("a", "speech", JOB, 8, b"x"), outbox.Refused("device_cap"))
        for i in range(8):
            self.assertIs(self.ob.put("b", "speech", JOB, i, big), True)
        self.assertEqual(self.ob.put("c", "speech", JOB, 0, b"x"), outbox.Refused("total_cap"))
        self.assertEqual(self.ob.get("c", "speech", JOB, 0), outbox.Refused("not_found"))

    def test_ttl_drops_and_put_refreshes(self):
        self.ob.put("a", "speech", JOB, 0, b"x")
        self.t[0] = 500.0
        self.ob.put("a", "speech", JOB, 1, b"y")
        self.t[0] = 900.0
        self.assertEqual(self.ob.get("a", "speech", JOB, 0), b"x")
        self.t[0] = 1100.0
        self.assertEqual(self.ob.purge(), 1)
        self.assertEqual(self.ob.get("a", "speech", JOB, 0), outbox.Refused("not_found"))

    def test_hostile_inputs_are_refused_not_raised(self):
        each(self, HOSTILE_NUMBERS + (256, -1, "0", None), lambda v: self.assertEqual(
            self.ob.put("a", "speech", JOB, v, b"x"), outbox.Refused("bad_input")))
        each(self, HOSTILE_TEXT + ("", "a/b", "a" * 129), lambda v: self.assertEqual(
            self.ob.put(v, "speech", JOB, 0, b"x"), outbox.Refused("bad_input")))
        each(self, (JOB[:31], JOB + "0", JOB.upper(), JOB + "\n", None), lambda v: self.assertEqual(
            self.ob.get("a", "speech", v, 0), outbox.Refused("not_found")))
        self.assertEqual(self.ob.put("a", "file", JOB, 0, b"x"), outbox.Refused("bad_input"))
        self.assertEqual(self.ob.put("a", "speech", JOB, 0, "text"), outbox.Refused("bad_input"))

    def test_acquire_caps_concurrent_reads(self):
        self.assertIs(self.ob.acquire("a"), True)
        self.assertIs(self.ob.acquire("a"), True)
        self.assertEqual(self.ob.acquire("a"), outbox.Refused("busy"))
        self.assertIs(self.ob.acquire("b"), True)
        self.ob.release("a")
        self.assertIs(self.ob.acquire("a"), True)


class ParseTest(unittest.TestCase):
    def test_good_and_bad_paths(self):
        self.assertEqual(wire.parse_outbox_path(path(index="255")), ("speech", JOB, 255))
        self.assertEqual(wire.parse_outbox_path(path()), ("speech", JOB, 0))
        bad = [path(JOB[:31]), path(JOB + "0"), path(JOB.upper()), path(index="256"), path(index="01"),
               path(index="-1"), path(index=" 1"), path(index="+1"), path(index="1000"), path(kind="file"),
               path() + "\n", path() + "/", None, 7]
        each(self, bad, lambda p: self.assertIsNone(wire.parse_outbox_path(p)))


class NetTest(unittest.TestCase):
    def setUp(self):
        self.t = [0.0]
        self.ob = outbox.Outbox(clock=lambda: self.t[0])
        self.h = Harness(self, outbox=self.ob)
        self.device, self.key = self.h.pair()

    def get(self, target=None, key=None, extra=""):
        return self.h.ask(req("GET", target or path(), key=key or self.key, extra=extra))

    def test_200_headers_and_exact_length_then_read_again(self):
        self.ob.put(self.device, "speech", JOB, 0, b"RIFFdata")
        conn = FakeConn(req("GET", path(), key=self.key))
        self.h.server.handle_connection(conn, TAIL)
        head, _, body = conn.sent.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        self.assertTrue(lines[0].startswith(b"HTTP/1.1 200"))
        for line in (b"Content-Type: audio/wav", b"Cache-Control: no-store", b"X-Content-Type-Options: nosniff",
                     b"Content-Length: 8"):
            self.assertIn(line, lines)
        self.assertEqual(body, b"RIFFdata")
        self.assertEqual(self.get(), (200, b"RIFFdata"))  # reading does not delete
        self.assertEqual(self.ob._reading, {})  # slots released after the send
        line = self.h.lines[-1]
        self.assertRegex(line, LINE)
        self.assertIn("route=blob/out/speech/01234567/0 ", line)
        self.assertNotIn(JOB, line)

    def test_401_for_missing_bad_or_unknown_credentials(self):
        self.ob.put(self.device, "speech", JOB, 0, b"x")
        self.assertEqual(self.h.ask(req("GET", path())), (401, b""))
        self.assertEqual(self.get(key="nope"), (401, b""))
        self.assertEqual(self.get(extra="X-Api-Key: x\r\n"), (401, b""))

    def test_404_for_other_device_missing_bad_shape_and_expired(self):
        other, other_key = self.h.pair("tablet")
        self.ob.put(self.device, "speech", JOB, 0, b"x")
        self.assertEqual(self.get(key=other_key), (404, b""))
        for target in (path(index="1"), path(JOB2), path(JOB[:31]), path(JOB + "0"), path(JOB.upper()),
                       path(index="256"), path(index="01"), path(index="-1"), path(kind="file")):
            self.assertEqual(self.get(target), (404, b""), target)
        self.t[0] = outbox.TTL_SECONDS
        self.assertEqual(self.get(), (404, b""))
        self.assertEqual(Harness(self).ask(req("GET", path(), key=self.key))[0], 401)  # other registry

    def test_400_414_405_409_429(self):
        self.ob.put(self.device, "speech", JOB, 0, b"x")
        self.ob.put(self.device, "speech", JOB, 1, None)
        for target in (path() + "?a=1", "/blob/out/speech/%41/0", "/blob/out/speech/../0"):
            self.assertEqual(self.get(target), (400, b""), target)
        with_body = req("GET", path(), key=self.key, extra="Content-Length: 3\r\n") + b"abc"
        self.assertEqual(self.h.ask(with_body), (400, b""))
        self.assertEqual(self.get("/blob/out/speech/" + "a" * 120), (414, b""))
        self.assertEqual(self.h.ask(req("POST", path(), b"", self.key))[0], 405)
        self.assertEqual(self.get(path(index="1")), (409, wire.OUTBOX_NOT_READY))
        self.ob.acquire(self.device)
        self.ob.acquire(self.device)
        self.assertEqual(self.get(), (429, b""))
        self.ob.release(self.device)
        self.assertEqual(self.get(), (200, b"x"))

    def test_no_outbox_is_404(self):
        h = Harness(self)
        device, key = h.pair()
        self.assertEqual(h.ask(req("GET", path(), key=key)), (404, b""))


class LocalFetchTest(unittest.TestCase):
    def test_codes(self):
        ob = outbox.Outbox()
        svc = SimpleNamespace(outbox=ob)
        ob.put("local", "speech", JOB, 0, b"w")
        ob.put("local", "speech", JOB, 1, None)
        self.assertEqual(LocalService.fetch(svc, "speech", JOB, 0), (200, b"w"))
        self.assertEqual(LocalService.fetch(svc, "speech", JOB, 1), (409, b""))
        self.assertEqual(LocalService.fetch(svc, "speech", JOB, 2), (404, b""))
        self.assertEqual(LocalService.fetch(svc, "speech", JOB.upper(), 0), (404, b""))
        ob.put("phone", "speech", JOB2, 0, b"p")
        self.assertEqual(LocalService.fetch(svc, "speech", JOB2, 0), (404, b""))
        self.assertEqual(ob._reading, {})
        ob.acquire("local")
        ob.acquire("local")
        self.assertEqual(LocalService.fetch(svc, "speech", JOB, 0), (429, b""))


class StaticImportTest(unittest.TestCase):
    def test_brain_and_telegram_modules_cannot_import_outbox(self):
        for pattern in ("jarvis/brain_*.py", "jarvis/talk_tg_*.py", "jarvis/telegram_*.py"):
            files = glob.glob(str(ROOT / pattern))
            self.assertTrue(files, pattern)
            for name in files:
                tree = ast.parse(pathlib.Path(name).read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    mods = [a.name for a in node.names] if isinstance(node, ast.Import) else []
                    if isinstance(node, ast.ImportFrom):
                        mods = [f"{node.module or ''}.{a.name}" for a in node.names]
                    for mod in mods:
                        self.assertNotIn("outbox", mod, name)


class RaceTest(unittest.TestCase):
    def run_all(self, jobs):
        threads = [threading.Thread(target=job) for job in jobs]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)

    def test_two_gets_same_device(self):
        ob = outbox.Outbox()
        h = Harness(self, outbox=ob)
        device, key = h.pair()
        ob.put(device, "speech", JOB, 0, b"abc")
        results = []
        self.run_all([lambda: results.append(h.ask(req("GET", path(), key=key)))] * 2)
        self.assertEqual(results, [(200, b"abc")] * 2)
        self.assertEqual(ob._reading, {})

    def test_get_during_purge(self):
        t = [0.0]
        ob = outbox.Outbox(clock=lambda: t[0])
        ob.put("a", "speech", JOB, 0, b"x")
        seen = []

        def reader():
            for _ in range(500):
                seen.append(ob.get("a", "speech", JOB, 0))

        def purger():
            for step in range(500):
                t[0] = step * 2.0
                ob.purge()

        self.run_all([reader, purger])
        self.assertTrue(all(r == b"x" or r == outbox.Refused("not_found") for r in seen))
        self.assertEqual(ob.get("a", "speech", JOB, 0), outbox.Refused("not_found"))

    def test_two_devices_different_jobs(self):
        ob = outbox.Outbox()
        h = Harness(self, outbox=ob)
        (a, ka), (b, kb) = h.pair("a"), h.pair("b")
        ob.put(a, "speech", JOB, 0, b"A")
        ob.put(b, "speech", JOB2, 0, b"B")
        results = {}
        self.run_all([lambda: results.__setitem__("a", h.ask(req("GET", path(JOB), key=ka))),
                      lambda: results.__setitem__("b", h.ask(req("GET", path(JOB2), key=kb))),
                      lambda: results.__setitem__("x", h.ask(req("GET", path(JOB2), key=ka)))])
        self.assertEqual(results, {"a": (200, b"A"), "b": (200, b"B"), "x": (404, b"")})


if __name__ == "__main__":
    unittest.main()
