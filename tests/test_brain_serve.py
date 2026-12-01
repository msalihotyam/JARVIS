"""BRAINTOOLSRV1B: ``python -m jarvis.brain_serve`` argv gate and in-process stdio runs."""

import ast
import io
import json
import tempfile
import unittest
from pathlib import Path

from jarvis import brain_serve, brain_tools
from tests.adversarial import HOSTILE_PATH_PARTS, each

SOURCE = Path(brain_serve.__file__)


class Spy:
    def __init__(self):
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "brain"
        self.home = self.tmp / "svc"
        self.root.mkdir()
        self.home.mkdir()
        (self.root / "note.md").write_text("hello", encoding="utf-8")
        self.record = str(self.tmp / "rec.jsonl")

    def args(self, root=None, home=None, record=None):
        return ["--root", str(self.root) if root is None else root, "--home", str(self.home) if home is None else home,
                "--record", self.record if record is None else record]

    def run_main(self, argv, stdin=b"", serve=None):
        out, err = io.BytesIO(), io.StringIO()
        code = brain_serve.main(argv, stdin=io.BytesIO(stdin), stdout=out, stderr=err, serve=serve)
        return code, out.getvalue(), err.getvalue()

    def refused(self, argv):
        spy = Spy()
        code, out, err = self.run_main(argv, serve=spy)
        self.assertEqual((code, out, spy.calls), (2, b"", []))
        self.assertEqual(err.count("\n"), 1)
        self.assertTrue(err.endswith("\n"))
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), [])  # ensure never ran


class ArgvTests(Case):
    def test_missing_extra_and_repeated_args(self):
        full = self.args()
        for argv in ([], full[:2], full[:4], full[:5], full + ["--root", str(self.root)], full + ["x"],
                     ["--root", str(self.root), "--root", str(self.root), "--home", str(self.home)],
                     ["--root", str(self.root), "--home", str(self.home), "--home", str(self.home)],
                     ["--root", str(self.root), "--home", str(self.home), "--extra", self.record],
                     ["--root=" + str(self.root), "--home", str(self.home), "--record", self.record, "-", "-"],
                     ["--root", "--home", str(self.home), "--record", self.record, "x"], "--root", None):
            with self.subTest(argv=argv):
                self.refused(argv)

    def test_root_must_be_an_existing_absolute_plain_folder(self):
        for root in (str(self.root / "note.md"), str(self.tmp / "missing"), "brain",
                     str(self.root) + "\\..\\brain", str(self.root) + "/../brain",
                     "\\\\server\\share\\brain", "//server/share/brain", "\\\\?\\" + str(self.root), ""):
            with self.subTest(root=root):
                self.refused(self.args(root=root))

    def test_home_missing_relative_or_file(self):
        for home in (str(self.tmp / "missing"), "svc", str(self.home) + "\\..\\svc", str(self.root / "note.md"),
                     "\\\\server\\share\\svc"):
            with self.subTest(home=home):
                self.refused(self.args(home=home))

    def test_record_parent_must_exist(self):
        for record in (str(self.tmp / "missing" / "rec.jsonl"), "rec.jsonl", "\\\\server\\share\\rec.jsonl"):
            with self.subTest(record=record):
                self.refused(self.args(record=record))

    def test_hostile_path_parts_never_serve(self):
        def check(part):
            for flag in ("root", "home"):
                self.refused(self.args(**{flag: part if type(part) is str and part else "x"}))
        each(self, HOSTILE_PATH_PARTS, check)

    def test_refused_home_is_exit_2_and_no_server(self):
        protected = self.tmp / "data"  # talk_home refuses a protected root
        protected.mkdir()
        spy = Spy()
        code, out, err = self.run_main(self.args(home=str(protected)), serve=spy)
        self.assertEqual((code, out, spy.calls, err.count("\n")), (2, b"", [], 1))
        self.assertIn("ROOT_PROTECTED", err)


def frame(*messages):
    return b"".join(json.dumps(m).encode() + b"\n" for m in messages)


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}


class ServeTests(Case):
    def replies(self, out):
        return [json.loads(line) for line in out.splitlines()]

    def test_initialize_and_tools_list_answer_exactly_tool_list(self):
        code, out, err = self.run_main(self.args(), frame(INIT, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        self.assertEqual((code, err), (0, ""))
        replies = self.replies(out)
        self.assertEqual([r["id"] for r in replies], [1, 2])
        self.assertEqual(replies[1]["result"]["tools"], brain_tools.tool_list())
        self.assertEqual(len(replies[1]["result"]["tools"]), 4)

    def test_propose_lands_one_file_in_the_inbox(self):
        record = json.dumps({"kind": "question", "question": "why?"})
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "propose", "arguments": {"record": record}}}
        code, out, err = self.run_main(self.args(), frame(INIT, call))
        self.assertEqual((code, err), (0, ""))
        files = list((self.home / "inbox").iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].suffix, ".json")
        self.assertEqual(files[0].read_bytes(), record.encode())
        self.assertIn("stored: " + files[0].stem, json.dumps(self.replies(out)[1]["result"]))
        lines = (self.tmp / "rec.jsonl").read_bytes().splitlines()  # BRAINRECORD1: one line per call
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual((rec["seq"], rec["tool"], rec["outcome"], rec["target"]), (1, "propose", "ok", ""))
        self.assertNotIn("why", lines[0].decode())  # the record never holds the proposal text

    def test_unopenable_record_still_serves_and_counts_the_failure(self):
        (self.tmp / "recdir").mkdir()  # a folder: passes the argv gate, opening it fails
        hooks = []

        def run(reader, writer, tools, hook):
            hooks.append(hook)
            return brain_tools.serve(reader, writer, tools, hook)

        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "note.md"}}}
        code, out, err = self.run_main(self.args(record=str(self.tmp / "recdir")), frame(INIT, call), serve=run)
        _, plain, _ = self.run_main(self.args(), frame(INIT, call))
        self.assertEqual((code, err, out), (0, "", plain))
        self.assertEqual((hooks[0].failures, hooks[0].lines), (1, 0))
        self.assertEqual(list((self.tmp / "recdir").iterdir()), [])

    def test_read_file_uses_the_real_root(self):
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "note.md"}}}
        code, out, _ = self.run_main(self.args(), frame(INIT, call))
        self.assertEqual(code, 0)
        self.assertIn("hello", json.dumps(self.replies(out)[1]["result"]))


class SourceTests(unittest.TestCase):
    def test_no_network_import_no_write_mode_no_forbidden_names(self):
        text = SOURCE.read_text(encoding="utf-8")
        for word in ("talk_home", "brain_fs", "brain_session", "environ", "getenv"):
            self.assertNotIn(word, text)
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
                for name in names:
                    self.assertNotIn(name.split(".")[0], {"socket", "http", "urllib", "ssl", "requests",
                                                          "asyncio", "subprocess", "ftplib", "smtplib"})
            if isinstance(node, ast.Call):
                fn = node.func
                self.assertNotIn(fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", ""), {"open", "write_text",
                                 "write_bytes", "mkdir", "unlink", "remove", "rename", "replace"})


if __name__ == "__main__":
    unittest.main()
