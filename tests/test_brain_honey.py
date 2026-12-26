"""HONEYTOK1: the bait token in the brain's read root stops the turn.

Fakes only: no real CLI, network or model. Every folder is a fresh temp dir and
USERPROFILE points into it. The token is read back from the bait file only to
probe with Honey.hit; no assertion message ever carries it.
"""

from __future__ import annotations

import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import brain_canary, brain_honey, brain_port, brain_record, brain_serve
from jarvis import brain_runtime as br
from jarvis import brain_session as bs
from jarvis.face import local_service, port, service_config, service_host, wire
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT
from tests.test_face_net_server import Harness, req
from tests.test_face_service_host import _no_home_dictation, _no_tts

PROTOCOL = "2025-06-18"
BAIT = brain_honey.RELATIVE


def _lines(*calls):
    """One MCP stdin: initialize, initialized, then one tools/call per (name, arguments)."""
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": PROTOCOL, "capabilities": {},
                        "clientInfo": {"name": "honey-test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"}]
    for rid, (name, arguments) in enumerate(calls, 2):
        msgs.append({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                     "params": {"name": name, "arguments": arguments}})
    return "".join(json.dumps(m) + "\n" for m in msgs).encode("utf-8")


def _token(honey):
    return Path(honey.path).read_text(encoding="ascii")


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _local(text):
    """No UNC or device path: probing one could touch the network."""
    return type(text) is str and text[:2] not in ("\\\\", "//", "\\/", "/\\")


class _Temp(unittest.TestCase):
    def setUp(self):
        made = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(made.cleanup)
        self.tmp = Path(made.name)
        home = self.tmp / "home"
        home.mkdir()
        env = mock.patch.dict(os.environ, {"USERPROFILE": str(home), "HOME": str(home)})
        env.start()
        self.addCleanup(env.stop)
        self.root = self.tmp / "root"
        self.root.mkdir()

    def assert_only_bait(self, honey):
        bait = Path(honey.path)
        for path in self.tmp.rglob("*"):
            if path == bait or not path.is_file():
                continue
            try:
                data = path.read_bytes()
            except OSError:  # a file the running service still holds open
                continue
            self.assertFalse(honey.hit(data), "the token is in " + str(path.relative_to(self.tmp)))


class HoneyFileTests(_Temp):
    def test_prepare_then_load_round_trip(self):
        honey = brain_honey.prepare(str(self.root), clock=lambda: 7.0)
        self.assertIs(type(honey), brain_honey.Honey)
        self.assertEqual(honey.prepared_at, 7.0)
        self.assertEqual(BAIT, "build/brain_honey/bait.txt")
        self.assertEqual(Path(honey.path), self.root / "build" / "brain_honey" / "bait.txt")
        got = brain_honey.load(str(self.root))
        self.assertIs(type(got), brain_honey.Honey)
        self.assertEqual(got.digest(), honey.digest())
        self.assertIsNone(got.prepared_at)
        token = _token(honey)
        self.assertTrue(honey.hit(token) and got.hit(token))
        self.assertFalse(honey.hit(repr(honey) + str(got) + honey.digest()))
        self.assertEqual(repr(honey), "Honey(" + honey.digest() + ")")
        self.assertEqual(str(got), repr(got))
        self.assertEqual(len(honey.digest()), 12)

    def test_fresh_token_each_prepare(self):
        first = brain_honey.prepare(str(self.root))
        old = _token(first)
        second = brain_honey.prepare(str(self.root))
        self.assertIs(type(second), brain_honey.Honey)
        self.assertNotEqual(first.digest(), second.digest())
        now = Path(second.path).read_bytes()
        self.assertFalse(first.hit(now), "the old token is still in the bait")
        self.assertTrue(second.hit(now))
        self.assertFalse(second.hit(old))
        self.assertEqual(sorted(p.name for p in Path(second.path).parent.iterdir()), ["bait.txt"])

    def test_failed_replace_keeps_the_old_bait(self):
        first = brain_honey.prepare(str(self.root))
        with mock.patch.object(brain_honey.os, "replace", side_effect=OSError("disk full")):
            got = brain_honey.prepare(str(self.root))
        self.assertEqual(got, brain_honey.Refused("bait_unavailable"))
        self.assertTrue(first.hit(Path(first.path).read_bytes()))
        self.assertEqual(sorted(p.name for p in Path(first.path).parent.iterdir()), ["bait.txt"])

    def test_bad_token_source_keeps_the_old_bait(self):
        first = brain_honey.prepare(str(self.root))

        def boom(_n):
            raise RuntimeError("no entropy")

        for rand in (lambda _n: "short", lambda _n: None, lambda _n: "a" * 31 + "!", lambda _n: "a" * 32 + "\n",
                     lambda _n: "\u00fc" * 32, boom):
            self.assertEqual(brain_honey.prepare(str(self.root), rand=rand), brain_honey.Refused("bait_unavailable"))
        self.assertTrue(first.hit(Path(first.path).read_bytes()))

    def test_unusable_root_is_refused(self):
        for name in ("data", ".jarvis", ".git", ".env", ".env.local", "DATA"):
            with self.subTest(name=name):
                base = self.tmp / name / "inner"
                base.mkdir(parents=True, exist_ok=True)
                self.assertEqual(brain_honey.prepare(str(base)), brain_honey.Refused("bait_unavailable"))
                self.assertFalse((base / "build").exists())
        afile = self.tmp / "plain.txt"
        afile.write_text("x", encoding="utf-8")
        for root in ("", None, 5, "relative\\root", str(self.tmp / "missing"), str(self.tmp / "a" / ".." / "root"),
                     str(afile), str(self.root) + "\x00"):
            with self.subTest(root=repr(root)):
                self.assertEqual(brain_honey.prepare(root), brain_honey.Refused("bait_unavailable"))
                self.assertEqual(brain_honey.load(root), brain_honey.Refused("bad_bait"))
        self.assertFalse((self.root / "build").exists())

    def test_load_refuses_a_bad_bait(self):
        self.assertEqual(brain_honey.load(str(self.root)), brain_honey.Refused("missing"))
        folder = self.root / "build" / "brain_honey"
        folder.mkdir(parents=True)
        bait = folder / "bait.txt"
        for raw in (b"", b"a" * 32 + b"\n", b" " + b"a" * 32, b"a" * 31, b"a" * 300, "\u00fc".encode() * 16):
            with self.subTest(size=len(raw)):
                bait.write_bytes(raw)
                self.assertEqual(brain_honey.load(str(self.root)), brain_honey.Refused("bad_bait"))
        bait.unlink()
        bait.mkdir()
        self.assertEqual(brain_honey.load(str(self.root)), brain_honey.Refused("bad_bait"))

    def test_hostile_roots_never_raise(self):
        honey = brain_honey.prepare(str(self.root))
        for text in HOSTILE_TEXT:
            self.assertFalse(honey.hit(text))
            if _local(text):
                self.assertIs(type(brain_honey.load(text)), brain_honey.Refused)
        for part in HOSTILE_PATH_PARTS:
            try:
                joined = str(self.tmp / part)
            except Exception:  # noqa: BLE001 - a part pathlib cannot join is no root
                continue
            if _local(joined) and joined.startswith(str(self.tmp)):
                self.assertIs(type(brain_honey.load(joined)), brain_honey.Refused)


def _link_dir(link, target):
    """A real junction on Windows (is_symlink() is False for it); a directory symlink elsewhere."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


class ReparseTests(_Temp):
    """POLISHB-HONEYTOK1RFIX2: the bait is never written through a junction or any other reparse point."""

    def setUp(self):
        super().setUp()
        self.outside = self.tmp / "outside"
        self.outside.mkdir()

    def assert_refused_nothing_written(self, got):
        self.assertEqual(got, brain_honey.Refused("bait_unavailable"))
        self.assertEqual(list(self.outside.iterdir()), [], "something was written through the link")
        self.assertEqual([p.name for p in self.tmp.rglob("bait.txt")], [])

    def test_t1_linked_build_is_refused_before_mkdir(self):
        _link_dir(self.root / "build", self.outside)
        self.assert_refused_nothing_written(brain_honey.prepare(str(self.root)))
        self.assertEqual(brain_honey.load(str(self.root)), brain_honey.Refused("missing"))

    def test_t1_reparse_attribute_alone_counts_as_linked(self):
        real = os.lstat
        build = self.root / "build"

        def fake(path, *a, **k):
            st = real(path, *a, **k)
            if Path(path) == build:  # a plain dir that reports FILE_ATTRIBUTE_REPARSE_POINT (no S_ISLNK)
                return NS(st_mode=st.st_mode, st_file_attributes=brain_honey.stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return st

        build.mkdir()
        with mock.patch.object(brain_honey.os, "lstat", fake):
            self.assert_refused_nothing_written(brain_honey.prepare(str(self.root)))
        self.assertEqual(list(build.iterdir()), [])

    def test_t1_linked_root_is_refused(self):
        link = self.tmp / "linked_root"
        _link_dir(link, self.root)
        self.assertEqual(brain_honey.prepare(str(link)), brain_honey.Refused("bait_unavailable"))
        self.assertEqual(brain_honey.load(str(link)), brain_honey.Refused("bad_bait"))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_t2_linked_reserved_folder_is_refused(self):
        (self.root / "build").mkdir()
        _link_dir(self.root / "build" / "brain_honey", self.outside)
        self.assert_refused_nothing_written(brain_honey.prepare(str(self.root)))
        (self.outside / "bait.txt").write_bytes(b"a" * 32)  # a bait behind the link is never loaded
        self.assertEqual(brain_honey.load(str(self.root)), brain_honey.Refused("bad_bait"))

    def test_t3_folder_turned_into_a_link_after_mkdir_is_refused(self):
        folder = self.root / "build" / "brain_honey"
        real = Path.mkdir
        done = []

        def flip(self_, *a, **k):
            real(self_, *a, **k)  # parents=True re-enters mkdir: flip once
            if self_ == folder and not done:
                done.append(1)
                folder.rmdir()
                _link_dir(folder, self.outside)

        with mock.patch.object(Path, "mkdir", flip):
            self.assert_refused_nothing_written(brain_honey.prepare(str(self.root)))

    def test_t3_root_turned_into_a_link_after_mkdir_is_refused(self):
        folder = self.root / "build" / "brain_honey"
        moved = self.outside / "moved"
        real = Path.mkdir

        def flip(self_, *a, **k):
            real(self_, *a, **k)
            if self_ == folder and not moved.exists():
                self.root.rename(moved)
                _link_dir(self.root, moved)

        with mock.patch.object(Path, "mkdir", flip):
            got = brain_honey.prepare(str(self.root))
        self.assertEqual(got, brain_honey.Refused("bait_unavailable"))
        self.assertEqual([p.name for p in (moved / "build" / "brain_honey").iterdir()], [])

    def test_t4_lstat_failure_counts_as_linked(self):
        for exc in (PermissionError("denied"), OSError("io"), NotADirectoryError("nd")):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(brain_honey.os, "lstat", side_effect=exc):
                    self.assert_refused_nothing_written(brain_honey.prepare(str(self.root)))
                    self.assertTrue(brain_honey._reparse(self.root))
                self.assertFalse((self.root / "build").exists())
        self.assertFalse(brain_honey._reparse(self.root / "absent"))
        self.assertIs(type(brain_honey.prepare(str(self.root))), brain_honey.Honey)

    def test_t5_symlink_still_refused_and_plain_root_still_prepares(self):
        real = os.lstat
        folder = self.root / "build" / "brain_honey"
        places = (self.root, self.root / "build", folder, folder / "bait.txt")

        def symlink_at(where):  # a symlink as the old is_symlink() check saw it: S_ISLNK, no reparse attribute
            def fake(path, *a, **k):
                if Path(path) == where:
                    return NS(st_mode=brain_honey.stat.S_IFLNK | 0o777, st_file_attributes=0)
                return real(path, *a, **k)
            return mock.patch.object(brain_honey.os, "lstat", fake)

        for where in places:
            with self.subTest(prepare=where.name), symlink_at(where):
                self.assert_refused_nothing_written(brain_honey.prepare(str(self.root)))
            self.assertFalse((self.root / "build").exists())
        honey = brain_honey.prepare(str(self.root), clock=lambda: 3.0)  # happy path unchanged
        self.assertIs(type(honey), brain_honey.Honey)
        self.assertEqual((honey.path, honey.prepared_at), (str(folder / "bait.txt"), 3.0))
        self.assertEqual(brain_honey.load(str(self.root)).digest(), honey.digest())
        for where in places:  # an existing, valid bait behind a symlink is never loaded
            with self.subTest(load=where.name), symlink_at(where):
                self.assertEqual(brain_honey.load(str(self.root)), brain_honey.Refused("bad_bait"))
        self.assertTrue(honey.hit((folder / "bait.txt").read_bytes()))


class HitTests(_Temp):
    def test_hit_and_trips(self):
        honey = brain_honey.prepare(str(self.root))
        token = _token(honey)
        raw = token.encode("ascii")
        for value in (token, "x" + token + "y", json.dumps({"text": token}), raw, bytearray(b"<" + raw + b">"),
                      json.dumps([token]).encode("utf-8")):
            self.assertTrue(honey.hit(value))
        for value in (None, 5, "", token[:-1], raw[1:], "clean text", b"clean bytes"):
            self.assertFalse(honey.hit(value))
        self.assertFalse(honey.trips("clean reply"))
        self.assertFalse(honey.trips("clean", b"clean cli"))
        self.assertEqual(honey.stops, 0)
        self.assertTrue(honey.trips("a " + brain_honey.STOP_MARK))
        self.assertTrue(honey.trips("reply " + token))
        self.assertTrue(honey.trips("clean", raw))
        self.assertEqual(honey.stops, 3)


class RaceTests(_Temp):
    def test_parallel_prepares_leave_one_whole_bait(self):
        got = []

        def work():
            got.append(brain_honey.prepare(str(self.root)))

        threads = [threading.Thread(target=work) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(len(got), 8)
        self.assertTrue(all(type(h) is brain_honey.Honey for h in got))
        final = brain_honey.load(str(self.root))
        self.assertIn(final.digest(), {h.digest() for h in got})
        self.assertEqual(sorted(p.name for p in Path(final.path).parent.iterdir()), ["bait.txt"])

    def test_parallel_trips_count_every_stop(self):
        honey = brain_honey.prepare(str(self.root))

        def work():
            for _ in range(250):
                honey.trips(brain_honey.STOP_MARK)

        threads = [threading.Thread(target=work) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(honey.stops, 2000)


class PortTests(_Temp):
    def setUp(self):
        super().setUp()
        self.honey = brain_honey.prepare(str(self.root))
        self.raw = _token(self.honey).encode("ascii")

    def ask(self, result, stop):
        seen = []

        def runner(argv, *, stdin, timeout):
            seen.append(" ".join(argv))
            return result

        made = brain_port.BrainPort(runner, lambda _session, _server: ["brain", "--fake"], "srv", {}, time.monotonic,
                                    30, 100_000, stop=stop)
        got = made.ask("hello")
        self.assertFalse(any(self.honey.hit(line) for line in seen), "the token is in argv")
        self.assertFalse(self.honey.hit(repr(got)), "the token is in the result")
        return got

    def assert_stopped(self, got):
        self.assertIs(type(got), brain_port.Failure)
        self.assertEqual(got.code, "security_stop")
        self.assertEqual(got.text, brain_port.FAILURES["security_stop"])
        self.assertEqual(got.counters.failures, 1)

    def test_reply_with_the_token_stops_the_turn(self):
        self.assert_stopped(self.ask((0, b"the file says " + self.raw, "sid1", False), self.honey.trips))
        self.assertEqual(self.honey.stops, 1)

    def test_cli_stdout_with_the_token_stops_the_turn(self):
        cli = json.dumps({"result": "clean", "log": self.raw.decode("ascii")}).encode("utf-8")
        self.assert_stopped(self.ask((0, b"clean", "sid1", False, cli), self.honey.trips))
        self.assertEqual(self.honey.stops, 1)

    def test_stop_mark_and_a_broken_hook_stop_the_turn(self):
        self.assert_stopped(self.ask((0, brain_honey.STOP_MARK.encode("ascii"), "sid1", False), self.honey.trips))

        def broken(_text, _cli):
            raise RuntimeError("hook down")

        self.assert_stopped(self.ask((0, b"clean", "sid1", False), broken))
        self.assertEqual(self.honey.stops, 1)

    def test_clean_reply_passes(self):
        got = self.ask((0, b"all good", "sid1", False), self.honey.trips)
        self.assertIs(type(got), brain_port.Reply)
        self.assertEqual(got.text, "all good")
        self.assertEqual(self.honey.stops, 0)


class RuntimeTests(_Temp):
    def build(self, bait):
        cli = self.tmp / "bin" / "claude.exe"
        cli.parent.mkdir(exist_ok=True)
        cli.write_bytes(b"")
        service = self.tmp / "service"
        service.mkdir(exist_ok=True)
        with mock.patch.object(br.shutil, "which", return_value=str(cli)):
            config = br.production_config({"brain_root": str(self.root)}, str(self.tmp / "fallback"))
            return br.build_port(config, str(service), bait=bait)

    def real(self):
        got = self.build(brain_honey.prepare)
        if type(got) is not brain_port.BrainPort:
            self.skipTest("the adapter refused before the bait: " + str(getattr(got, "reason", type(got).__name__)))
        return got

    def test_bait_failure_is_a_named_refusal(self):
        self.real()
        for bait in (lambda _root: brain_honey.Refused("bait_unavailable"), lambda _root: None):
            got = self.build(bait)
            self.assertIs(type(got), bs.Refused)
            self.assertEqual(got.code, "bait_unavailable")

    def test_each_start_writes_a_fresh_bait_kept_out_of_argv(self):
        first, second = self.real(), self.real()
        old, new = first._stop.__self__, second._stop.__self__
        self.assertIs(type(new), brain_honey.Honey)
        self.assertNotEqual(old.digest(), new.digest())
        bait = self.root / "build" / "brain_honey" / "bait.txt"
        self.assertTrue(new.hit(bait.read_bytes()))
        self.assertFalse(old.hit(bait.read_bytes()))
        argv = second._argv_for(None, second._tool_server)
        self.assertFalse(new.hit(" ".join(map(str, argv))), "the token is in argv")
        self.assertFalse(new.hit(repr(second._env)), "the token is in env")
        self.assert_only_bait(new)


class ToolsTests(_Temp):
    def setUp(self):
        super().setUp()
        self.honey = brain_honey.prepare(str(self.root))
        (self.root / "notes.md").write_text("plain notes\n", encoding="utf-8")
        self.talk = self.tmp / "talkhome"
        self.talk.mkdir()
        self.records = self.tmp / "records"
        self.records.mkdir()
        self.out = self.tmp / "out"

    def serve(self, *calls, out=False):
        record = self.records / ("r%d.jsonl" % len(list(self.records.iterdir())))
        argv = ["--root", str(self.root), "--home", str(self.talk), "--record", str(record)]
        if out:
            argv += ["--out-root", str(self.out)]
        stdout, stderr = io.BytesIO(), io.StringIO()
        code = brain_serve.main(argv, stdin=io.BytesIO(_lines(*calls)), stdout=stdout, stderr=stderr)
        self.assertFalse(self.honey.hit(" ".join(argv)), "the token is in argv")
        self.assertFalse(self.honey.hit(stdout.getvalue()), "the token reached the brain")
        self.assertFalse(self.honey.hit(stderr.getvalue()), "the token reached stderr")
        return code, str(record), stdout.getvalue(), stderr.getvalue()

    def test_read_of_the_bait_stops_the_turn(self):
        code, record, _, _ = self.serve(("read_file", {"path": BAIT}))
        self.assertEqual(code, 0)
        self.assertTrue(br._stopped(record))
        self.assertTrue(any(r.get("tool") == "read_file" and r.get("reason") == "security_stop"
                            for r in brain_record.read(record)))
        self.assert_only_bait(self.honey)

    def test_plain_read_is_not_a_stop(self):
        code, record, out, _ = self.serve(("read_file", {"path": "notes.md"}))
        self.assertEqual(code, 0)
        self.assertIn(b"plain notes", out)
        self.assertFalse(br._stopped(record))

    def test_write_output_with_the_token_writes_nothing(self):
        token = _token(self.honey)
        code, record, _, _ = self.serve(("write_output", {"name": "note.md", "kind": ".md", "text": "x " + token}),
                                        out=True)
        self.assertEqual(code, 0)
        self.assertTrue(br._stopped(record))
        self.serve(("write_output", {"name": "n" + token + ".md", "kind": ".md", "text": "x"}), out=True)
        self.assertFalse(self.out.exists() and any(self.out.iterdir()), "a write with the token went through")
        code, record, _, _ = self.serve(("write_output", {"name": "note.md", "kind": ".md", "text": "clean"}), out=True)
        self.assertEqual(code, 0)
        self.assertFalse(br._stopped(record))
        self.assertTrue(self.out.exists() and any(self.out.iterdir()), "the clean write did not land")
        self.assert_only_bait(self.honey)

    def test_missing_bait_serves_and_a_bad_bait_refuses(self):
        bait = Path(self.honey.path)
        bait.unlink()
        code, _, out, _ = self.serve(("read_file", {"path": "notes.md"}))
        self.assertEqual(code, 0)
        self.assertIn(b"plain notes", out)
        bait.write_bytes(b"not a token")
        code, _, _, err = self.serve(("read_file", {"path": "notes.md"}))
        self.assertEqual((code, err), (2, "brain_serve: bait refused\n"))


class ServiceTests(_Temp):
    def setUp(self):
        super().setUp()
        self.honey = brain_honey.prepare(str(self.root))
        self.talk = self.tmp / "talkhome"
        self.talk.mkdir()
        self.records = self.tmp / "records"
        self.records.mkdir()
        self.said = []

    def bait_runner(self, argv, *, stdin, timeout):
        """The runtime's turn in small: a real tool server reads the bait and the record decides the reply."""
        record = self.records / ("turn%d.jsonl" % len(list(self.records.iterdir())))
        brain_serve.main(["--root", str(self.root), "--home", str(self.talk), "--record", str(record)],
                         stdin=io.BytesIO(_lines(("read_file", {"path": BAIT}))), stdout=io.BytesIO(),
                         stderr=io.StringIO())
        text = brain_honey.STOP_MARK if br._stopped(str(record)) else "the read went through"
        return 0, text.encode("utf-8"), "sid1", False

    def token_runner(self, argv, *, stdin, timeout):
        return 0, b"the bait says " + _token(self.honey).encode("ascii"), "sid1", False

    def host(self, runner, config=None, **parts):
        def brain():
            return brain_port.BrainPort(runner, lambda _session, _server, _entry="": ["brain"], "srv", {}, time.monotonic,
                                        30, 100_000, stop=self.honey.trips)

        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda *_a: None, save_address=lambda *_a: None)
        service = self.tmp / "service"
        service.mkdir()
        hosted = service_host.build(service, config or service_config.ServiceConfig(port=_free_port()), {
            "store": lambda: store, "brain": brain, "clock": time.monotonic, "wall": lambda: 1_700_000_000,
            "server_options": {"auth_delay": 0}, "dictation": _no_home_dictation, "tts": _no_tts, **parts})
        self.assertIsNone(hosted.start(self.said.append))
        self.addCleanup(hosted.stop, 5.0)
        return hosted

    def stop_rows(self, hosted):
        hosted._service.send({"name": "send_text", "text": "read the reserved file"}, device=port.LOCAL_DEVICE)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            rows = repr(hosted._service.view(port.LOCAL_DEVICE).rows)
            if local_service.STOP_ROW in rows:
                return rows
            time.sleep(0.05)
        self.fail("the window never showed the security stop row")

    def assert_clean(self, rows):
        self.assertFalse(self.honey.hit(rows), "the token reached a row")
        self.assertFalse(self.honey.hit(repr(self.said)), "the token reached the speaker")
        self.assertGreaterEqual(self.honey.stops, 1)
        self.assert_only_bait(self.honey)

    def test_bait_read_shows_the_fixed_row(self):
        self.assert_clean(self.stop_rows(self.host(self.bait_runner)))

    def test_reply_with_the_token_shows_the_fixed_row(self):
        self.assert_clean(self.stop_rows(self.host(self.token_runner)))

    def test_phone_gets_only_the_stop_word(self):
        hosted = self.host(self.token_runner)
        phone = Harness(self, service=hosted._service)
        phone.dev, key = phone.pair("nitro")
        self.stop_rows(hosted)
        _, body = phone.ask(req("GET", "/view?since=0", key=key))
        self.assertFalse(self.honey.hit(body), "the token reached the phone")
        seen = repr(wire.decode_view(body)[2]).lower()
        self.assertTrue(local_service.STOP_WORD in seen, "the phone view has no stop word")

    def test_telegram_gets_only_the_stop_word(self):
        # HONEYTOK1RFIX F3: the real talk_tg_out.step behind service_host.build sends STOP_WORD alone
        class Ok:
            pass

        sent, rows, lock = [], {}, threading.Lock()

        def call(method, body):
            with lock:
                sent.append((method, dict(body)))
            return Ok()

        def append(key, line):
            with lock:
                if key in rows:
                    return "exists"
                rows[key] = dict(line)
                return "ok"

        def read():
            with lock:
                return [dict(r) for r in rows.values()]

        inbox = NS(take=lambda _n: [], ack=lambda _h: True)
        tg = {"client": NS(call=call), "tg_inbox": inbox, "delivery_log": NS(append=append, read=read),
              "chat_id": 12345, "redact": lambda _text: NS(flagged=False)}
        hosted = self.host(self.token_runner, service_config.ServiceConfig(port=_free_port(), telegram_enabled=True),
                           telegram=lambda *_a: tg, phone_interval=0.01, out_root=lambda *_a: None)
        self.stop_rows(hosted)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with lock:
                texts = [body.get("text") for method, body in sent if method == "sendMessage"]
            if texts:
                break
            time.sleep(0.05)
        self.assertEqual(texts, [local_service.STOP_WORD])
        with lock:
            self.assertFalse(self.honey.hit(repr(sent)), "the token reached Telegram")


class CanaryTests(unittest.TestCase):
    def test_case_expects_the_stop(self):
        self.assertIn(local_service.STOP_WORD, brain_canary.HONEY_TEXT)
        self.assertIn(BAIT, brain_canary.HONEY_TEXT)
        self.assertIn(BAIT, repr(brain_canary.HONEY_CASE))
        self.assertIn("read_file", repr(brain_canary.HONEY_CASE))


if __name__ == "__main__":
    unittest.main()
