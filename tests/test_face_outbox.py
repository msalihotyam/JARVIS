"""SPEAKBLOB0: per-device outbox, its wire path, the net route and the local in-process fetch."""
import ast
import glob
import pathlib
import threading
import unittest
from types import SimpleNamespace

from jarvis.face import net_server, outbox, wire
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

    def test_slots_use_the_key_check_of_put_and_get(self):
        class Text(str):
            pass

        devices = HOSTILE_TEXT + ("", "a/b", "a" * 129, "a\n", "\uff41", Text("a"), b"a", None, 7, ["a"])
        kinds = ("file", "", "Speech", "output ", "output\n", Text("output"), b"output", None, 0, True, ["output"], {})
        self.assertIs(self.ob.acquire("a", "output"), True)
        before = dict(self.ob._reading)

        def refused(device, kind):
            self.assertEqual(self.ob.put(device, kind, JOB, 0, b"x"), outbox.Refused("bad_input"))
            self.assertEqual(self.ob.acquire(device, kind), outbox.Refused("bad_input"))
            self.assertIsNone(self.ob.release(device, kind))
            self.assertEqual(self.ob._reading, before)

        each(self, devices, lambda v: refused(v, "output"))
        each(self, kinds, lambda v: refused("a", v))
        self.assertEqual(outbox.status(self.ob.acquire("a", "file")), 404)
        self.ob.release("a", "output")
        self.assertEqual(self.ob._reading, {})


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


class OutputKindTest(unittest.TestCase):
    """CHATFILEGATE1: the second kind, "output", beside "speech" in one box."""

    def setUp(self):
        self.t = [0.0]
        self.ob = outbox.Outbox(clock=lambda: self.t[0])

    def test_unknown_kind_refused(self):
        each(self, HOSTILE_TEXT + ("", "file", "Output", "output ", "outputs", None, 7, ["output"], b"output"), lambda v: (
            self.assertEqual(self.ob.put("a", v, JOB, 0, b"x"), outbox.Refused("bad_input")),
            self.assertEqual(self.ob.get("a", v, JOB, 0), outbox.Refused("not_found"))))
        class Kind(str):
            pass

        self.assertEqual(self.ob.put("a", Kind("output"), JOB, 0, b"x"), outbox.Refused("bad_input"))
        for kind in ("file", "Output", "outputs", ""):
            with self.subTest(kind=kind):
                self.assertIsNone(wire.parse_outbox_path(path(kind=kind)))
        self.assertEqual(wire.parse_outbox_path(path(kind="output")), ("output", JOB, 0))
        self.assertEqual(wire.OUTBOX_KINDS, outbox.KINDS)

    def test_a_job_of_one_kind_is_not_found_as_the_other(self):
        self.ob.put("a", "output", JOB, 0, b"file")
        self.assertEqual(self.ob.get("a", "speech", JOB, 0), outbox.Refused("not_found"))
        self.assertEqual(self.ob.get("b", "output", JOB, 0), outbox.Refused("not_found"))

    def test_both_kinds_share_the_device_cap(self):
        big = b"x" * outbox.ITEM_CAP
        for i in range(7):
            self.assertIs(self.ob.put("a", "speech", JOB, i, big), True)
        self.assertIs(self.ob.put("a", "output", JOB2, 0, big), True)
        self.assertEqual(self.ob.put("a", "output", JOB2, 1, b"x"), outbox.Refused("device_cap"))
        self.assertEqual(self.ob.put("a", "speech", JOB, 7, b"x"), outbox.Refused("device_cap"))
        self.assertEqual(self.ob.get("a", "speech", JOB, 6), big)
        self.assertEqual(self.ob.get("a", "output", JOB2, 0), big)
        self.assertIs(self.ob.put("a", "output", JOB, 0, big), True)  # a new output job frees only the old one

    def test_both_kinds_share_the_total_cap(self):
        big = b"x" * outbox.ITEM_CAP
        for device in ("a", "b"):
            for kind in ("speech", "output"):
                for i in range(4):
                    self.assertIs(self.ob.put(device, kind, JOB, i, big), True)
        for kind in ("speech", "output"):
            with self.subTest(kind=kind):
                self.assertEqual(self.ob.put("c", kind, JOB, 0, b"x"), outbox.Refused("total_cap"))

    def test_the_total_cap_counts_this_devices_other_kind(self):
        big = b"x" * outbox.ITEM_CAP
        for device, kind, count in (("a", "speech", 8), ("b", "speech", 1), ("c", "speech", 7)):
            for i in range(count):
                self.assertIs(self.ob.put(device, kind, JOB, i, big), True)
        self.assertEqual(self.ob.put("c", "output", JOB, 0, b"x"), outbox.Refused("total_cap"))  # c is under its own cap

    def test_output_keeps_the_speech_job(self):
        self.ob.put("a", "speech", JOB, 0, b"wav")
        self.ob.put("a", "speech", JOB, 1, None)
        for job in (JOB2, JOB, "0" * 32):
            self.assertIs(self.ob.put("a", "output", job, 0, b"file"), True)
        self.assertEqual(self.ob.get("a", "speech", JOB, 0), b"wav")
        self.assertEqual(self.ob.get("a", "speech", JOB, 1), outbox.Refused("not_ready"))
        self.assertEqual(self.ob.get("a", "output", JOB, 0), outbox.Refused("not_found"))

    def test_speech_keeps_the_output_job(self):
        self.ob.put("a", "output", JOB, 0, b"file")
        for job in (JOB2, JOB, "0" * 32):
            self.assertIs(self.ob.put("a", "speech", job, 0, b"wav"), True)
        self.assertEqual(self.ob.get("a", "output", JOB, 0), b"file")

    def test_each_kind_expires_on_its_own_clock(self):
        self.ob.put("a", "speech", JOB, 0, b"wav")
        self.t[0] = 500.0
        self.ob.put("a", "output", JOB, 0, b"file")  # does not refresh the speech job
        self.t[0] = 700.0
        self.assertEqual(self.ob.get("a", "speech", JOB, 0), outbox.Refused("not_found"))
        self.assertEqual(self.ob.get("a", "output", JOB, 0), b"file")
        self.t[0] = 1200.0
        self.assertEqual(self.ob.get("a", "output", JOB, 0), outbox.Refused("not_found"))

    def test_read_slots_are_per_kind(self):
        for _ in range(outbox.MAX_CONCURRENT):
            self.assertIs(self.ob.acquire("a", "output"), True)
        self.assertEqual(self.ob.acquire("a", "output"), outbox.Refused("busy"))
        self.assertIs(self.ob.acquire("a"), True)  # a speech read never waits for a file download
        self.ob.release("a")
        self.assertEqual(self.ob.acquire("a", "output"), outbox.Refused("busy"))
        for _ in range(outbox.MAX_CONCURRENT):
            self.ob.release("a", "output")
        self.assertEqual(self.ob._reading, {})

    def test_local_window_reads_its_own_output(self):
        window = SimpleNamespace(outbox=self.ob)
        self.ob.put("local", "output", JOB, 0, b"file")
        self.assertEqual(LocalService.fetch(window, "output", JOB, 0), (200, b"file"))
        self.assertEqual(LocalService.fetch(window, "speech", JOB, 0)[0], 404)


class OutputNetTest(unittest.TestCase):
    """The same door, headers and refusals for kind "output"."""

    setUp, get = NetTest.setUp, NetTest.get

    def test_no_key_refused(self):
        self.ob.put(self.device, "output", JOB, 0, b"gizli")
        for key in (None, "x" * 43):
            with self.subTest(key=key):
                status, body = self.h.ask(req("GET", path(kind="output"), key=key))
                self.assertEqual(status, 401)
                self.assertNotIn(b"gizli", body)

    def test_other_device_gets_404(self):
        self.ob.put("someone-else", "output", JOB, 0, b"gizli")
        self.assertEqual(self.get(path(kind="output"))[0], 404)
        self.ob.put(self.device, "output", JOB, 0, b"file")
        self.assertEqual(self.get(path(kind="output")), (200, b"file"))
        for target in (path(), path(kind="file"), path(kind="output", job=JOB2), path(kind="output", index="1")):
            with self.subTest(target=target):
                self.assertEqual(self.get(target)[0], 404)

    def raw(self, target):
        conn = FakeConn(req("GET", target, key=self.key))
        self.h.server.handle_connection(conn, TAIL)
        head, _, body = conn.sent.partition(b"\r\n\r\n")
        return head.decode("ascii").split("\r\n"), body

    def test_output_header_is_octet_stream(self):
        self.ob.put(self.device, "output", JOB, 0, b"<svg/>")
        self.ob.put(self.device, "speech", JOB, 0, b"RIFF")
        for kind, ctype, data in (("output", "application/octet-stream", b"<svg/>"), ("speech", "audio/wav", b"RIFF")):
            with self.subTest(kind=kind):
                lines, body = self.raw(path(kind=kind))
                self.assertEqual(body, data)
                for want in ("Content-Type: " + ctype, "Cache-Control: no-store", "X-Content-Type-Options: nosniff",
                             "Content-Length: %d" % len(data)):
                    self.assertIn(want, lines)
                self.assertEqual(sum(line.lower().startswith("content-type:") for line in lines), 1)
        self.assertEqual(self.ob._reading, {})
        for line in self.h.lines:
            self.assertRegex(line, LINE)
            self.assertNotIn(JOB, line)

    def test_a_speech_read_does_not_wait_for_two_file_downloads(self):
        self.ob.put(self.device, "output", JOB, 0, b"file")
        self.ob.put(self.device, "speech", JOB, 0, b"RIFF")
        for _ in range(outbox.MAX_CONCURRENT):
            self.ob.acquire(self.device, "output")
        self.assertEqual(self.get(path(kind="output"))[0], 429)
        self.assertEqual(self.get(path()), (200, b"RIFF"))
        for _ in range(outbox.MAX_CONCURRENT):
            self.ob.release(self.device, "output")
        self.assertEqual(self.get(path(kind="output")), (200, b"file"))
        self.assertEqual(self.ob._reading, {})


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

    def test_new_outputs_never_drop_the_speech_job_on_nitro_and_predator(self):
        """CHATFILEGATE1: file downloads and new output jobs run while the same device reads its speech."""
        ob = outbox.Outbox()
        h = Harness(self, local=True, outbox=ob)
        nitro, key = h.pair()
        local, local_key = h.local
        speech, files = [], []

        def writer(device):
            for n in range(40):
                files.append(ob.put(device, "output", "%032x" % n, 0, b"file"))

        def reader(who, peer):
            for _ in range(20):
                speech.append(h.ask(req("GET", path(), key=who), peer))

        def downloader(who, peer):
            for _ in range(20):
                h.ask(req("GET", path("%032x" % 39, kind="output"), key=who), peer)

        for device in (nitro, local):
            ob.put(device, "speech", JOB, 0, b"RIFF")
        jobs = [lambda d=d: writer(d) for d in (nitro, local)]
        for who, peer in ((key, TAIL), (local_key, net_server.LOOPBACK)):
            jobs += [lambda w=who, p=peer: reader(w, p)] + [lambda w=who, p=peer: downloader(w, p)] * 3
        self.run_all(jobs)
        self.assertEqual(speech, [(200, b"RIFF")] * 40)
        self.assertEqual(files, [True] * 80)
        self.assertEqual(ob._reading, {})
        for who, peer in ((key, TAIL), (local_key, net_server.LOOPBACK)):
            self.assertEqual(h.ask(req("GET", path("%032x" % 39, kind="output"), key=who), peer), (200, b"file"))


if __name__ == "__main__":
    unittest.main()
