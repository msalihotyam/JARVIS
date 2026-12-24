"""CONVCTLREQ1 (K49): conveyor control request records. Temp dirs and an injected clock only."""
import ast
import itertools
import json
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import conv_request as cr
from jarvis.conv_request import Refused, Request, Writer, parse
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

if os.name == "nt":
    import _winapi

NOW = 1_800_000_000
EXPECT = "2026-12-06T10:00:00Z"
RID = "0123456789abcdef" * 2
DEVICE = "0123456789abcdef"


def record(**over):
    base = {"v": 1, "id": RID, "action": "pause", "slice": None, "n": None, "origin": "local",
            "device": None, "created": NOW, "expires": NOW + 600, "expect": EXPECT}
    base.update(over)
    return base


def raw(**over):
    return json.dumps(record(**over)).encode("utf-8")


def valid_for(action):
    if action in cr.SLICE_ACTIONS:
        return record(action=action, slice="CONVCTLREQ1")
    return record(action=action, n=3) if action == "set_lanes" else record(action=action)


class ParseTests(unittest.TestCase):
    def refused(self, data, reason=None, now=NOW, **kw):
        result = parse(data, now, **kw)
        self.assertIsInstance(result, Refused)
        if reason is not None:
            self.assertEqual(result.reason, reason)

    def test_a1_exact_schema(self):
        result = parse(raw(), NOW)
        self.assertEqual(result, Request(RID, "pause", None, None, "local", None, NOW, NOW + 600, EXPECT))
        self.refused(raw(note="hi"), "schema")  # N1
        for key in cr.FIELDS:
            rec = record()
            del rec[key]
            self.refused(json.dumps(rec).encode(), "schema")
        self.refused(raw(v=2), "version")
        self.refused(raw(v=True), "version")
        self.refused(b"[]", "schema")

    def test_a2_actions(self):
        self.assertEqual(len(cr.ACTIONS), 8)
        for action in cr.ACTIONS:
            self.assertIsInstance(parse(json.dumps(valid_for(action)).encode(), NOW), Request, action)
        for bad in ("PAUSE", "reboot", "", None, 1):
            self.refused(raw(action=bad), "action")
        each(self, HOSTILE_TEXT, lambda text: self.refused(raw(action=text)))

    def test_a3_slice(self):
        ok = parse(raw(action="hold_slice", slice="A" * 64), NOW)
        self.assertEqual(ok.slice, "A" * 64)
        for bad in ("A" * 65, "abc", "AB\n", "", None, 5, "A B"):
            self.refused(raw(action="hold_slice", slice=bad), "slice")
        self.refused(raw(action="stop_slice"), "slice")  # N3, reader side
        self.refused(raw(action="pause", slice="X1"), "slice")
        self.refused(raw(action="set_lanes", n=2, slice="X1"), "slice")
        each(self, HOSTILE_TEXT, lambda text: self.refused(raw(action="stop_slice", slice=text)))

    def test_a4_n2_lanes(self):
        self.assertEqual(parse(raw(action="set_lanes", n=0), NOW).n, 0)
        for n in (8, 9, 10, 11, 12):
            with self.subTest(n=n):
                self.assertEqual(parse(raw(action="set_lanes", n=n), NOW),
                                 Request(RID, "set_lanes", None, n, "local", None, NOW, NOW + 600, EXPECT))
        for bad in (13, -1, True, False, "3", None):
            self.refused(raw(action="set_lanes", n=bad), "n")
        self.refused(raw(action="pause", n=3), "n")
        each(self, HOSTILE_NUMBERS, lambda value: self.refused(
            json.dumps(record(action="set_lanes", n=value)).encode()))

    def test_a5_id(self):
        for bad in (RID.upper(), RID[:-1], RID + "0", None, 1, "g" * 32):
            self.refused(raw(id=bad), "id")

    def test_a6_origin_device(self):
        self.assertEqual(parse(raw(origin="remote", device=DEVICE), NOW).device, DEVICE)
        self.refused(raw(origin="phone"), "origin")
        self.refused(raw(origin=None), "origin")
        self.refused(raw(origin="remote"), "device")
        self.refused(raw(origin="local", device=DEVICE), "device")
        for bad in (DEVICE.upper(), DEVICE[:-1], DEVICE + "0", 7):
            self.refused(raw(origin="remote", device=bad), "device")

    def test_a7_time(self):
        self.refused(raw(expires=NOW + 599), "time")
        self.refused(raw(expires=NOW + 601), "time")
        self.refused(raw(created=True, expires=601), "time")
        self.refused(raw(created=-1, expires=599), "time")
        self.assertIsInstance(parse(raw(expires=NOW + 60), NOW, ttl=60), Request)
        self.refused(raw(), "time", ttl=60)
        for ttl in (0, -1, True, 1.5, None, cr.MAX_TTL + 1):
            self.refused(raw(), "ttl", ttl=ttl)
        self.refused(json.dumps(record()).replace(str(NOW + 600), "1800000600.0").encode(), "malformed")

    def test_a8_expect(self):
        for good in ("0" * 40, "2026-12-06 10:00:00.123456+03:00", EXPECT):
            self.assertEqual(parse(raw(expect=good), NOW).expect, good)
        for bad in ("0" * 41, "", None, 20261206):
            self.refused(raw(expect=bad), "expect")
        each(self, HOSTILE_TEXT, lambda text: self.refused(raw(expect=text)))

    def test_a9_no_free_text(self):
        self.refused(raw(id="hi there"), "id")
        self.refused(raw(action="hold_slice", slice="hi there"), "slice")
        self.refused(raw(origin="remote", device="hi there"), "device")
        self.refused(raw(expect="hi there"), "expect")

    def test_a10_bytes(self):
        good = raw()
        self.refused(b"\xef\xbb\xbf" + good, "bom")
        text = json.dumps(record(action="set_lanes", n=3))
        self.refused(text.replace('"n": 3', '"n": NaN').encode(), "malformed")
        self.refused(text.replace('"n": 3', '"n": Infinity').encode(), "malformed")
        self.refused(text.replace("{", '{"v": 1, ', 1).encode(), "malformed")
        self.assertIsInstance(parse(good + b" " * (512 - len(good)), NOW), Request)
        self.refused(good + b" " * (513 - len(good)), "too_large")  # in memory, C11
        self.refused(good.replace(b"pause", b"pa\xffse"), "encoding")
        for bad in (good.decode(), None, bytearray(good), memoryview(good)):
            self.refused(bad, "not_bytes")
        self.refused(deep_json(250).encode(), "schema")
        self.refused(deep_json(5000).encode(), "too_large")
        self.refused(b"", "malformed")
        each(self, HOSTILE_JSON, lambda text: self.refused(text.encode()))

    def test_n4_expiry(self):
        self.refused(raw(), "expired", now=NOW + 600)
        self.assertIsInstance(parse(raw(), NOW + 599), Request)
        self.refused(raw(), "future", now=NOW - 1)
        each(self, HOSTILE_NUMBERS, lambda value: self.refused(raw(), now=value))


def counter():
    numbers = itertools.count(1)
    return lambda: f"{next(numbers):032x}"


class WriterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = temp.name
        self.new_root()

    def new_root(self):
        """An empty root under a name never used before: a removed folder can stay for a moment."""
        self.root = Path(tempfile.mkdtemp(dir=self.temp))
        self.folder = self.root / cr.FOLDER

    def names(self):
        return sorted(p.name for p in self.folder.iterdir()) if self.folder.exists() else []

    def test_local_and_remote_same_writer(self):
        writer = Writer(self.root)
        local = writer.submit("set_lanes", n=4, expect=EXPECT, now=NOW)
        remote = writer.submit("stop_slice", slice="CONVCTLREQ1", origin="remote", device=DEVICE,
                               expect=EXPECT, now=NOW + 0.5)
        self.assertIsInstance(local, Request)
        self.assertRegex(local.id, "^[0-9a-f]{32}$")
        self.assertEqual((remote.origin, remote.device, remote.created), ("remote", DEVICE, NOW))
        self.assertEqual(self.names(), sorted([f"{local.id}.json", f"{remote.id}.json"]))
        for request in (local, remote):
            self.assertEqual(parse((self.folder / f"{request.id}.json").read_bytes(), NOW + 1), request)

    def test_n3_refused_request_writes_nothing(self):
        writer = Writer(self.root)
        self.assertEqual(writer.submit("stop_slice", expect=EXPECT, now=NOW), Refused("slice"))
        self.assertEqual(writer.submit("set_lanes", n=13, expect=EXPECT, now=NOW), Refused("n"))
        self.assertEqual(writer.submit("pause", now=NOW), Refused("expect"))
        self.assertEqual(self.names(), [])

    def test_nine_to_twelve_lanes_are_written(self):  # ORCH-LANECAP2FIX2 F1
        writer = Writer(self.root)
        for n in (9, 10, 11, 12):
            with self.subTest(n=n):
                request = writer.submit("set_lanes", n=n, expect=EXPECT, now=NOW)
                self.assertIsInstance(request, Request)
                self.assertEqual(parse((self.folder / f"{request.id}.json").read_bytes(), NOW + 1).n, n)
        self.assertEqual(len(self.names()), 4)

    def test_neg_thirteen_negative_and_bool_lanes_write_nothing(self):
        writer = Writer(self.root)
        for n in (13, 10**6, -1, True, False, 12.0, "12", None):
            with self.subTest(n=n):
                self.assertEqual(writer.submit("set_lanes", n=n, expect=EXPECT, now=NOW), Refused("n"))
        self.assertEqual(self.names(), [])

    def test_n5_same_id_twice(self):
        same = lambda: RID  # noqa: E731
        writer = Writer(self.root, token=same)
        self.assertIsInstance(writer.submit("pause", expect=EXPECT, now=NOW), Request)
        self.assertEqual(writer.submit("resume", expect=EXPECT, now=NOW), Refused("duplicate"))
        self.assertEqual(Writer(self.root, token=same).submit("resume", expect=EXPECT, now=NOW),
                         Refused("duplicate"))
        self.assertEqual(writer.submit("resume", expect=EXPECT, now=NOW + 600), Refused("duplicate"))
        self.assertEqual(json.loads((self.folder / f"{RID}.json").read_bytes())["action"], "pause")

    def test_n7_busy_and_prune(self):
        writer = Writer(self.root, token=counter())
        for _ in range(cr.MAX_PENDING):
            self.assertIsInstance(writer.submit("pause", expect=EXPECT, now=NOW), Request)
        self.assertEqual(writer.submit("pause", expect=EXPECT, now=NOW + 599), Refused("busy"))
        self.assertEqual(len(self.names()), 32)
        fresh = writer.submit("resume", expect=EXPECT, now=NOW + 600)  # all 32 expired: pruned
        self.assertEqual(self.names(), [f"{fresh.id}.json"])

    def test_unjudgeable_files_count_and_stay(self):
        self.folder.mkdir(parents=True)
        for i in range(31):
            (self.folder / f"{i:032x}.json").write_bytes(b"junk")
        (self.folder / "notes.txt").write_bytes(b"stranger")
        writer = Writer(self.root, token=lambda: "f" * 32)
        self.assertIsInstance(writer.submit("pause", expect=EXPECT, now=NOW), Request)
        self.assertEqual(Writer(self.root).submit("pause", expect=EXPECT, now=NOW), Refused("busy"))
        later = Writer(self.root).submit("pause", expect=EXPECT, now=NOW + 10**6)
        self.assertIsInstance(later, Request)  # the expired request went, the junk stayed and counted
        junk = [f"{i:032x}.json" for i in range(31)]
        self.assertEqual(self.names(), sorted(junk + [f"{later.id}.json", "notes.txt"]))

    def fill(self, ttl):
        writer = Writer(self.root, ttl=ttl, token=counter())
        for _ in range(cr.MAX_PENDING):
            self.assertIsInstance(writer.submit("pause", expect=EXPECT, now=NOW), Request)

    def test_f2_stored_record_judged_by_own_ttl(self):
        for old, new in ((600, 60), (60, 600), (cr.MAX_TTL, 1)):
            with self.subTest(old=old, new=new):
                self.new_root()  # covered by test_f2_stored_record_judged_by_own_ttl
                self.fill(old)
                self.assertEqual(Writer(self.root, ttl=new).submit("pause", expect=EXPECT, now=NOW + old - 1),
                                 Refused("busy"))  # still live under their own ttl
                fresh = Writer(self.root, ttl=new).submit("pause", expect=EXPECT, now=NOW + old)
                self.assertIsInstance(fresh, Request)
                self.assertEqual(self.names(), [f"{fresh.id}.json"])

    def test_f2_own_ttl_out_of_bounds_counts_and_stays(self):
        self.folder.mkdir(parents=True)
        spans = (0, -1, cr.MAX_TTL + 1)
        for i in range(cr.MAX_PENDING):
            span = spans[i % len(spans)]
            rec = record(id=f"{i:032x}", expires=NOW + span)
            (self.folder / f"{i:032x}.json").write_bytes(json.dumps(rec).encode())
        before = self.names()
        self.assertEqual(Writer(self.root).submit("pause", expect=EXPECT, now=NOW + 10**6), Refused("busy"))
        self.assertEqual(self.names(), before)

    def test_f3_locked_expired_file(self):
        real = Path.unlink
        for error in (PermissionError(13, "in use"), OSError(5, "io")):
            with self.subTest(error=type(error).__name__):
                self.new_root()  # covered by test_f3_locked_expired_file
                self.fill(600)

                def locked(path, *args, **kwargs):
                    if path.suffix == ".json":
                        raise error
                    return real(path, *args, **kwargs)

                with mock.patch.object(Path, "unlink", locked):
                    fresh = Writer(self.root).submit("resume", expect=EXPECT, now=NOW + 600)
                self.assertIsInstance(fresh, Request)  # the locked expired files do not count
                self.assertEqual(len(self.names()), cr.MAX_PENDING + 1)
                later = Writer(self.root).submit("resume", expect=EXPECT, now=NOW + 601)  # prune retried
                self.assertEqual(self.names(), sorted([f"{fresh.id}.json", f"{later.id}.json"]))

    def link(self, target):
        if os.name == "nt":
            _winapi.CreateJunction(str(target), str(self.folder))
            self.addCleanup(os.rmdir, self.folder)  # removes the junction only
        else:
            os.symlink(target, self.folder, target_is_directory=True)
            self.addCleanup(os.unlink, self.folder)

    def test_f4_linked_folder_refused(self):
        target = self.root / "elsewhere"
        target.mkdir()
        (target / f"{RID}.json").write_bytes(raw())  # expired at the submit clock
        self.link(target)
        self.assertEqual(Writer(self.root).submit("pause", expect=EXPECT, now=NOW + 10**6), Refused("link"))
        self.assertEqual([p.name for p in target.iterdir()], [f"{RID}.json"])  # nothing pruned, nothing written
        (target / f"{RID}.json").unlink()
        target.rmdir()  # dangling link
        self.assertEqual(Writer(self.root).submit("pause", expect=EXPECT, now=NOW), Refused("link"))
        self.assertFalse(target.exists())

    def test_f4_folder_swapped_while_listing(self):
        other = self.root / "other"
        other.mkdir()
        (other / f"{RID}.json").write_bytes(raw())  # expired at the submit clock
        self.folder.mkdir()
        (self.folder / f"{RID}.json").write_bytes(raw())
        real = cr._read

        def swap(path):
            if not self.folder.is_symlink() and not other.samefile(self.folder):
                self.folder.rename(self.root / "moved")
                self.link(other)
            return real(path)

        with mock.patch.object(cr, "_read", swap):
            result = Writer(self.root).submit("pause", expect=EXPECT, now=NOW + 10**6)
        self.assertEqual(result, Refused("link"))
        self.assertEqual([p.name for p in other.iterdir()], [f"{RID}.json"])  # nothing pruned or written

    def test_f4_linked_stat(self):
        reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DIRECTORY
        self.assertTrue(cr._linked(SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)))
        self.assertTrue(cr._linked(SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=reparse)))
        self.assertFalse(cr._linked(SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=16)))
        self.assertFalse(cr._linked(SimpleNamespace(st_mode=stat.S_IFDIR)))
        self.assertFalse(cr._linked(os.lstat(self.root)))

    def test_max_record_size_and_no_temp_left(self):
        writer = Writer(self.root, ttl=cr.MAX_TTL)
        result = writer.submit("prio_down", slice="Z" * 64, origin="remote", device=DEVICE,
                               expect="9" * 40, now=cr.MAX_TIME - 1)
        self.assertIsInstance(result, Request)
        (path,) = self.folder.iterdir()
        self.assertLessEqual(len(path.read_bytes()), cr.MAX_BYTES)

    def test_race_two_windows(self):
        writers = (Writer(self.root), Writer(self.root))
        barrier = threading.Barrier(2)
        results = []

        def window(writer):
            barrier.wait()
            results.append(writer.submit("pause", expect=EXPECT, now=NOW))

        threads = [threading.Thread(target=window, args=(w,)) for w in writers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertTrue(all(isinstance(r, Request) for r in results), results)
        self.assertEqual(len({r.id for r in results}), 2)
        self.assertEqual(self.names(), sorted(f"{r.id}.json" for r in results))

    def test_never_raises(self):
        def boom():
            raise RuntimeError("token")

        (self.root / "file").write_bytes(b"")
        self.assertEqual(Writer(None).submit("pause", expect=EXPECT, now=NOW), Refused("io"))
        self.assertEqual(Writer(self.root / "file").submit("pause", expect=EXPECT, now=NOW), Refused("io"))
        self.assertEqual(Writer(self.root, token=boom).submit("pause", expect=EXPECT, now=NOW), Refused("io"))
        self.assertEqual(Writer(self.root, token=lambda: 123).submit("pause", expect=EXPECT, now=NOW),
                         Refused("id"))
        self.assertEqual(Writer(self.root, ttl=True).submit("pause", expect=EXPECT, now=NOW), Refused("ttl"))
        writer = Writer(self.root)
        each(self, HOSTILE_TEXT, lambda text: self.assertIsInstance(
            writer.submit(text, slice=text, origin=text, device=text, expect=text, now=NOW), Refused))
        each(self, HOSTILE_NUMBERS, lambda value: self.assertIsInstance(
            writer.submit("set_lanes", n=value, expect=EXPECT, now=NOW), Refused))
        each(self, [v for v in HOSTILE_NUMBERS if v != 0], lambda value: self.assertEqual(
            writer.submit("pause", expect=EXPECT, now=value), Refused("clock")))
        self.assertEqual(self.names(), [])


ROOTS = ("brain_*.py", "talk_tg_*.py", "telegram_*.py", "talk_inbound.py")


def imported(source, package):
    """Every dotted name an import statement in source can load, relative ones resolved."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = package.split(".")[:len(package.split(".")) - node.level + 1] if node.level else []
            base = ".".join(parts + ([node.module] if node.module else []))
            yield base
            yield from (f"{base}.{alias.name}" for alias in node.names)


class ImportTests(unittest.TestCase):
    """N6: no brain, brain tool or Telegram intake module can reach this module, even transitively."""

    def test_checker_sees_imports(self):
        for source in ("from jarvis import conv_request", "import jarvis.conv_request as x",
                       "from .conv_request import Writer", "from . import conv_request"):
            self.assertIn("jarvis.conv_request", set(imported(source, "jarvis")), source)

    def test_n6_unreachable(self):
        package = Path(cr.__file__).parent
        roots = sorted({p for pattern in ROOTS for p in package.glob(pattern)})
        self.assertIn(package / "brain_tools.py", roots)
        self.assertIn(package / "talk_inbound.py", roots)
        seen, hits = reach(package, roots)
        self.assertEqual(hits, set())
        self.assertNotIn("jarvis.conv_request", seen)
        self.assertTrue({"jarvis", "jarvis.core"} <= seen)  # F1: the initializer and what it loads
        self.assertGreater(len(seen), len(roots))

    def test_f1_initializers_are_walked(self):
        cases = (  # (files, expected hit): every initializer a root executes is scanned
            ({"__init__.py": "from . import conv_request", "brain_x.py": "import jarvis.other",
              "other.py": ""}, "jarvis"),
            ({"__init__.py": "from .helper import thing", "helper.py": "from jarvis import conv_request",
              "brain_x.py": "x = 1"}, "jarvis.helper"),
            ({"__init__.py": "", "brain_x.py": "import jarvis", "telegram_x.py": ""}, None),
            ({"__init__.py": "import jarvis.side", "side.py": "importlib.import_module('jarvis.conv_request')",
              "talk_tg_x.py": "from jarvis import face"}, "jarvis.side"),
            ({"__init__.py": "", "face/__init__.py": "import jarvis.conv_request", "face/view.py": "",
              "brain_x.py": "from jarvis.face import view"}, "jarvis.face"),
        )
        for files, hit in cases:
            with self.subTest(hit=hit), tempfile.TemporaryDirectory() as temp:
                package = Path(temp) / "jarvis"
                for rel, source in files.items():
                    (package / rel).parent.mkdir(parents=True, exist_ok=True)
                    (package / rel).write_text(source, encoding="utf-8")
                roots = sorted({p for pattern in ROOTS for p in package.glob(pattern)})
                seen, hits = reach(package, roots)
                self.assertIn("jarvis", seen)
                self.assertEqual(hits, {hit} if hit else set())

    def test_f1_namespace_folder_runs_parent_initializer(self):
        files = {"__init__.py": "", "face/__init__.py": "import jarvis.conv_request", "face/ns/data.txt": "",
                 "brain_x.py": "from jarvis.face.ns import thing"}  # ns: a folder with no source file
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "jarvis"
            for rel, source in files.items():
                (package / rel).parent.mkdir(parents=True, exist_ok=True)
                (package / rel).write_text(source, encoding="utf-8")
            seen, hits = reach(package, [package / "brain_x.py"])
        self.assertIn("jarvis.face", seen)
        self.assertEqual(hits, {"jarvis.face"})


class ReadTests(unittest.TestCase):
    """F2: a request file is read only when it is a plain regular file; anything else is None."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.path = self.folder / f"{RID}.json"

    def test_plain_request_reads(self):
        self.path.write_bytes(b'{"v":1}')
        self.assertEqual(cr._read(self.path), b'{"v":1}')
        self.path.write_bytes(b"x" * cr.MAX_BYTES)
        self.assertEqual(cr._read(self.path), b"x" * cr.MAX_BYTES)
        self.path.write_bytes(b"x" * (cr.MAX_BYTES + 1))
        self.assertIsNone(cr._read(self.path))

    def test_symlink_refused(self):
        target = self.folder / "target.bin"
        target.write_bytes(b'{"v":1}')
        try:
            os.symlink(target, self.path)
        except OSError as error:  # no symlink right: fake the lstat a link would give
            print(f"test_symlink_refused: os.symlink not permitted ({error}); lstat faked")
            self.path.write_bytes(b'{"v":1}')
            link = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_ino=1, st_dev=1, st_file_attributes=0)
            with mock.patch.object(cr.os, "lstat", return_value=link):
                self.assertIsNone(cr._read(self.path))
            return
        self.assertIsNone(cr._read(self.path))
        self.assertEqual(target.read_bytes(), b'{"v":1}')

    def test_reparse_point_refused(self):
        self.path.write_bytes(b'{"v":1}')
        real = os.lstat(self.path)
        junction = SimpleNamespace(st_mode=real.st_mode, st_ino=real.st_ino, st_dev=real.st_dev,
                                   st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with mock.patch.object(cr.os, "lstat", return_value=junction):
            self.assertIsNone(cr._read(self.path))

    def test_directory_named_like_request_refused(self):
        self.path.mkdir()
        self.assertIsNone(cr._read(self.path))

    def test_swapped_after_lstat_refused(self):
        self.path.write_bytes(b'{"v":1}')
        other = self.folder / "other.bin"
        other.write_bytes(b"")
        with mock.patch.object(cr.os, "lstat", return_value=os.lstat(other)):  # lstat saw another file
            self.assertIsNone(cr._read(self.path))

    def test_hostile_paths_never_raise(self):
        each(self, ["", "\x00", self.folder / "missing.json", self.folder / ("a" * 300)],
             lambda path: self.assertIsNone(cr._read(path)))


def reach(package, roots):
    """(every jarvis module the roots execute, initializers included; those naming conv_request)."""
    todo = ["jarvis." + p.stem for p in roots]
    seen, hits = set(), set()
    while todo:
        name = todo.pop()
        if name in seen or not (name == "jarvis" or name.startswith("jarvis.")):
            continue
        seen.add(name)
        # parents first: importing a.b runs a/__init__.py even when b has no source file of its own
        todo.extend(".".join(name.split(".")[:i]) for i in range(1, name.count(".") + 1))
        path = package.parent.joinpath(*name.split("."))
        init = path / "__init__.py"
        file = init if init.is_file() else path.with_suffix(".py")
        if not file.is_file():
            continue
        source = file.read_text(encoding="utf-8")
        if "conv_request" in source:  # also catches importlib strings
            hits.add(name)
        pkg = name if file == init else name.rpartition(".")[0]
        todo.extend(imported(source, pkg))
    return seen, hits


class ClosedActionTests(unittest.TestCase):
    """CONVCTLAPPLY1-PS acceptance 6b: the action enum is the whole surface; nothing else parses."""

    def test_closed_action_list(self):
        self.assertEqual(cr.ACTIONS, frozenset({"pause", "resume", "set_lanes", "hold_slice", "release_slice",
                                                "stop_slice", "prio_up", "prio_down"}))
        for w in ("key1", "push", "breaker", "set_pace", "codex_max", "model", "tier", "api_lane", "approve"):
            with self.subTest(action=w):
                got = cr.parse(raw(action=w), NOW)
                self.assertIsInstance(got, cr.Refused)
                self.assertEqual(got.reason, "action")
        for extra in ("key1", "push", "breaker", "max_lanes", "codex_max"):
            with self.subTest(extra=extra):
                rec = valid_for("set_lanes")
                rec[extra] = True
                got = cr.parse(json.dumps(rec).encode("utf-8"), NOW)
                self.assertIsInstance(got, cr.Refused)
                self.assertEqual(got.reason, "schema")


if __name__ == "__main__":
    unittest.main()
