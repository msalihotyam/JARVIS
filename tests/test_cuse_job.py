"""CUSEJOB1A: acceptance jobs data file and its pure, fail-closed loader.

Every load runs on temp copies of dev/cuse/jobs.json and the catalog.
"""

import ast
import copy
import dataclasses
import io
import json
import shutil
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import cuse_job
from jarvis.cuse_job import Job, Refused, read_jobs
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

ROOT = Path(__file__).resolve().parents[1]
JOBS = ROOT / "dev" / "cuse" / "jobs.json"
CATALOG = ROOT / "dev" / "cuse" / "catalog.json"
TRIAL = cuse_job.TRIAL
PARENT = cuse_job.PARENT
OUTSIDE = (
    TRIAL + "\\..\\..\\x.txt", TRIAL + "\\..", TRIAL + "\\.", TRIAL + "\\x.",
    TRIAL + "\\x \\y.txt", TRIAL + "\\\\x.txt", TRIAL + "\\", TRIAL + "2",
    TRIAL + "-other\\x.txt", TRIAL.upper() + "\\x.txt", TRIAL + "\\x.txt:s",
    TRIAL + "\\*", TRIAL + "\\%TEMP%", TRIAL + "\\NUL", TRIAL + "\\con.txt",
    TRIAL + "\\.git", "%USERPROFILE%\\x.txt", "%TEMP%\\x.txt", "%APPDATA%",
    "C:\\x.txt", "C:x.txt", "\\\\server\\share\\x.txt", "\\x.txt",
)


class _Temp(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="cusejob-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.jobs = self.dir / "jobs.json"
        self.catalog = self.dir / "catalog.json"
        shutil.copyfile(JOBS, self.jobs)
        shutil.copyfile(CATALOG, self.catalog)
        self.doc = json.loads(JOBS.read_text(encoding="utf-8"))

    def load(self):
        return read_jobs(self.jobs, self.catalog)

    def write(self, doc):
        self.jobs.write_text(json.dumps(doc), encoding="utf-8")

    def write_bytes(self, raw, target=None):
        (target or self.jobs).write_bytes(raw)

    def refused(self, reason):
        self.assertEqual(self.load(), Refused(reason))

    def with_job(self, index, path, value):
        doc = copy.deepcopy(self.doc)
        node = doc["jobs"][index]
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
        return doc


class TestShipped(_Temp):
    def test_loads_ten_jobs_in_catalog_order(self):
        jobs = self.load()
        catalog = json.loads(CATALOG.read_text(encoding="utf-8"))["tasks"]
        self.assertIs(type(jobs), tuple)
        self.assertEqual([j.id for j in jobs], [t["id"] for t in catalog[:10]])
        for job, task in zip(jobs, catalog):
            self.assertIs(type(job), Job)
            self.assertEqual(job.target_window.app, task["app"])
            self.assertEqual(job.verify.method, "reread_after_action")
            self.assertEqual(
                (job.verify.kind, job.verify.target, job.verify.expect),
                (task["verify"]["kind"], task["verify"]["target"], task["verify"]["expect"]),
            )
            self.assertLessEqual(len(job.target_window.title_pattern), 80)
            self.assertLessEqual(len(job.end_state), 200)

    def test_records_are_frozen(self):
        job = self.load()[0]
        for record, field in ((job, "id"), (job.target_window, "app"), (job.verify, "kind")):
            with self.assertRaises(dataclasses.FrozenInstanceError):
                setattr(record, field, "x")

    def test_default_catalog_is_repo_catalog(self):
        self.assertEqual(cuse_job.DEFAULT_CATALOG, CATALOG)

    def test_first_job_may_name_parent(self):
        self.write(self.with_job(0, ("end_state",), "Open %s first." % PARENT))
        self.assertEqual(len(self.load()), 10)

    def test_later_catalog_task_appended_loads(self):
        doc = copy.deepcopy(self.doc)
        doc["jobs"].append({
            "id": "calculator-add",
            "target_window": {"app": "Calculator", "title_pattern": "Calculator"},
            "end_state": "The result display reads 6,912.",
            "verify": {"method": "reread_after_action", "kind": "window_text",
                       "target": "Calculator result display", "expect": "6,912"},
        })
        self.write(doc)
        self.assertEqual(len(self.load()), 11)


class TestFileRefusals(_Temp):
    def test_byte_level(self):
        rows = (
            (b"{" + b" " * cuse_job.MAX_BYTES + b"}", "too_big"),
            (b"\xef\xbb\xbf" + JOBS.read_bytes(), "bom"),
            (b'{"version": 1, "jobs": ["\xff"]}', "bad_utf8"),
            (b"{", "bad_json"),
            (b"", "bad_json"),
            (deep_json().encode(), "bad_json"),
            (b'{"version": 1.0, "jobs": []}', "bad_json"),
            (b'{"version": NaN, "jobs": []}', "bad_json"),
            (b'{"version": 1, "version": 1, "jobs": []}', "dup_key"),
        )
        for raw, reason in rows:
            with self.subTest(reason=reason, raw=raw[:30]):
                self.write_bytes(raw)
                self.refused(reason)

    def test_size_cap_edge(self):
        raw = JOBS.read_bytes()
        self.write_bytes(raw + b" " * (cuse_job.MAX_BYTES - len(raw)))
        self.assertEqual(len(self.load()), 10)
        self.write_bytes(raw + b" " * (cuse_job.MAX_BYTES + 1 - len(raw)))
        self.refused("too_big")

    def test_missing_and_unreadable(self):
        self.assertEqual(read_jobs(self.dir / "nope.json", self.catalog), Refused("missing"))
        self.assertEqual(read_jobs(self.dir, self.catalog), Refused("read_error"))
        self.assertEqual(read_jobs(None, self.catalog), Refused("read_error"))

    def test_int_and_bool_path_refused(self):
        """open() takes an int (or any __index__ object) as a file descriptor; the loader must never pass one on."""
        class Index:
            def __index__(self):
                return 0

        opened = []

        def spy(path, mode):
            if hasattr(path, "__index__"):  # never touch a real descriptor, even without the guard
                opened.append(path)
                return io.BytesIO(b"{}")
            return open(path, mode)

        with mock.patch.object(cuse_job, "open", spy, create=True):
            for path in (0, 1, True, False, Index()):
                with self.subTest(path=path):
                    self.assertEqual(read_jobs(path, self.catalog), Refused("read_error"))
                    self.assertEqual(read_jobs(self.jobs, path), Refused("catalog_read_error"))
        self.assertEqual(opened, [])

    def test_hostile_json_documents(self):
        expected = ("dup_key", "bad_type", "bad_json", "bad_json", "bad_json", "bad_json",
                    "fields", "fields", "fields", "fields", "fields", "fields")
        self.assertEqual(len(expected), len(HOSTILE_JSON))
        reasons = dict(zip(HOSTILE_JSON, expected))

        def check(text):
            self.write_bytes(text.encode())
            self.refused(reasons[text])

        each(self, HOSTILE_JSON, check)

    def test_top_level(self):
        rows = (
            ([], "bad_type"),
            ({"version": 1}, "fields"),
            ({"version": 1, "jobs": [], "x": 1}, "fields"),
            ({"version": "1", "jobs": []}, "bad_type"),
            ({"version": True, "jobs": []}, "bad_type"),
            ({"version": 2, "jobs": []}, "bad_version"),
            ({"version": 1, "jobs": {}}, "bad_type"),
            ({"version": 1, "jobs": []}, "empty"),
        )
        for doc, reason in rows:
            with self.subTest(doc=doc):
                self.write(doc)
                self.refused(reason)

    def test_hostile_numbers_as_version(self):
        def check(value):
            doc = dict(self.doc, version=value)
            self.jobs.write_text(json.dumps(doc), encoding="utf-8")
            result = self.load()
            self.assertIs(type(result), Refused)
            self.assertIn(result.reason, ("bad_type", "bad_json", "bad_version"))

        each(self, HOSTILE_NUMBERS, check)


class TestJobRefusals(_Temp):
    def test_table(self):
        rows = (
            ((), "not a job", "bad_type"),
            (("extra",), 1, "fields"),
            (("target_window",), [], "bad_type"),
            (("target_window", "extra"), "x", "fields"),
            (("verify",), "x", "bad_type"),
            (("verify", "extra"), "x", "fields"),
            (("id",), 7, "bad_type"),
            (("id",), True, "bad_type"),
            (("end_state",), None, "bad_type"),
            (("target_window", "app"), ["Notepad"], "bad_type"),
            (("verify", "expect"), 1, "bad_type"),
            (("id",), "Notepad_New", "bad_id"),
            (("id",), "a" * 49, "bad_id"),
            (("verify", "method"), "reread", "bad_method"),
            (("end_state",), "a" * 201, "too_long"),
            (("target_window", "title_pattern"), "a" * 81, "too_long"),
            (("target_window", "title_pattern"), " Notepad", "bad_text"),
            (("target_window", "title_pattern"), "a\\b", "outside_trial"),
            (("target_window", "title_pattern"), "%TEMP%", "outside_trial"),
            (("target_window", "title_pattern"), TRIAL, "bad_text"),
            (("target_window", "title_pattern"), "https://example.com", "bad_text"),
            (("target_window", "app"), "Dora", "dora"),
            (("target_window", "title_pattern"), "DORA Ekspertiz", "dora"),
            (("end_state",), "The dora window is open.", "dora"),
            (("end_state",), "Type the password.", "forbidden"),
            (("end_state",), "data\\x is open.", "forbidden"),
            (("end_state",), "Open jarvis.db now.", "forbidden"),
            (("end_state",), "Open %s now." % PARENT, "parent_not_allowed"),
            (("verify", "target"), PARENT, "parent_not_allowed"),
            (("verify", "target"), "C:\\x.txt", "outside_trial"),
            (("id",), "no-such-task", "not_in_catalog"),
            (("id",), "explorer-make-trial-folder", "order"),
            (("target_window", "app"), "File Explorer", "app_mismatch"),
            (("verify", "kind"), "file_exists", "verify_mismatch"),
            (("verify", "target"), TRIAL + "\\note2.txt", "verify_mismatch"),
            (("verify", "expect"), "cuse trial note 2", "verify_mismatch"),
        )
        for path, value, reason in rows:
            with self.subTest(path=path, reason=reason):
                if path:
                    self.write(self.with_job(1, path, value))
                else:
                    doc = copy.deepcopy(self.doc)
                    doc["jobs"][1] = value
                    self.write(doc)
                self.refused(reason)

    def test_missing_fields(self):
        for path in (("id",), ("end_state",), ("target_window", "app"), ("verify", "method")):
            with self.subTest(path=path):
                doc = copy.deepcopy(self.doc)
                node = doc["jobs"][1]
                for key in path[:-1]:
                    node = node[key]
                del node[path[-1]]
                self.write(doc)
                self.refused("fields")

    def test_hostile_text(self):
        def check(value):
            self.write(self.with_job(1, ("end_state",), value))
            result = self.load()
            self.assertIs(type(result), Refused)
            self.assertIn(result.reason, ("bad_text", "too_big"))

        each(self, HOSTILE_TEXT, check)

    def test_paths_outside_trial(self):
        for path in OUTSIDE:
            for where in (("end_state",), ("verify", "target")):
                with self.subTest(path=path, where=where):
                    value = "Open %s now." % path if where == ("end_state",) else path
                    self.write(self.with_job(1, where, value))
                    # a last-token trailing dot reads as a full stop; the exact catalog target still refuses it
                    ends_dot = where != ("end_state",) and path == TRIAL + "\\x."
                    self.refused("verify_mismatch" if ends_dot else "outside_trial")

    def test_order(self):
        doc = copy.deepcopy(self.doc)
        doc["jobs"][0], doc["jobs"][1] = doc["jobs"][1], doc["jobs"][0]
        self.write(doc)
        self.refused("order")
        doc = copy.deepcopy(self.doc)
        doc["jobs"].insert(2, copy.deepcopy(doc["jobs"][1]))
        self.write(doc)
        self.refused("order")


class TestCatalogRefusals(_Temp):
    def test_table(self):
        good = CATALOG.read_bytes()
        rows = (
            (b"{" + b" " * cuse_job.MAX_BYTES + b"}", "catalog_too_big"),
            (b"\xef\xbb\xbf" + good, "catalog_bom"),
            (b'{"tasks": ["\xff"]}', "catalog_bad_utf8"),
            (b"{", "catalog_bad_json"),
            (b'{"tasks": [], "tasks": []}', "catalog_dup_key"),
            (b"[]", "catalog_shape"),
            (b'{"tasks": []}', "catalog_shape"),
            (b'{"tasks": [1]}', "catalog_shape"),
            (b'{"tasks": [{"id": "a", "app": "b"}]}', "catalog_shape"),
            (b'{"tasks": [{"id": "a", "app": 1, "verify": {"kind": "k", "target": "t", "expect": "e"}}]}',
             "catalog_shape"),
        )
        for raw, reason in rows:
            with self.subTest(reason=reason, raw=raw[:30]):
                self.write_bytes(raw, self.catalog)
                self.refused(reason)

    def test_missing_catalog(self):
        self.assertEqual(read_jobs(self.jobs, self.dir / "nope.json"), Refused("catalog_missing"))


class TestNoSideEffects(_Temp):
    def test_no_network_or_process(self):
        boom = AssertionError("side effect")
        with mock.patch.object(socket, "socket", side_effect=boom), \
                mock.patch.object(subprocess, "Popen", side_effect=boom):
            self.assertEqual(len(self.load()), 10)
            self.write_bytes(b"{")
            self.refused("bad_json")

    def test_stdlib_imports_only(self):
        tree = ast.parse(Path(cuse_job.__file__).read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module)
        self.assertEqual(names, {"json", "re", "dataclasses", "pathlib"})


if __name__ == "__main__":
    unittest.main()
