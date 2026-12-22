"""SVCCTL3: jarvis/run_registry.py - the closed schema-1 record, the atomic register and read_all.

Every test owns a fresh temp root: nothing is written outside it and no process is opened (the default
create_time lookup is mocked wherever register runs without one).
"""
import json
import os
import shutil
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from jarvis import run_registry as R

PID, CT = 1234, 5678


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="svcctl3 reg ş ")
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = tmp
        self.real = os.path.realpath(tmp)
        self.run_dir = os.path.join(self.real, "build", "run")

    def body(self, kind="watch", **kw):
        out = {"schema": 1, "kind": kind, "pid": PID, "create_time": CT, "root": self.real}
        out.update(kw)
        return out

    def raw(self, kind="watch", **kw):
        return json.dumps(self.body(kind, **kw)).encode("utf-8")

    def put(self, name, data):
        os.makedirs(self.run_dir, exist_ok=True)
        with open(os.path.join(self.run_dir, name), "wb") as f:
            f.write(data)

    def refused(self, data, reason, name="watch.json"):
        """parse refuses data, and read_all refuses the whole directory once data is on disk."""
        self.assertEqual(R.parse(name, data, self.root), R.Refused(reason, name))
        self.put(name, data)
        self.assertEqual(R.read_all(self.root), R.Refused(reason, name))

    def record(self, kind="watch", pid=PID, ct=CT):
        return R.Record(kind, pid, ct, self.real)


class InvalidTests(Base):
    def test_valid_record_parses(self):
        self.assertEqual(R.parse("watch.json", self.raw(), self.root), self.record())
        self.assertEqual(R.parse("watch.json", self.raw(), Path(self.root)), self.record())

    def test_extra_key(self):
        self.refused(self.raw(extra=1), "keys")

    def test_missing_key(self):
        for key in sorted(R.KEYS):
            with self.subTest(key=key):
                body = self.body()
                del body[key]
                self.refused(json.dumps(body).encode("utf-8"), "keys")

    def test_wrong_types_bool_included(self):
        for key, value, reason in (("schema", True, "schema"), ("schema", "1", "schema"), ("schema", 1.0, "schema"),
                                   ("kind", 5, "kind"), ("kind", None, "kind"), ("pid", True, "pid"),
                                   ("pid", False, "pid"), ("pid", "1234", "pid"), ("pid", 1234.0, "pid"),
                                   ("create_time", True, "create_time"), ("create_time", "5678", "create_time"),
                                   ("create_time", 5678.0, "create_time"), ("root", None, "root"),
                                   ("root", [self.real], "root"), ("root", 5, "root")):
            with self.subTest(key=key, value=value):
                self.refused(self.raw(**{key: value}), reason)

    def test_single_bom(self):
        self.refused(R.BOM + self.raw(), "bom")

    def test_double_bom(self):
        self.refused(R.BOM + R.BOM + self.raw(), "bom")

    def test_not_strict_utf8(self):
        raw = self.raw()
        for data in (b"\xff" + raw, raw.replace(b'"watch"', b'"w\xed\xa0\x80"'), raw.replace(b'"watch"', b'"\xc0\xae"'),
                     b'{"a": "\x80"}'):
            with self.subTest(data=data[:16]):
                self.assertNotEqual(data, raw)
                self.refused(data, "not utf-8")

    def test_bad_json(self):
        raw = self.raw()
        for data in (b"", b"{", b"{'schema': 1}", raw[:-1], raw + b"x", b"[" * 4000):
            with self.subTest(data=data[:16]):
                self.refused(data, "bad json")
        for data in (b"[]", b"1", b"null", b'"x"'):
            with self.subTest(data=data):
                self.refused(data, "not an object")

    def test_duplicate_key(self):
        raw = self.raw()
        data = raw.replace(b'{"schema": 1,', b'{"schema": 1, "schema": 1,')
        self.assertNotEqual(data, raw)
        self.refused(data, "duplicate key")

    def test_kind_outside_the_enum(self):
        self.assertEqual(R.parse("watch.json", self.raw("WATCH"), self.root), R.Refused("kind", "watch.json"))
        self.refused(self.raw("window"), "kind", "window.json")  # WINCLOSE2: "shell" is a kind now

    def test_kind_differs_from_the_file_stem(self):
        self.refused(self.raw("launch"), "kind/stem")

    def test_pid_range(self):
        for pid in (7, 4, 0, -1, 0x100000000):
            with self.subTest(pid=pid):
                self.refused(self.raw(pid=pid), "pid")
        for pid in (8, 0xFFFFFFFF):
            self.assertEqual(R.parse("watch.json", self.raw(pid=pid), self.root), self.record(pid=pid))

    def test_create_time_and_schema(self):
        for kw, reason in (({"create_time": 0}, "create_time"), ({"create_time": -1}, "create_time"),
                           ({"create_time": 2 ** 64}, "create_time"), ({"schema": 2}, "schema"),
                           ({"schema": 0}, "schema")):
            with self.subTest(kw=kw):
                self.refused(self.raw(**kw), reason)
        self.assertEqual(R.parse("watch.json", self.raw(create_time=2 ** 64 - 1), self.root),
                         self.record(ct=2 ** 64 - 1))

    def test_root_mismatch(self):
        other = tempfile.mkdtemp(prefix="svcctl3 other ")
        self.addCleanup(shutil.rmtree, other, True)
        for root in (os.path.realpath(other), self.real + os.sep, os.path.join(self.real, "build"), ""):
            with self.subTest(root=root):
                self.refused(self.raw(root=root), "root")
        self.assertEqual(R.parse("watch.json", self.raw(), other), R.Refused("root", "watch.json"))

    def test_size_cap(self):
        raw = self.raw()
        self.assertEqual(R.CAP, 4096)
        self.assertEqual(R.parse("watch.json", raw + b" " * (R.CAP - len(raw)), self.root), self.record())
        self.refused(raw + b" " * (R.CAP + 1 - len(raw)), "too large")

    def test_parse_refuses_bad_arguments(self):
        raw = self.raw()
        self.assertEqual(R.parse("watch.txt", raw, self.root), R.Refused("type", "watch.txt"))
        self.assertEqual(R.parse("watch.json", raw.decode("utf-8"), self.root), R.Refused("type", "watch.json"))
        self.assertEqual(R.parse(None, raw, self.root), R.Refused("type", "None"))
        self.assertEqual(R.parse("watch.json", raw, None), R.Refused("root", "watch.json"))
        self.assertEqual(R.parse("watch.json", raw, self.root + "\x00"), R.Refused("root", "watch.json"))


class RegisterTests(Base):
    def test_random_id_is_32_hex_and_new_every_call(self):
        ids = [R.random_id() for _ in range(200)]
        for one in ids:
            self.assertIs(type(one), str)
            self.assertRegex(one, r"\A[0-9a-f]{32}\Z")
        self.assertEqual(200, len(set(ids)))

    def test_round_trip(self):
        for kind, pid, ct in (("watch", 11, 21), ("service_host", 12, 22), ("launch", 13, 23)):
            got = R.register(self.root, kind, pid=pid, create_time=ct)
            self.assertEqual(got, R.Ok(os.path.join(self.run_dir, kind + ".json")))
        self.assertEqual(R.read_all(self.root), R.Records((self.record("launch", 13, 23),
                                                           self.record("service_host", 12, 22),
                                                           self.record("watch", 11, 21))))
        with open(os.path.join(self.run_dir, "watch.json"), "rb") as f:
            self.assertEqual(json.loads(f.read()), self.body(pid=11, create_time=21))
        self.assertEqual(sorted(os.listdir(self.run_dir)), ["launch.json", "service_host.json", "watch.json"])

    def test_default_identity_is_this_process(self):
        with mock.patch.object(R, "_own_create_time", return_value=77) as own:
            got = R.register(Path(self.root), "launch")
        self.assertEqual((type(got), own.call_count), (R.Ok, 1))
        self.assertEqual(R.read_all(self.root), R.Records((self.record("launch", os.getpid(), 77),)))
        with mock.patch.object(R, "_own_create_time", return_value=None):
            self.assertEqual(R.register(self.root, "watch"), R.Refused("create_time", "watch.json"))
        self.assertEqual(os.listdir(self.run_dir), ["launch.json"])

    def test_atomic_write_leaves_no_partial_file(self):
        self.assertIs(type(R.register(self.root, "watch", pid=11, create_time=21)), R.Ok)

        def replace(src, dst):
            raise OSError("disk")
        fs = types.SimpleNamespace(makedirs=os.makedirs, replace=replace, remove=os.remove)
        self.assertEqual(R.register(self.root, "watch", pid=12, create_time=22, fs=fs),
                         R.Refused("write: OSError", "watch.json"))
        self.assertEqual(os.listdir(self.run_dir), ["watch.json"])
        self.assertEqual(R.read_all(self.root), R.Records((self.record("watch", 11, 21),)))

        def remove(path):
            raise OSError("busy")
        fs = types.SimpleNamespace(makedirs=os.makedirs, replace=replace, remove=remove)
        self.assertEqual(R.register(self.root, "watch", pid=12, create_time=22, fs=fs),
                         R.Refused("write: OSError", "watch.json"))
        self.assertEqual(R.read_all(self.root), R.Records((self.record("watch", 11, 21),)))  # a stray tmp is no record

    def test_stale_record_is_overwritten(self):
        self.assertIs(type(R.register(self.root, "service_host", pid=11, create_time=21)), R.Ok)
        self.assertEqual(R.register(self.root, "service_host", pid=12, create_time=22),
                         R.Ok(os.path.join(self.run_dir, "service_host.json")))
        self.assertEqual(R.read_all(self.root), R.Records((self.record("service_host", 12, 22),)))
        self.assertEqual(os.listdir(self.run_dir), ["service_host.json"])

    def test_refusals_write_nothing(self):
        for args, kw, want in (((self.root, "window"), {}, R.Refused("kind")), ((self.root, 5), {}, R.Refused("kind")),
                               ((None, "watch"), {}, R.Refused("root")),
                               ((self.root, "watch"), {"pid": 7}, R.Refused("pid", "watch.json")),
                               ((self.root, "watch"), {"pid": True}, R.Refused("pid", "watch.json")),
                               ((self.root, "watch"), {"pid": 2 ** 32}, R.Refused("pid", "watch.json")),
                               ((self.root, "watch"), {"create_time": 0}, R.Refused("create_time", "watch.json"))):
            with self.subTest(args=args, kw=kw):
                self.assertEqual(R.register(*args, **{"pid": 11, "create_time": 21, **kw}), want)
        self.assertIs(type(R.register(self.root + "\x00", "watch", pid=11, create_time=21)), R.Refused)
        self.assertFalse(os.path.exists(self.run_dir))

    def test_never_raises(self):
        with mock.patch.object(R, "_register", side_effect=RuntimeError("x")):
            self.assertEqual(R.register(self.root, "watch", pid=11, create_time=21), R.Refused("unexpected: RuntimeError"))
        with mock.patch.object(R, "_read_all", side_effect=RuntimeError("x")):
            self.assertEqual(R.read_all(self.root), R.Refused("unexpected: RuntimeError"))


class ReadAllTests(Base):
    def test_missing_directory_is_empty(self):
        self.assertEqual(R.read_all(self.root), R.Records(()))
        self.assertFalse(os.path.exists(self.run_dir))

    def test_one_invalid_record_refuses_all(self):
        R.register(self.root, "watch", pid=11, create_time=21)
        R.register(self.root, "service_host", pid=12, create_time=22)
        self.put("launch.json", R.BOM + self.raw("launch"))
        self.assertEqual(R.read_all(self.root), R.Refused("bom", "launch.json"))

    def test_not_recursive_and_json_only(self):
        R.register(self.root, "watch", pid=11, create_time=21)
        self.put("watch.json.1.ab.tmp", b"{")
        self.put("notes.txt", b"x")
        os.makedirs(os.path.join(self.run_dir, "sub"))
        with open(os.path.join(self.run_dir, "sub", "launch.json"), "wb") as f:
            f.write(b"{")
        os.makedirs(os.path.join(self.run_dir, "service_host.json"))
        self.assertEqual(R.read_all(self.root), R.Records((self.record("watch", 11, 21),)))

    def test_root_and_list_refusals(self):
        self.assertEqual(R.read_all(None), R.Refused("root"))
        os.makedirs(self.run_dir)
        with mock.patch.object(R.os, "listdir", side_effect=PermissionError("x")):
            self.assertEqual(R.read_all(self.root), R.Refused("list: PermissionError"))

    def test_stray_records_are_refused(self):
        other = tempfile.mkdtemp(prefix="svcctl3 other ")
        self.addCleanup(shutil.rmtree, other, True)
        self.put("watch.json", self.raw(root=os.path.realpath(other)))  # copied from another checkout
        self.assertEqual(R.read_all(self.root), R.Refused("root", "watch.json"))
        self.put("watch.json", self.raw("launch"))  # renamed to another kind
        self.assertEqual(R.read_all(self.root), R.Refused("kind/stem", "watch.json"))

    def test_source_has_no_localappdata(self):
        text = Path(R.__file__).read_text(encoding="utf-8")
        self.assertNotIn("LOCALAPPDATA", text.upper())


if __name__ == "__main__":
    unittest.main()
