"""CUSEVERIFY1: the post-action verifier re-reads files and processes itself (AC6)."""

import ast
import dataclasses
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from jarvis import cuse_verify as cv
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

NT = os.name == "nt"
ABS = "C:\\cuse\\f.txt" if NT else "/cuse/f.txt"
INSIDE = "C:\\dora\\secret.txt" if NT else "/dora/secret.txt"
DIR = os.path.dirname(ABS)
SEP = "\\" if NT else "/"
REG = stat.S_IFREG | 0o644
BAD_EXP = cv.Result(cv.UNKNOWN, "bad_expectation", cv.Refused("bad_expectation"))
DORA = cv.Result(cv.UNKNOWN, "dora_scope", cv.Refused("dora_scope"))
PROBE_ERROR = cv.Result(cv.UNKNOWN, "probe_error")
EXTRA = {"file_size": {"size": 4}, "file_digest": {"sha256": "0" * 64}}
FILE_KINDS = ("file_exists", "file_absent", "file_size", "file_digest")
SECRET = b"dora\r\nsecret\x1a\n"  # CR LF and Ctrl-Z: a match proves the handle reads binary


def spy(name):
    # verify() swallows exceptions, so every spy is also checked with assert_not_called
    return mock.Mock(name=name, side_effect=AssertionError(name))


def fstat(size, mode=REG, links=1):
    return os.stat_result((mode, 0, 0, links, 0, 0, size, 0, 0, 0))


def fakes(**over):
    base = dict(
        dora_scope=lambda p: False,
        resolve=lambda p: p,
        open_file=spy("open_file"),
        processes=spy("processes"),
        windows=spy("windows"),
    )
    base.update(over)
    return cv.Probes(**base)


def all_spies():
    return fakes(dora_scope=spy("dora_scope"), resolve=spy("resolve"))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_exp(kind, path=ABS, **fields):
    return {"kind": kind, "path": path, **EXTRA.get(kind, {}), **fields}


def raise_or(value):
    if isinstance(value, BaseException):
        raise value
    return value


class Handle:
    """A fake opened handle: final_path() and stat() answer or raise, read(n) answers from a callable."""

    def __init__(self, st=None, answer=lambda n: b"", final=ABS):
        self.st = fstat(4) if st is None else st
        self.answer, self.final, self.given, self.closed = answer, final, 0, False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False

    def final_path(self):
        return raise_or(self.final)

    def stat(self):
        return raise_or(self.st)

    def read(self, n):
        chunk = self.answer(n)
        self.given += len(chunk)
        return chunk


def opens(**kw):
    handle = Handle(**kw)
    return lambda p: handle


@unittest.skipUnless(sys.platform == "win32", "Windows file handles")
class FileKindsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.file = self.root / "f.bin"
        self.file.write_bytes(b"data")
        self.missing = str(self.root / "missing.bin")
        self.probes = cv.real_probes(lambda p: False)

    def check(self, exp, triple, reason):
        self.assertEqual(cv.verify(exp, self.probes), cv.Result(triple, reason))

    def test_exists(self):
        self.check(file_exp("file_exists", str(self.file)), cv.VERIFIED, "present")
        self.check(file_exp("file_exists", self.missing), cv.UNKNOWN, "probe_error")
        self.check(file_exp("file_exists", str(self.root)), cv.NOT_VERIFIED, "not_a_file")

    def test_absent(self):
        self.check(file_exp("file_absent", self.missing), cv.UNKNOWN, "probe_error")
        self.check(file_exp("file_absent", str(self.file)), cv.NOT_VERIFIED, "present")

    def test_size(self):
        path = str(self.file)
        self.check(file_exp("file_size", path, size=4), cv.VERIFIED, "match")
        self.check(file_exp("file_size", path, size=5), cv.NOT_VERIFIED, "mismatch")
        self.check({"kind": "file_size", "path": path, "min": 4}, cv.VERIFIED, "match")
        self.check({"kind": "file_size", "path": path, "min": 5}, cv.NOT_VERIFIED, "mismatch")
        self.check({"kind": "file_size", "path": path, "max": 4}, cv.VERIFIED, "match")
        self.check({"kind": "file_size", "path": path, "max": 3}, cv.NOT_VERIFIED, "mismatch")
        self.check({"kind": "file_size", "path": path, "min": 1, "max": 9}, cv.VERIFIED, "match")
        self.check({"kind": "file_size", "path": path, "min": 5, "max": 9}, cv.NOT_VERIFIED, "mismatch")
        self.check(file_exp("file_size", self.missing), cv.UNKNOWN, "probe_error")

    def test_digest(self):
        path = str(self.file)
        self.check(file_exp("file_digest", path, sha256=sha(b"data")), cv.VERIFIED, "match")
        self.check(file_exp("file_digest", path, sha256=sha(b"date")), cv.NOT_VERIFIED, "mismatch")
        self.check(file_exp("file_digest", self.missing), cv.UNKNOWN, "probe_error")
        self.check(file_exp("file_digest", str(self.root)), cv.NOT_VERIFIED, "not_a_file")

    def test_missing_folder_is_no_answer(self):
        deep = str(self.root / "gone" / "deeper" / "f.bin")
        self.check(file_exp("file_absent", deep), cv.UNKNOWN, "probe_error")
        self.check(file_exp("file_digest", deep), cv.UNKNOWN, "probe_error")

    def test_not_a_directory_is_missing(self):
        probes = fakes(open_file=mock.Mock(side_effect=NotADirectoryError))
        self.assertEqual(cv.verify(file_exp("file_absent"), probes), cv.Result(cv.VERIFIED, "missing"))
        self.assertEqual(cv.verify(file_exp("file_exists"), probes), cv.Result(cv.NOT_VERIFIED, "missing"))


class ScanKindsTest(unittest.TestCase):
    def run_scan(self, exp, items, probe="processes"):
        return cv.verify(exp, fakes(**{probe: lambda limit: list(items)}))

    def test_process_running(self):
        exp = {"kind": "process_running", "image": "Notepad.exe"}
        hit = self.run_scan(exp, ["System", "C:\\Windows\\NOTEPAD.EXE"])
        self.assertEqual(hit, cv.Result(cv.VERIFIED, "present"))
        miss = self.run_scan(exp, ["notepad.exe.bak", "xnotepad.exe"])
        self.assertEqual(miss, cv.Result(cv.NOT_VERIFIED, "missing"))

    def test_process_absent(self):
        exp = {"kind": "process_absent", "image": "notepad.exe"}
        self.assertEqual(self.run_scan(exp, ["a.exe"]), cv.Result(cv.VERIFIED, "missing"))
        self.assertEqual(self.run_scan(exp, ["notepad.exe"]), cv.Result(cv.NOT_VERIFIED, "present"))

    def test_window_exact(self):
        exp = {"kind": "window_title", "title": "Report - Notepad"}
        hit = self.run_scan(exp, ["", "Report - Notepad"], "windows")
        self.assertEqual(hit, cv.Result(cv.VERIFIED, "present"))
        for other in ("Report - Notepad (2)", "report - notepad", "Report"):
            miss = self.run_scan(exp, [other], "windows")
            self.assertEqual(miss, cv.Result(cv.NOT_VERIFIED, "missing"))

    def test_window_prefix(self):
        exp = {"kind": "window_title", "title": "Report", "match": "prefix"}
        hit = self.run_scan(exp, ["Report - Notepad"], "windows")
        self.assertEqual(hit, cv.Result(cv.VERIFIED, "present"))
        miss = self.run_scan(exp, ["My Report"], "windows")
        self.assertEqual(miss, cv.Result(cv.NOT_VERIFIED, "missing"))
        exact = {"kind": "window_title", "title": "Report", "match": "exact"}
        self.assertEqual(self.run_scan(exact, ["Report - Notepad"], "windows").triple, cv.NOT_VERIFIED)

    def test_look_alike_image_never_matches(self):
        exp = {"kind": "process_running", "image": "kill.exe"}
        result = self.run_scan(exp, ["\u212aill.exe", "k\u0131ll.exe", "KILL.EXE\u200b"])
        self.assertEqual(result, cv.Result(cv.NOT_VERIFIED, "missing"))


class ProbeErrorTest(unittest.TestCase):
    def test_handle_errors_are_unknown(self):
        bad_opens = (
            mock.Mock(side_effect=PermissionError),
            lambda p: object(),
            opens(st=PermissionError()),
            opens(st=object()),
            opens(st=fstat(-1)),
            opens(st=fstat(True)),
            opens(st=fstat(4, links=None)),
            opens(st=types.SimpleNamespace(st_mode=None, st_size=4, st_nlink=1)),
        )
        for bad in bad_opens:
            for kind in FILE_KINDS:
                with self.subTest(bad=bad, kind=kind):
                    self.assertEqual(cv.verify(file_exp(kind), fakes(open_file=bad)), PROBE_ERROR)

    def test_resolve_errors_are_unknown_and_never_open(self):
        for bad in (mock.Mock(side_effect=OSError), lambda p: "\\\\host\\share\\f.txt", lambda p: None):
            probes = fakes(resolve=bad)
            with self.subTest(bad=bad):
                self.assertEqual(cv.verify(file_exp("file_absent"), probes), PROBE_ERROR)
                probes.open_file.assert_not_called()

    def test_reader_errors_are_unknown(self):
        exp = file_exp("file_digest", sha256=sha(b"data"))
        once = iter((bytearray(b"data"), b""))
        answers = (
            mock.Mock(side_effect=PermissionError),
            lambda n: "data",
            lambda n: b"x" * (n + 1),
            lambda n: next(once),
        )
        for answer in answers:
            with self.subTest(answer=answer):
                probes = fakes(open_file=opens(st=fstat(4), answer=answer))
                self.assertEqual(cv.verify(exp, probes), PROBE_ERROR)

    def test_scan_errors_are_unknown(self):
        running = {"kind": "process_running", "image": "a.exe"}
        window = {"kind": "window_title", "title": "a"}
        bad_probes = (mock.Mock(side_effect=OSError), lambda limit: [1], lambda limit: None)
        for bad in bad_probes:
            with self.subTest(bad=bad):
                self.assertEqual(cv.verify(running, fakes(processes=bad)), PROBE_ERROR)
                self.assertEqual(cv.verify(window, fakes(windows=bad)), PROBE_ERROR)

    def test_unavailable_and_bad_probes(self):
        unavailable = cv.Result(cv.UNKNOWN, "unavailable")
        exp = {"kind": "process_running", "image": "a.exe"}
        self.assertEqual(cv.verify(exp, fakes(processes=cv._unavailable)), unavailable)
        self.assertEqual(cv.verify(file_exp("file_exists"), fakes(open_file=cv._unavailable)), unavailable)
        refused = cv.Result(cv.UNKNOWN, "bad_probes", cv.Refused("bad_probes"))
        self.assertEqual(cv.verify(exp, None), refused)
        self.assertEqual(cv.verify(exp, types.SimpleNamespace(**dataclasses.asdict(fakes()))), refused)

    def test_directory_is_never_read(self):
        read = spy("read")
        probes = fakes(open_file=opens(st=fstat(4, stat.S_IFDIR | 0o755), answer=read))
        self.assertEqual(cv.verify(file_exp("file_digest"), probes), cv.Result(cv.NOT_VERIFIED, "not_a_file"))
        read.assert_not_called()


class DoraScopeTest(unittest.TestCase):
    def test_literal_path_in_scope_touches_nothing(self):
        for kind in FILE_KINDS:
            probes = fakes(dora_scope=lambda p: True, resolve=spy("resolve"))
            with self.subTest(kind=kind):
                self.assertEqual(cv.verify(file_exp(kind), probes), DORA)
                probes.resolve.assert_not_called()
                probes.open_file.assert_not_called()

    def test_resolved_path_in_scope_is_never_opened(self):
        for kind in FILE_KINDS:
            probes = fakes(dora_scope=lambda p: p == INSIDE, resolve=lambda p: INSIDE)
            with self.subTest(kind=kind):
                self.assertEqual(cv.verify(file_exp(kind), probes), DORA)
                probes.open_file.assert_not_called()

    def test_any_doubt_is_refused(self):
        for answer in (mock.Mock(side_effect=RuntimeError), lambda p: 0, lambda p: None, lambda p: "no", lambda p: 1):
            probes = fakes(dora_scope=answer, resolve=spy("resolve"))
            with self.subTest(answer=answer):
                self.assertEqual(cv.verify(file_exp("file_digest"), probes), DORA)
                probes.resolve.assert_not_called()

    def test_real_probes_never_open_a_dora_path(self):
        opened, created, resolved = spy("open"), spy("CreateFileW"), spy("realpath")
        with mock.patch("builtins.open", opened), mock.patch.object(cv, "_CreateFileW", created, create=True), \
                mock.patch("os.path.realpath", resolved):
            probes = cv.real_probes(lambda p: True)
            results = [cv.verify(file_exp(kind), probes) for kind in FILE_KINDS]
        self.assertEqual(results, [DORA] * len(FILE_KINDS))
        opened.assert_not_called()
        created.assert_not_called()
        resolved.assert_not_called()

    def test_opened_handle_in_scope_is_never_answered(self):
        # the path passed every check, then a swap made the opened object a Dora one
        for kind in FILE_KINDS:
            read = spy("read")
            handle = Handle(st=AssertionError("stat"), answer=read, final=INSIDE)
            probes = fakes(dora_scope=lambda p: p == INSIDE, open_file=lambda p, h=handle: h)
            with self.subTest(kind=kind):
                self.assertEqual(cv.verify(file_exp(kind), probes), DORA)
                read.assert_not_called()
                self.assertTrue(handle.closed)

    def test_dora_landing_spot_is_dora_whatever_its_shape(self):
        # a short name expands to a long Dora path only while the file exists: if a
        # malformed Dora landing spot said probe_error, the reason would tell existence
        shapes = (INSIDE + "­", INSIDE + "\x00", INSIDE + " ", INSIDE + "x" * cv.MAX_PATH_CHARS)

        def in_dora(p):
            return isinstance(p, str) and p.startswith(INSIDE)

        for kind in FILE_KINDS:
            for shape in shapes:
                with self.subTest(kind=kind, shape=shape[-3:], spot="resolved"):
                    probes = fakes(dora_scope=in_dora, resolve=lambda p, s=shape: s)
                    self.assertEqual(cv.verify(file_exp(kind), probes), DORA)
                    probes.open_file.assert_not_called()
                with self.subTest(kind=kind, shape=shape[-3:], spot="opened"):
                    read = spy("read")
                    handle = Handle(st=AssertionError("stat"), answer=read, final=shape)
                    probes = fakes(dora_scope=in_dora, open_file=lambda p, h=handle: h)
                    self.assertEqual(cv.verify(file_exp(kind), probes), DORA)
                    read.assert_not_called()
                    self.assertTrue(handle.closed)

    def test_handle_final_path_doubt_is_unknown(self):
        finals = (
            OSError("final"), None, "\\\\host\\share\\f.txt", "UNC\\host\\share\\f.txt", ABS + "\x00",
            DIR + SEP + "g.txt",
        )
        for final in finals:
            for kind in FILE_KINDS:
                read = spy("read")
                probes = fakes(open_file=opens(answer=read, final=final))
                with self.subTest(final=final, kind=kind):
                    self.assertEqual(cv.verify(file_exp(kind), probes), PROBE_ERROR)
                    read.assert_not_called()
        doubt = fakes(dora_scope=lambda p: 1 / 0 if p != ABS else False, open_file=opens(final=DIR + SEP + "g.txt"))
        self.assertEqual(cv.verify(file_exp("file_absent"), doubt), DORA)

    def test_hard_linked_bytes_are_not_measured(self):
        read = spy("read")
        probes = fakes(open_file=opens(st=fstat(4, links=2), answer=read))
        linked = cv.Result(cv.UNKNOWN, "linked")
        self.assertEqual(cv.verify(file_exp("file_size"), probes), linked)
        self.assertEqual(cv.verify(file_exp("file_digest"), probes), linked)
        self.assertEqual(cv.verify(file_exp("file_exists"), probes), cv.Result(cv.VERIFIED, "present"))
        self.assertEqual(cv.verify(file_exp("file_absent"), probes), cv.Result(cv.NOT_VERIFIED, "present"))
        read.assert_not_called()


class BoundsTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows file handles")
    def test_over_cap_file_is_never_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "big.bin"
            path.touch()
            os.truncate(path, cv.MAX_DIGEST_BYTES + 1)  # sparse: no real bytes written
            with mock.patch("os.read", wraps=os.read) as read:
                result = cv.verify(file_exp("file_digest", str(path)), cv.real_probes(lambda p: False))
        self.assertEqual(result, cv.Result(cv.UNKNOWN, "too_big"))
        read.assert_not_called()

    def test_growing_file_reads_at_most_cap_plus_one(self):
        handle = Handle(st=fstat(10), answer=lambda n: b"x" * n)
        probes = fakes(open_file=lambda p: handle)
        with mock.patch.object(cv, "MAX_DIGEST_BYTES", 100):
            result = cv.verify(file_exp("file_digest"), probes)
        self.assertEqual(result, cv.Result(cv.UNKNOWN, "too_big"))
        self.assertLessEqual(handle.given, 101)

    def test_file_exactly_at_cap_is_digested(self):
        data = b"0123456789"
        probes = fakes(open_file=opens(st=fstat(10), answer=io.BytesIO(data).read))
        with mock.patch.object(cv, "MAX_DIGEST_BYTES", 10), mock.patch.object(cv, "_CHUNK", 3):
            result = cv.verify(file_exp("file_digest", sha256=sha(data)), probes)
        self.assertEqual(result, cv.Result(cv.VERIFIED, "match"))

    def endless(self, record):
        def probe(limit):
            record["limit"] = limit
            n = 0
            while True:
                record["pulled"] = n = n + 1
                yield f"p{n}.exe"

        return probe

    def test_scan_stops_at_the_limit(self):
        exps = (
            ({"kind": "process_running", "image": "none.exe"}, "processes"),
            ({"kind": "process_absent", "image": "none.exe"}, "processes"),
            ({"kind": "window_title", "title": "none"}, "windows"),
        )
        with mock.patch.object(cv, "MAX_SCANNED", 3):
            for exp, probe in exps:
                record = {}
                with self.subTest(kind=exp["kind"]):
                    result = cv.verify(exp, fakes(**{probe: self.endless(record)}))
                    self.assertEqual(result, cv.Result(cv.UNKNOWN, "scan_limit"))
                    self.assertEqual(record["limit"], 3)
                    self.assertLessEqual(record["pulled"], 3)

    def test_scan_edges(self):
        with mock.patch.object(cv, "MAX_SCANNED", 3):
            hit = cv.verify({"kind": "process_running", "image": "p3.exe"}, fakes(processes=self.endless({})))
            self.assertEqual(hit, cv.Result(cv.VERIFIED, "present"))
            late = cv.verify({"kind": "process_running", "image": "p4.exe"}, fakes(processes=self.endless({})))
            self.assertEqual(late, cv.Result(cv.UNKNOWN, "scan_limit"))
            absent = {"kind": "process_absent", "image": "x.exe"}
            full = cv.verify(absent, fakes(processes=lambda limit: ["a", "b", "c"]))
            self.assertEqual(full, cv.Result(cv.UNKNOWN, "scan_limit"))
            short = cv.verify(absent, fakes(processes=lambda limit: ["a", "b"]))
            self.assertEqual(short, cv.Result(cv.VERIFIED, "missing"))


def bad_inputs():
    path_cases = [
        "f.txt", "", None, 5, DIR + SEP + ".." + SEP + "f.txt", DIR + SEP + "." + SEP + "f.txt",
        DIR + SEP + ".", DIR + SEP + "a" * 1100, ABS + "\x00", ABS + "\u202e", ABS + "\u200b",
    ]
    if NT:
        path_cases += [
            "C:f.txt", "\\\\host\\share\\f.txt", "//host/share/f.txt", "\\\\?\\C:\\f.txt",
            "\\\\.\\C:\\f.txt", "C:\\f.txt:stream", "\u00e9:\\f.txt", "\\f.txt",
        ]
    cases = [file_exp("file_exists", p) for p in path_cases]
    cases += [None, [], "file_exists", {}, {"path": ABS}, {"kind": ["file_exists"], "path": ABS}]
    cases += [{"kind": "file_gone", "path": ABS}, {"kind": "file_exists"}, {"kind": "file_exists", "path": ABS, "x": 1}]
    cases += [{"kind": "file_exists", "path": ABS, "p\u00e4th": 1}, {"kind": "file_exists", "path": ABS, 1: 1}]
    cases += [file_exp("file_size", size=v) for v in (True, -1, 1.0, 2**63, "4")]
    cases += [
        {"kind": "file_size", "path": ABS, "min": 5, "max": 4},
        {"kind": "file_size", "path": ABS, "size": 4, "min": 1},
        {"kind": "file_size", "path": ABS},
    ]
    cases += [file_exp("file_digest", sha256=v) for v in ("A" * 64, "0" * 63, "g" * 64, ["0"] * 64, None)]
    images = ("a\\b.exe", "a/b.exe", "c:a.exe", "", "a" * 261, "\u00e4.exe", ".", "..", "a\x07.exe", "a?.exe", 5)
    cases += [{"kind": k, "image": v} for v in images for k in ("process_running", "process_absent")]
    titles = ("", "a\x00b", "a\u200bb", "a" * 513, 5, None)
    cases += [{"kind": "window_title", "title": v} for v in titles]
    cases += [{"kind": "window_title", "title": "a", "match": v} for v in ("suffix", "Exact", None)]
    return cases


class InputContractTest(unittest.TestCase):
    def test_bad_expectations_are_refused_before_any_probe(self):
        def check(exp):
            probes = all_spies()
            self.assertEqual(cv.verify(exp, probes), BAD_EXP)
            for name in ("dora_scope", "resolve", "open_file", "processes", "windows"):
                getattr(probes, name).assert_not_called()

        each(self, bad_inputs(), check)

    def test_edges_that_are_accepted(self):
        probes = fakes(open_file=opens())
        exps = (
            file_exp("file_size", size=0),
            {"kind": "file_size", "path": ABS, "min": 4, "max": 4},
            {"kind": "file_size", "path": ABS, "max": cv.MAX_INT},
            file_exp("file_exists", DIR + SEP + "a" * (cv.MAX_PATH_CHARS - len(DIR) - 1)),
        )
        for exp in exps:
            with self.subTest(exp=str(exp)[:60]):
                self.assertNotEqual(cv.verify(exp, probes).reason, "bad_expectation")
        window = cv.verify({"kind": "window_title", "title": "a" * 512}, fakes(windows=lambda n: ["a" * 512]))
        self.assertEqual(window, cv.Result(cv.VERIFIED, "present"))
        image = cv.verify({"kind": "process_running", "image": "a" * 260}, fakes(processes=lambda n: ["a" * 260]))
        self.assertEqual(image, cv.Result(cv.VERIFIED, "present"))


class HostileInputTest(unittest.TestCase):
    def safe(self, exp, probes):
        result = cv.verify(exp, probes)
        self.assertIsInstance(result, cv.Result)
        self.assertIn(result.triple, cv.TRIPLES)
        self.assertNotEqual(result.triple, cv.VERIFIED)
        return result

    @unittest.skipUnless(NT, "Windows drops trailing dots and spaces")
    def test_trailing_dot_or_space_aliases_are_refused(self):
        # "C:\dora \x" opens C:\dora\x when it exists but resolves to a \\?\ path when it
        # does not, so the answer would tell whether a Dora file exists
        aliases = (
            "C:\\dora \\secret.txt",
            "C:\\dora. .\\secret.txt",
            "C:\\dora.\\secret.txt",
            "C:\\dora\\secret.txt.",
            "C:\\dora\\secret.txt ",
        )
        for path in aliases:
            probes = fakes(dora_scope=spy("dora_scope"), resolve=spy("resolve"))
            with self.subTest(path=path):
                self.assertEqual(cv.verify({"kind": "file_exists", "path": path}, probes), BAD_EXP)
                probes.dora_scope.assert_not_called()
                probes.resolve.assert_not_called()

    def test_hostile_path_parts(self):
        seen = []

        def denied(path):
            seen.append(path)
            raise PermissionError(path)

        values = list(HOSTILE_PATH_PARTS) + [DIR + SEP + part for part in HOSTILE_PATH_PARTS]
        for kind in FILE_KINDS:
            each(self, values, lambda p, kind=kind: self.safe(file_exp(kind, p), fakes(open_file=denied)))
        self.assertEqual([p for p in seen if p.startswith(("\\\\", "//"))], [])

    def test_hostile_text_in_every_field(self):
        probes = fakes(open_file=opens(), processes=lambda n: [], windows=lambda n: [])

        def check(text):
            self.safe({"kind": "window_title", "title": text}, probes)
            self.safe({"kind": "process_running", "image": text}, probes)
            self.safe({"kind": text, "path": ABS}, probes)
            self.safe(file_exp("file_digest", sha256=text), probes)
            self.safe(file_exp("file_exists", text), probes)
            self.safe({"kind": "file_exists", "path": ABS, text: 1}, probes)

        each(self, HOSTILE_TEXT, check)

    def test_hostile_window_titles_never_match_exactly(self):
        target = "Report - Notepad"
        zero_width, right_to_left = chr(0x200B), chr(0x202E)
        look_alikes = [target + zero_width, right_to_left + target, target + "\x00", target + " ", target.upper()]
        probes = fakes(windows=lambda n: list(HOSTILE_TEXT) + look_alikes)
        result = cv.verify({"kind": "window_title", "title": target}, probes)
        self.assertEqual(result, cv.Result(cv.NOT_VERIFIED, "missing"))

    def test_hostile_numbers(self):
        def check(n):
            valid = type(n) is int and 0 <= n <= cv.MAX_INT
            for field in ("size", "min", "max"):
                result = cv.verify({"kind": "file_size", "path": ABS, field: n}, fakes(open_file=opens()))
                if not valid:
                    self.assertEqual(result, BAD_EXP)

        each(self, HOSTILE_NUMBERS, check)

    def test_hostile_json(self):
        probes = fakes(open_file=opens(), windows=lambda n: [])

        def check(raw):
            try:
                value = json.loads(raw)
            except (TypeError, ValueError, RecursionError):
                value = raw
            for exp in (value, file_exp("file_size", size=value), {"kind": "window_title", "title": value}):
                self.safe(exp, probes)

        each(self, HOSTILE_JSON, check)


SOURCE = Path(cv.__file__).read_text(encoding="utf-8")


class StaticTest(unittest.TestCase):
    nodes = list(ast.walk(ast.parse(SOURCE)))

    def test_imports_are_stdlib_only(self):
        allowed = {"ctypes", "hashlib", "msvcrt", "os", "stat", "sys", "unicodedata", "dataclasses", "typing"}
        for node in self.nodes:
            if isinstance(node, ast.Import):
                names = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                names = {node.module.split(".")[0]}
            else:
                continue
            self.assertLessEqual(names, allowed)

    def test_read_only_handles_and_no_writes(self):
        calls = [n for n in self.nodes if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
        self.assertEqual([n for n in calls if n.func.id == "open"], [])
        creates = [n for n in calls if n.func.id == "_CreateFileW"]
        self.assertEqual(len(creates), 1)
        consts = {
            target.id: node.value.value
            for node in self.nodes
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        args = creates[0].args
        self.assertEqual(consts[args[1].id], 0x80000000)  # GENERIC_READ and nothing else
        self.assertEqual(consts[args[2].id] & 0x4, 0)  # no FILE_SHARE_DELETE: what is held cannot move
        self.assertEqual(consts[args[4].id], 3)  # OPEN_EXISTING: never creates
        relative = [n for n in calls if n.func.id == "_NtCreateFile"]
        self.assertEqual(len(relative), 1)
        names = [a.id if isinstance(a, ast.Name) else None for a in relative[0].args]
        self.assertEqual((names[1], names[6], consts[names[7]]), ("access", "_SHARE", 1))  # FILE_OPEN: never creates
        accesses = [ast.unparse(n.value) for n in self.nodes if isinstance(n, ast.Assign) and ast.unparse(n).startswith("access =")]
        self.assertEqual(accesses, ["_GENERIC_READ | _SYNCHRONIZE"])
        self.assertEqual(consts["_SYNCHRONIZE"], 0x00100000)
        options = [n.value for n in self.nodes if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == names[8]]
        parts = {c.value for c in ast.walk(options[0]) if isinstance(c, ast.Constant)}
        self.assertEqual(parts, {0x00200000, 0x4000, 0x20})  # no link following, backup intent, sync I/O; no delete
        attrs = [n for n in self.nodes if isinstance(n, ast.Attribute)]
        os_attrs = {n.attr for n in attrs if isinstance(n.value, ast.Name) and n.value.id == "os"}
        self.assertLessEqual(os_attrs, {"name", "path", "fstat", "read", "close", "O_RDONLY"})
        path_attrs = {n.attr for n in attrs if isinstance(n.value, ast.Attribute) and n.value.attr == "path"}
        self.assertLessEqual(path_attrs, {"realpath", "dirname", "normcase"})
        self.assertFalse([n.attr for n in attrs if "write" in n.attr.lower()])

    def test_forbidden_words(self):
        # spelled in pieces so this test file holds none of them either
        for word in ("ff" + "mpeg", "sub" + "process", "def " + "heartbeat", "project" + "_folders", "connec" + "tors"):
            self.assertNotIn(word, SOURCE)
        self.assertNotIn("jarvis", {n.module.split(".")[0] for n in self.nodes if isinstance(n, ast.ImportFrom)})


@unittest.skipUnless(sys.platform == "win32", "Windows junctions")
class SwapRaceTest(unittest.TestCase):
    """Real files and junctions; the swap happens inside the resolve probe, after the path checks
    and before the open, so no timing is involved."""

    def setUp(self):
        import _winapi

        self.junction = _winapi.CreateJunction
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.dora = self.root / "dora"
        self.dora.mkdir()
        (self.dora / "f.bin").write_bytes(SECRET)
        (self.dora / "bare").mkdir()  # a Dora folder without f.bin

    def in_dora(self, path):
        path, dora = os.path.normcase(path), os.path.normcase(str(self.dora))
        return path == dora or path.startswith(dora + os.sep)

    def link(self, into, at):
        self.junction(str(into), str(at))
        self.addCleanup(os.rmdir, str(at))  # removes the junction, never its target

    def link_gone(self, work, at):
        missing = self.dora / ("gone-" + work.name)
        missing.mkdir()  # a junction needs an existing target when it is made
        self.link(missing, at)
        missing.rmdir()

    def swap_parent(self, work):
        work.rename(work.with_name(work.name + ".old"))
        self.link(self.dora, work)

    def swap_parent_to_gone(self, work):
        work.rename(work.with_name(work.name + ".old"))
        self.link_gone(work, work)

    def swap_leaf_to_gone(self, work):
        (work / "f.bin").unlink()
        self.link_gone(work, work / "f.bin")

    def swap_parent_to_bare(self, work):
        work.rename(work.with_name(work.name + ".old"))
        self.link(self.dora / "bare", work)

    def reparse(self, work, code, buf):
        """Send one reparse-point control to the folder work through a handle that has only
        FILE_WRITE_ATTRIBUTES, as an unprivileged second process could."""
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]  # fmt: skip
        k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_char_p, wintypes.DWORD,
                                        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                        ctypes.c_void_p]  # fmt: skip
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.CreateFileW(str(work), 0x100, 0x7, None, 3, 0x02000000 | 0x00200000, None)
        self.assertNotIn(handle, (None, ctypes.c_void_p(-1).value), ctypes.get_last_error())
        try:
            done = k32.DeviceIoControl(handle, code, buf, len(buf), None, 0, ctypes.byref(wintypes.DWORD()), None)
            self.assertTrue(done, ctypes.get_last_error())
        finally:
            k32.CloseHandle(handle)

    def convert_in_place(self, work, into):
        """Turn the empty folder work into a junction to into, keeping the same folder object:
        an open handle to work now names a link."""
        import struct

        sub = ("\\??\\" + str(into)).encode("utf-16-le")
        data = struct.pack("<HHHH", 0, len(sub), len(sub) + 2, 0) + sub + b"\0\0" + b"\0\0"
        buf = struct.pack("<IHH", 0xA0000003, len(data), 0) + data  # IO_REPARSE_TAG_MOUNT_POINT
        self.addCleanup(os.rmdir, str(work))  # removes the junction, never its target
        self.reparse(work, 0x000900A4, buf)  # FSCTL_SET_REPARSE_POINT

    def revert_in_place(self, work):
        """Turn the junction work back into the plain empty folder it was."""
        import struct

        self.reparse(work, 0x000900AC, struct.pack("<IHH", 0xA0000003, 0, 0))  # FSCTL_DELETE_REPARSE_POINT

    def convert_held_into_dora(self, work):
        self.convert_in_place(work, self.dora)

    def convert_held_into_bare(self, work):
        self.convert_in_place(work, self.dora / "bare")

    def race(self, kind, swap=None, during="resolve", file=True, gap=False):
        """during="resolve": swap after the path checks, before the folder is held;
        during="leaf": swap after the held folder's final-path check, before the leaf open;
        gap: the leaf lookup then finds nothing, as a file system may answer inside a link."""
        work = self.root / f"work-{swap.__name__ if swap else 'none'}-{kind}"
        work.mkdir()
        if file:
            (work / "f.bin").write_bytes(SECRET)
        real = cv.real_probes(self.in_dora)
        done = []

        def run_swap():
            swap(work)
            done.append(swap)  # a swap that raised inside a probe would read as a refusal

        def resolve(path):
            target = real.resolve(path)
            if swap and during == "resolve":
                run_swap()
            return target

        opened = cv._Opened

        def leaf_open(path, flags, holds=None):
            if swap and during == "leaf" and holds is not None:
                run_swap()
                if gap:
                    raise FileNotFoundError(path)
            return opened(path, flags, holds)

        fields = {"file_size": {"size": len(SECRET)}, "file_digest": {"sha256": sha(SECRET)}}.get(kind, {})
        exp = {"kind": kind, "path": str(work / "f.bin"), **fields}
        with mock.patch("os.read", wraps=os.read) as read, mock.patch.object(cv, "_Opened", leaf_open):
            result = cv.verify(exp, dataclasses.replace(real, resolve=resolve))
        self.assertEqual(done, [swap] if swap else [])
        return result, read.call_count

    def assert_refused(self, swap):
        for kind in FILE_KINDS:
            with self.subTest(kind=kind):
                result, reads = self.race(kind, swap)
                self.assertIn(result, (PROBE_ERROR, DORA))
                self.assertEqual(reads, 0)

    def test_without_a_swap_the_same_check_is_answered(self):
        expected = {
            "file_exists": cv.Result(cv.VERIFIED, "present"),
            "file_absent": cv.Result(cv.NOT_VERIFIED, "present"),
            "file_size": cv.Result(cv.VERIFIED, "match"),
            "file_digest": cv.Result(cv.VERIFIED, "match"),
        }
        for kind, want in expected.items():
            with self.subTest(kind=kind):
                self.assertEqual(self.race(kind)[0], want)

    def test_parent_folder_swapped_for_a_junction_into_dora(self):
        self.assert_refused(self.swap_parent)

    def test_parent_folder_swapped_for_a_junction_into_a_dora_folder_without_the_file(self):
        self.assert_refused(self.swap_parent_to_bare)

    def test_held_folder_turned_into_a_junction_answers_the_same_with_or_without_the_dora_file(self):
        for kind in FILE_KINDS:
            with self.subTest(kind=kind):
                present = self.race(kind, self.convert_held_into_dora, during="leaf", file=False)
                missing = self.race(kind, self.convert_held_into_bare, during="leaf", file=False)
                self.assertEqual((present, missing), ((PROBE_ERROR, 0),) * 2)

    def test_held_folder_turned_into_a_junction_is_refused_even_when_the_lookup_finds_nothing(self):
        for kind in FILE_KINDS:
            with self.subTest(kind=kind):
                result = self.race(kind, self.convert_held_into_bare, during="leaf", file=False, gap=True)
                self.assertEqual(result, (PROBE_ERROR, 0))

    def toggle_around_the_no_answer(self, kind, into):
        """The held empty work folder is made a junction to into right after the leaf lookup in
        it found nothing, and made plain again before anything else looks at it, or after verify.
        Returns the answer, the reads and every open by path made while it was a junction."""
        work = self.root / f"toggle-{into.name}-{kind}"
        work.mkdir()
        events, by_path = [], []
        opened, still = cv._Opened, cv._still_a_folder

        def revert():
            if events == ["convert"]:
                self.revert_in_place(work)
                events.append("revert")

        def watched_open(path, flags, holds=None):
            if holds is None and events == ["convert"]:
                by_path.append(path)
            try:
                return opened(path, flags, holds)
            except FileNotFoundError:
                if holds is not None and not events:
                    self.convert_in_place(work, into)
                    events.append("convert")  # a convert that raised would read as a refusal
                raise

        def still_a_folder(held):
            revert()
            return still(held)

        fields = {"file_size": {"size": len(SECRET)}, "file_digest": {"sha256": sha(SECRET)}}.get(kind, {})
        exp = {"kind": kind, "path": str(work / "f.bin"), **fields}
        try:
            with (
                mock.patch("os.read", wraps=os.read) as read,
                mock.patch.object(cv, "_Opened", watched_open),
                mock.patch.object(cv, "_still_a_folder", still_a_folder),
            ):
                result = cv.verify(exp, cv.real_probes(self.in_dora))
        finally:
            revert()
        self.assertEqual(events, ["convert", "revert"])
        return result, read.call_count, by_path

    def test_held_folder_made_a_junction_only_around_the_no_answer_gives_the_same_bytes(self):
        for kind in FILE_KINDS:
            with self.subTest(kind=kind):
                present = self.toggle_around_the_no_answer(kind, self.dora)
                absent = self.toggle_around_the_no_answer(kind, self.dora / "bare")
                self.assertEqual(repr(present), repr(absent))
                self.assertEqual(present, (PROBE_ERROR, 0, []))

    def test_a_name_outside_the_bmp_is_looked_up_whole(self):
        (self.root / "\U0001f600\U0001f600.bin").write_bytes(SECRET)
        real = cv.real_probes(self.in_dora)
        # counted in code points the first lookup would ask for "..b" and the second for the file
        for name, want in (("\U0001f600\U0001f600.bin", "present"), ("\U0001f600\U0001f600.binzz", "probe_error")):
            with self.subTest(name=name):
                exp = {"kind": "file_exists", "path": str(self.root / name)}
                self.assertEqual(cv.verify(exp, real).reason, want)

    def test_a_device_name_is_not_answered_as_missing(self):
        exp = {"kind": "file_absent", "path": str(self.root / "NUL")}
        self.assertEqual(cv.verify(exp, cv.real_probes(self.in_dora)), PROBE_ERROR)

    def test_a_target_with_no_name_below_its_folder_is_not_opened(self):
        with self.assertRaisesRegex(OSError, "no single name"):
            cv._win_open_file(str(self.root) + "\\")

    def test_nothing_found_is_one_fixed_os_error_never_file_not_found(self):
        # a FileNotFoundError reaching verify would read as "missing"
        for path in (self.root / "none.bin", self.root / "gone" / "f.bin", self.dora / "f.bin" / "f.bin"):
            with self.subTest(path=path), self.assertRaisesRegex(OSError, "nothing found") as caught:
                cv._win_open_file(str(path))
            self.assertNotIsInstance(caught.exception, (FileNotFoundError, NotADirectoryError))

    def test_a_folder_that_is_a_junction_is_not_held(self):
        work = self.root / "via"
        work.mkdir()
        self.convert_in_place(work, self.dora)
        with self.assertRaisesRegex(OSError, "not where the path says"):
            cv._win_open_file(str(work / "f.bin"))

    def test_path_on_a_missing_drive_is_a_probe_error(self):
        free = [d for d in "ZYXWVUTSRQPONMLKJIHGFED" if not os.path.exists(f"{d}:\\")]
        self.assertTrue(free)
        exp = {"kind": "file_exists", "path": f"{free[0]}:\\cuse\\f.bin"}
        self.assertEqual(cv.verify(exp, cv.real_probes(self.in_dora)), PROBE_ERROR)

    def test_parent_folder_swapped_for_a_junction_to_a_missing_dora_folder(self):
        self.assert_refused(self.swap_parent_to_gone)

    def test_file_swapped_for_a_junction_to_a_missing_dora_folder(self):
        self.assert_refused(self.swap_leaf_to_gone)

    def test_hard_link_to_a_dora_file_is_not_measured(self):
        linked = self.root / "linked.bin"
        os.link(self.dora / "f.bin", linked)
        probes = cv.real_probes(self.in_dora)
        with mock.patch("os.read", wraps=os.read) as read:
            size = cv.verify({"kind": "file_size", "path": str(linked), "size": len(SECRET)}, probes)
            digest = cv.verify({"kind": "file_digest", "path": str(linked), "sha256": sha(SECRET)}, probes)
        self.assertEqual((size, digest), (cv.Result(cv.UNKNOWN, "linked"),) * 2)
        read.assert_not_called()


@unittest.skipUnless(sys.platform == "win32", "Windows probes")
class RealWindowsProbesTest(unittest.TestCase):
    """Read-only: lists processes and window titles, never touches them."""

    probes = cv.real_probes(lambda p: False)

    def test_own_process_is_running(self):
        exp = {"kind": "process_running", "image": os.path.basename(sys.executable)}
        self.assertEqual(cv.verify(exp, self.probes), cv.Result(cv.VERIFIED, "present"))

    def test_unknown_image_is_absent(self):
        exp = {"kind": "process_absent", "image": "cuse-verify-no-such-image-0.exe"}
        self.assertEqual(cv.verify(exp, self.probes), cv.Result(cv.VERIFIED, "missing"))

    def test_unknown_window_is_missing(self):
        exp = {"kind": "window_title", "title": "cuse-verify no such window 0"}
        self.assertEqual(cv.verify(exp, self.probes), cv.Result(cv.NOT_VERIFIED, "missing"))

    def test_real_probes_are_bounded(self):
        for probe in (cv._win_processes, cv._win_windows):
            items = list(probe(3))
            self.assertLessEqual(len(items), 3)
            self.assertTrue(all(isinstance(item, str) for item in items))
        exp = {"kind": "process_running", "image": "cuse-verify-no-such-image-0.exe"}
        with mock.patch.object(cv, "MAX_SCANNED", 1):
            self.assertEqual(cv.verify(exp, self.probes), cv.Result(cv.UNKNOWN, "scan_limit"))

    def test_title_cut_in_utf16_units_never_equals_a_shorter_expected_title(self):
        import ctypes

        expected = "a" * 511 + "\U0001f600"  # 512 chars, 513 UTF-16 units
        caption = expected + "x"

        def text(hwnd, buffer, size):
            units = caption.encode("utf-16-le")[: 2 * (size - 1)]
            ctypes.memmove(buffer, units + b"\0\0", len(units) + 2)
            return len(units) // 2

        exp = {"kind": "window_title", "title": expected}
        with (
            mock.patch.object(cv, "_EnumWindows", lambda proc, lparam: proc(1, 0) or 1),
            mock.patch.object(cv, "_IsWindowVisible", lambda hwnd: 1),
            mock.patch.object(cv, "_GetWindowTextW", text),
        ):
            self.assertEqual(list(cv._win_windows(1)), [caption])
            self.assertEqual(cv.verify(exp, self.probes), cv.Result(cv.NOT_VERIFIED, "missing"))

    def test_broken_snapshot_walk_is_not_absence(self):
        import ctypes

        def broken_next(handle, entry):
            ctypes.set_last_error(5)  # ERROR_ACCESS_DENIED, not ERROR_NO_MORE_FILES
            return 0

        exp = {"kind": "process_absent", "image": "cuse-verify-no-such-image-0.exe"}
        with mock.patch.object(cv, "_Next", broken_next):
            self.assertRaises(OSError, cv._win_processes, cv.MAX_SCANNED)
            self.assertEqual(cv.verify(exp, self.probes), cv.Result(cv.UNKNOWN, "probe_error"))


if __name__ == "__main__":
    unittest.main()
