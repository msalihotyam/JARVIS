"""FILEBLOB1: the in-memory file blob store and its two gates (Predator local, Nitro tailnet)."""
import builtins
import logging
import threading
import unittest
from unittest import mock

from jarvis.face import dictation, file_blobs, net_server, port, wire
from jarvis.face.file_blobs import MAX_BLOB_BYTES, MAX_PER_DEVICE, MAX_TOTAL_BYTES, TTL_SECONDS, FileBlobs
from tests.adversarial import each
from tests.test_face_dictation import FakeTranscriber
from tests.test_face_net_server import TAIL, Harness, req

LOOP = net_server.LOOPBACK
MARK = b"MARKER-BYTES-7f3a"
NAME = "marker-name-9c1e.txt"
REASONS = {"too_big", "too_many", "unknown_device", "bad_input"}
HEX_ID = r"\A[0-9a-f]{32}\Z"


def tokens(*ids):
    it = iter(ids)
    return lambda n: next(it)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.n = 0
        self.store = FileBlobs(clock=self.clock, token=self.token)
        self.records = []
        handler = logging.Handler(logging.DEBUG)
        handler.emit = self.records.append
        root = logging.getLogger()
        old = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, old)
        self.addCleanup(root.removeHandler, handler)

    def token(self, n):
        self.assertEqual(n, 16)
        self.n += 1
        return f"{self.n:032x}"

    def counts(self):
        return repr(self.store)

    def put_ok(self, device="dev-a", name=NAME, data=MARK):
        blob_id, reason = self.store.put(device, name, data)
        self.assertEqual(reason, "")
        self.assertRegex(blob_id, HEX_ID)
        return blob_id

    def assertNoLeak(self, *texts):
        for text in texts + tuple(r.getMessage() for r in self.records):
            self.assertNotIn(MARK.decode(), str(text))
            self.assertNotIn(NAME, str(text))


class TakeTests(StoreCase):
    def test_put_then_take_once_by_the_owner(self):  # ACC1 ACC2
        blob_id = self.put_ok()
        self.assertEqual(self.counts(), f"FileBlobs(pending=1, bytes={len(MARK)})")
        self.assertEqual(self.store.take(blob_id, "dev-a"), (NAME, MARK))
        self.assertIsNone(self.store.take(blob_id, "dev-a"))  # NEG second take
        self.assertEqual(self.counts(), "FileBlobs(pending=0, bytes=0)")

    def test_wrong_device_take_is_none_and_the_owner_still_takes(self):  # NEG cross-take
        blob_id = self.put_ok()
        others = ["dev-b", "Dev-A", "dev-a ", " dev-a", "dev-а", "", None, 1, b"dev-a", ["dev-a"]]
        each(self, others, lambda d: self.assertIsNone(self.store.take(blob_id, d)))
        self.assertEqual(self.store.take(blob_id, "dev-a"), (NAME, MARK))

    def test_unknown_and_malformed_ids_look_alike(self):  # ACC3
        self.store = FileBlobs(clock=self.clock, token=tokens("ab" * 16))  # letters, so upper() differs
        blob_id = self.put_ok()
        bad = ["f" * 32, blob_id.upper(), blob_id[:31], blob_id + "0", "", None, 7, blob_id.encode()]
        each(self, bad, lambda b: self.assertIsNone(self.store.take(b, "dev-a")))
        self.assertEqual(self.store.take(blob_id, "dev-a"), (NAME, MARK))

    def test_expired_blob_is_gone_and_its_bytes_released(self):  # NEG expiry
        blob_id = self.put_ok()
        self.clock.t += TTL_SECONDS - 1
        keep = self.put_ok(device="dev-b")
        self.clock.t += 2  # first blob is now 601 s old
        self.assertIsNone(self.store.take(blob_id, "dev-a"))
        self.assertEqual(self.counts(), f"FileBlobs(pending=1, bytes={len(MARK)})")
        self.clock.t += TTL_SECONDS
        self.assertIsNone(self.store.take(keep, "dev-b"))
        self.assertEqual(self.counts(), "FileBlobs(pending=0, bytes=0)")

    def test_expiry_on_put_frees_the_device_slot(self):
        for _ in range(MAX_PER_DEVICE):
            self.put_ok()
        self.assertEqual(self.store.put("dev-a", NAME, MARK), ("", "too_many"))
        self.clock.t += TTL_SECONDS
        self.put_ok()
        self.assertEqual(self.counts(), f"FileBlobs(pending=1, bytes={len(MARK)})")


class LimitTests(StoreCase):
    def test_limit_values_are_pinned(self):  # NEG FIX2 F5
        self.assertEqual((MAX_BLOB_BYTES, MAX_PER_DEVICE, MAX_TOTAL_BYTES, TTL_SECONDS),
                         (20 * 1024 * 1024, 4, 80 * 1024 * 1024, 600))

    def grown(self, by):  # another thread resizes the bytearray between the size read and the copy
        def copy(data):
            if by > 0:
                data.extend(bytes(by))
            else:
                del data[by:]
            return builtins.bytes(data)
        return mock.patch.object(file_blobs, "bytes", copy, create=True)

    def test_a_bytearray_grown_past_20_mib_before_the_copy_is_too_big(self):  # NEG FIX2 F1
        with self.grown(1):
            self.assertEqual(self.store.put("dev-a", NAME, bytearray(MAX_BLOB_BYTES)), ("", "too_big"))
        self.assertEqual(self.counts(), "FileBlobs(pending=0, bytes=0)")

    def test_a_resized_bytearray_is_counted_by_its_copy(self):  # NEG FIX2 F1: grow and shrink
        for by, size in ((7, 17), (-4, 6)):
            with self.subTest(by=by):
                self.store = FileBlobs(clock=self.clock, token=self.token)
                with self.grown(by):
                    blob_id = self.put_ok(data=bytearray(10))
                self.assertEqual(self.counts(), f"FileBlobs(pending=1, bytes={size})")
                self.assertEqual(self.store.take(blob_id, "dev-a"), (NAME, bytes(size)))
                self.assertEqual(self.counts(), "FileBlobs(pending=0, bytes=0)")

    def test_a_grown_bytearray_cannot_pass_the_80_mib_total(self):  # NEG FIX2 F1
        big = bytes(MAX_BLOB_BYTES)
        for d in ("d1", "d2", "d3"):
            self.put_ok(device=d, data=big)
        self.put_ok(device="d1", data=b"x")  # the old size (20 MiB - 1) would fit exactly; the grown copy does not
        with self.grown(1):
            self.assertEqual(self.store.put("d4", NAME, bytearray(MAX_BLOB_BYTES - 1)), ("", "too_many"))
        self.assertEqual(self.counts(), f"FileBlobs(pending=4, bytes={3 * MAX_BLOB_BYTES + 1})")

    def test_a_released_memoryview_is_bad_input(self):
        view = memoryview(MARK)
        view.release()
        self.assertEqual(self.store.put("dev-a", NAME, view), ("", "bad_input"))
        self.assertEqual(self.counts(), "FileBlobs(pending=0, bytes=0)")

    def test_an_oversized_buffer_is_refused_before_any_copy(self):  # NEG FIX2 F1 early check
        never = mock.Mock(side_effect=AssertionError("copied"))
        with mock.patch.object(file_blobs, "bytes", never, create=True):
            self.assertEqual(self.store.put("dev-a", NAME, bytearray(MAX_BLOB_BYTES + 1)), ("", "too_big"))
        never.assert_not_called()
        self.assertEqual(self.counts(), "FileBlobs(pending=0, bytes=0)")

    def test_fifth_put_for_one_device_is_too_many_while_another_succeeds(self):  # NEG per-device
        for _ in range(MAX_PER_DEVICE):
            self.put_ok()
        self.assertEqual(self.store.put("dev-a", NAME, MARK), ("", "too_many"))
        self.put_ok(device="dev-b")
        self.assertEqual(self.counts(), f"FileBlobs(pending=5, bytes={5 * len(MARK)})")

    def test_exact_20_mib_is_kept_and_one_more_byte_is_too_big(self):  # NEG size
        big = bytes(MAX_BLOB_BYTES)
        self.assertEqual(self.store.put("dev-a", NAME, big + b"\0"), ("", "too_big"))
        self.assertEqual(self.counts(), "FileBlobs(pending=0, bytes=0)")
        blob_id = self.put_ok(data=big)
        self.assertIs(self.store.take(blob_id, "dev-a")[1], big)  # exact bytes are kept, not copied
        self.assertEqual(self.counts(), "FileBlobs(pending=0, bytes=0)")

    def test_total_over_80_mib_is_too_many_not_too_big(self):  # NEG total
        big = bytes(MAX_BLOB_BYTES)  # one object held four times: 20 MiB of memory, 80 MiB counted
        for d in ("d1", "d2", "d3", "d4"):
            self.put_ok(device=d, data=big)
        self.assertEqual(self.counts(), f"FileBlobs(pending=4, bytes={MAX_TOTAL_BYTES})")
        self.assertEqual(self.store.put("d5", NAME, b"x"), ("", "too_many"))
        self.assertEqual(self.counts(), f"FileBlobs(pending=4, bytes={MAX_TOTAL_BYTES})")

    def test_bad_device_is_unknown_device(self):  # NEG device
        each(self, ["", None, 0, b"dev-a", ["dev-a"]],
             lambda d: self.assertEqual(self.store.put(d, NAME, MARK), ("", "unknown_device")))
        self.assertEqual(self.counts(), "FileBlobs(pending=0, bytes=0)")

    def test_bad_name_and_non_bytes_data_are_bad_input(self):  # NEG data
        each(self, ["", None, 1, b"a.txt"], lambda n: self.assertEqual(self.store.put("d", n, MARK), ("", "bad_input")))
        each(self, ["text", 1, None, [1], (1,), object()],
             lambda x: self.assertEqual(self.store.put("d", NAME, x), ("", "bad_input")))
        self.assertEqual(self.counts(), "FileBlobs(pending=0, bytes=0)")

    def test_bytearray_and_memoryview_are_copied(self):
        for make in (bytearray, lambda b: memoryview(bytearray(b))):
            src = make(MARK)
            blob_id = self.put_ok(data=src)
            src[0] = 0
            name, data = self.store.take(blob_id, "dev-a")
            self.assertIs(type(data), bytes)
            self.assertEqual(data, MARK)


class TokenClockTests(StoreCase):
    def test_a_colliding_token_is_retried_and_never_overwrites(self):  # NEG collision
        a, b = "a" * 32, "b" * 32
        self.store = FileBlobs(clock=self.clock, token=tokens(a, a, b))
        self.assertEqual(self.store.put("dev-a", NAME, MARK), (a, ""))
        self.assertEqual(self.store.put("dev-b", "other.txt", b"other"), (b, ""))
        self.assertEqual(self.store.take(a, "dev-a"), (NAME, MARK))
        self.assertEqual(self.store.take(b, "dev-b"), ("other.txt", b"other"))

    def test_a_bad_token_source_is_bad_input_and_keeps_nothing(self):
        def raising(n):
            raise RuntimeError(NAME)
        live = "c" * 32
        sources = [lambda n: live, lambda n: "C" * 32, lambda n: "g" * 32, lambda n: "a" * 31,
                   lambda n: None, lambda n: b"a" * 32, raising]

        def check(source):
            self.store = FileBlobs(clock=self.clock, token=tokens(live))
            self.store.put("dev-z", "z.txt", b"z")
            self.store._token = source
            self.assertEqual(self.store.put("dev-a", NAME, MARK), ("", "bad_input"))
            self.assertEqual(repr(self.store), "FileBlobs(pending=1, bytes=1)")
            self.assertEqual(self.store.take(live, "dev-z"), ("z.txt", b"z"))
        each(self, sources, check)

    def test_a_bad_clock_never_raises(self):
        def raising():
            raise RuntimeError(NAME)
        each(self, [raising, lambda: None, lambda: "1", lambda: float("nan"), lambda: float("inf"),
                    lambda: -float("inf"), lambda: 10 ** 400, lambda: True], self._bad_clock)

    def test_a_clock_that_turns_bad_later_never_keeps_a_blob_forever(self):  # F2 probe hits 7, 8, 9
        for bad in (float("inf"), 10 ** 400, 0.0, self.clock.t - 1):
            with self.subTest(bad=bad):
                store = FileBlobs(clock=self.clock, token=self.token)
                blob_id = store.put("dev-a", NAME, MARK)[0]
                self.clock.t, good = bad, self.clock.t
                store.put("dev-b", NAME, MARK)  # inf / huge: refused; backwards: sweeps the older blob
                self.clock.t = good
                self.assertEqual(store.put("dev-c", NAME, MARK)[1], "")  # the store still works
                if bad in (0.0, good - 1):
                    self.assertIsNone(store.take(blob_id, "dev-a"))
                else:
                    self.assertEqual(store.take(blob_id, "dev-a"), (NAME, MARK))
                self.assertNoLeak(repr(store))

    def _bad_clock(self, clock):
        store = FileBlobs(clock=clock, token=self.token)
        got = store.put("dev-a", NAME, MARK)
        self.assertEqual(got, ("", "bad_input"))
        self.assertEqual(repr(store), "FileBlobs(pending=0, bytes=0)")
        self.assertIsNone(store.take("1".zfill(32), "dev-a"))
        self.assertNoLeak(repr(store), got)

    def test_an_int_clock_past_2_pow_53_keeps_its_precision(self):  # NEG FIX2 F2
        for age, alive in ((599, True), (600, False), (601, False)):
            with self.subTest(age=age):
                self.clock.t = 2 ** 63
                store = FileBlobs(clock=self.clock, token=self.token)
                blob_id = store.put("dev-a", NAME, MARK)[0]
                self.clock.t = 2 ** 63 + age  # float() maps every one of these back to 2**63
                self.assertEqual(store.take(blob_id, "dev-a"), (NAME, MARK) if alive else None)
                self.assertEqual(repr(store), "FileBlobs(pending=0, bytes=0)")

    def test_a_refused_put_or_take_still_sweeps(self):  # NEG FIX2 F3
        refused = [lambda s: s.put("", NAME, MARK), lambda s: s.put("d", "", MARK), lambda s: s.put("d", NAME, 1),
                   lambda s: s.put("d", NAME, MARK + bytes(MAX_BLOB_BYTES)), lambda s: s.take(None, "dev-a"),
                   lambda s: s.take("f" * 32, None)]

        def check(call):
            self.store = FileBlobs(clock=self.clock, token=self.token)
            self.put_ok()
            self.clock.t += TTL_SECONDS
            call(self.store)
            self.assertEqual(self.counts(), "FileBlobs(pending=0, bytes=0)")
        each(self, refused, check)

    def test_markers_never_leak(self):  # NEG leak
        blob_id = self.put_ok()
        reasons = [self.store.put("", NAME, MARK)[1], self.store.put("d", NAME, 1)[1],
                   self.store.put("d", NAME, MARK + bytes(MAX_BLOB_BYTES))[1]]
        for _ in range(MAX_PER_DEVICE - 1):
            self.put_ok()
        reasons.append(self.store.put("dev-a", NAME, MARK)[1])
        self.assertEqual(set(reasons), REASONS)
        self.assertNoLeak(repr(self.store), str(self.store), *reasons, *(port.Refusal(r) for r in reasons))
        self.assertEqual(self.store.take(blob_id, "dev-a"), (NAME, MARK))


class ThreadTests(StoreCase):
    def test_parallel_puts_hold_every_limit(self):  # ACC5
        store = FileBlobs(clock=self.clock)
        barrier, got, lock = threading.Barrier(16), [], threading.Lock()

        def run(device):
            barrier.wait()
            for _ in range(3):
                out = store.put(device, NAME, MARK)
                with lock:
                    got.append((device, out))
        threads = [threading.Thread(target=run, args=(f"d{i % 2}",)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok = [(d, i) for d, (i, r) in got if not r]
        self.assertEqual(len(ok), 2 * MAX_PER_DEVICE)
        self.assertEqual(len({i for _, i in ok}), len(ok))
        self.assertEqual({r for _, (_, r) in got if r}, {"too_many"})
        self.assertEqual(repr(store), f"FileBlobs(pending={len(ok)}, bytes={len(ok) * len(MARK)})")
        each(self, ok, lambda p: self.assertEqual(store.take(p[1], p[0]), (NAME, MARK)))
        self.assertEqual(repr(store), "FileBlobs(pending=0, bytes=0)")


def blob(h, key, peer, name=NAME, body=MARK):
    head = "".join(f"{k}: {v}\r\n" for k, v in wire.encode_blob_headers("file", name).items())
    return h.ask(req("POST", "/blob", body, key, net_server.BLOB_TYPE, head), peer)


class GateTests(StoreCase):
    def test_predator_local_and_nitro_tailnet_each_take_their_own_blob(self):  # NEG gates
        sink = dictation.AudioSink(FakeTranscriber(), self.store)
        h = Harness(self, local=True, sink=sink)
        local_id, local_key = h.local
        nitro_id, nitro_key = h.pair("nitro")
        ids = {}
        for device, key, peer in ((local_id, local_key, LOOP), (nitro_id, nitro_key, TAIL)):
            status, answer = blob(h, key, peer)
            self.assertEqual(status, 200)
            self.assertNoLeak(answer.decode("latin-1"))
            refusal, ids[device] = wire.decode_blob_response(answer)
            self.assertIsNone(refusal)
        self.assertIsNone(self.store.take(ids[local_id], nitro_id))  # cross-take fails both ways
        self.assertIsNone(self.store.take(ids[nitro_id], local_id))
        self.assertEqual(self.store.take(ids[local_id], local_id), (NAME, MARK))
        self.assertEqual(self.store.take(ids[nitro_id], nitro_id), (NAME, MARK))
        self.assertNoLeak(*h.lines)

    def test_a_fifth_upload_through_the_gate_is_refused_too_many(self):
        h = Harness(self, sink=dictation.AudioSink(FakeTranscriber(), self.store))
        _nitro, key = h.pair("nitro")
        answers = [blob(h, key, TAIL) for _ in range(MAX_PER_DEVICE + 1)]
        self.assertEqual({s for s, _ in answers}, {200})
        decoded = [wire.decode_blob_response(a) for _, a in answers]
        self.assertTrue(all(r is None for r, _ in decoded[:MAX_PER_DEVICE]))
        self.assertEqual(decoded[-1], (port.Refusal("too_many"), None))
        self.assertNoLeak(*h.lines, *(a.decode("latin-1") for _, a in answers))


if __name__ == "__main__":
    unittest.main()
