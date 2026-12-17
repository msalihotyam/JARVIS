"""BRAINTOOLSRV1B: ``python -m jarvis.brain_serve`` argv gate and in-process stdio runs."""

import ast
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_record, brain_serve, brain_tools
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

    def test_an_existing_record_is_refused(self):
        stale = brain_record.START + b"\n" + brain_record.end_line(0, 0)  # an earlier session's whole record
        for name, data in (("stale.jsonl", stale), ("empty.jsonl", b"")):
            path = self.tmp / name
            path.write_bytes(data)
            with self.subTest(name=name):
                self.refused(self.args(record=str(path)))
                self.assertEqual(path.read_bytes(), data)
        (self.tmp / "recdir").mkdir()
        self.refused(self.args(record=str(self.tmp / "recdir")))
        self.assertEqual(list((self.tmp / "recdir").iterdir()), [])

    def test_hostile_path_parts_never_serve(self):
        def check(part):
            for flag in ("root", "home"):
                self.refused(self.args(**{flag: part if type(part) is str and part else "x"}))
        each(self, HOSTILE_PATH_PARTS, check)

    def test_the_view_pair_is_whole_or_absent(self):  # BRAINVIEWSRV1: --turn/--att-root, both or neither
        self.assertTrue(brain_serve.USAGE.endswith("[--turn <file> --att-root <dir>]"))
        att = self.tmp / "att"
        att.mkdir()
        turn, full = str(self.tmp / "turn.json"), self.args()
        for argv in (full + ["--turn", turn, "--record", self.record], full + ["--att-root", str(att), "--extra", turn],
                     full + ["--turn", turn, "--turn", turn], full + ["--att-root", str(att), "--att-root", str(att)],
                     full +["--turn", turn, "--att-root", str(att), "--turn", turn]):
            with self.subTest(argv=argv[-4:]):
                self.refused(argv)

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
        self.assertEqual(len(replies[1]["result"]["tools"]), 7)  # WEB1: web_search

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
        lines = (self.tmp / "rec.jsonl").read_bytes().splitlines()  # BRAINRECORD1: start, one line per call, end
        self.assertEqual((len(lines), lines[0], lines[2] + b"\n"), (3, brain_record.START, brain_record.end_line(1, 0)))
        rec = json.loads(lines[1])
        self.assertEqual((rec["seq"], rec["tool"], rec["outcome"], rec["target"]), (1, "propose", "ok", ""))
        self.assertNotIn("why", lines[1].decode())  # the record never holds the proposal text

    def test_a_zero_call_session_leaves_a_whole_record(self):
        code, out, err = self.run_main(self.args(), frame(INIT))
        self.assertEqual((code, err), (0, ""))
        records = brain_record.read(self.record)
        self.assertEqual((type(records), len(records), records.skipped), (brain_record.Records, 0, 0))
        self.assertEqual(brain_record.judge_builtin(None, {"c": "a"}, {"c": "a"}, records),
                         brain_record.Judgement("safe", "fallback"))

    def test_unopenable_record_still_serves_and_counts_the_failure(self):
        hooks = []

        def run(reader, writer, tools, hook):
            hooks.append(hook)
            return brain_tools.serve(reader, writer, tools, hook)

        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "note.md"}}}
        # a new path passes the argv gate; every open of it fails (read-only disk, no permission)
        with mock.patch.object(brain_record, "open", create=True, side_effect=PermissionError(13, "ro")):
            code, out, err = self.run_main(self.args(), frame(INIT, call), serve=run)
        self.assertEqual((hooks[0].failures, hooks[0].lines), (3, 0))  # the start, the call, the end
        self.assertFalse(Path(self.record).exists())
        _, plain, _ = self.run_main(self.args(), frame(INIT, call))
        self.assertEqual((code, err, out), (0, "", plain))

    def test_a_counted_call_that_missed_the_hook_never_seals_the_record(self):
        # BRAINRECORD1FIX4 F1: a call counted, then failed before the hook, must not read as zero calls
        def counted_then(error):
            def fake(session, rid, params):
                session._calls[params["name"]] += 1
                raise error
            return fake

        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "note.md"}}}
        for error in (RuntimeError("boom"), KeyboardInterrupt(), SystemExit(3)):
            with self.subTest(error=type(error).__name__):
                Path(self.record).unlink(missing_ok=True)
                with mock.patch.object(brain_tools.Session, "_call", autospec=True, side_effect=counted_then(error)):
                    if isinstance(error, Exception):  # swallowed by the server: it still ends normally
                        self.assertEqual(self.run_main(self.args(), frame(INIT, call))[0], 0)
                    else:  # an interrupt escapes main
                        self.assertRaises(type(error), self.run_main, self.args(), frame(INIT, call))
                self.assertEqual(brain_record.read(self.record), brain_record.Refused("no_end"))
                self.assertEqual(brain_record.judge_builtin(None, {"c": "a"}, {"c": "a"}, brain_record.read(self.record)),
                                 brain_record.Judgement("unknown", "fallback"))

    def test_a_failed_or_interrupted_serve_never_seals_the_record(self):
        def make(after):
            def run(reader, writer, tools, hook):
                hook("read_file", "ok", "", "note.md")  # one line reached the record
                return after()
            return run

        def raise_(error):
            def after():
                raise error
            return after

        for name, after, code in (("oserror", raise_(OSError(32, "pipe")), 2), ("no_session", lambda: None, 2),
                                  ("interrupt", raise_(KeyboardInterrupt()), None)):
            with self.subTest(name=name):
                Path(self.record).unlink(missing_ok=True)
                if code is None:
                    self.assertRaises(KeyboardInterrupt, self.run_main, self.args(), frame(INIT), make(after))
                else:
                    self.assertEqual(self.run_main(self.args(), frame(INIT), make(after))[:3:2],
                                     (code, "brain_serve: internal error\n"))
                lines = Path(self.record).read_bytes().splitlines()
                self.assertEqual((len(lines), lines[0]), (2, brain_record.START))  # start + the call, no end
                self.assertEqual(brain_record.read(self.record), brain_record.Refused("no_end"))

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


class OutRootTests(Case):
    """BRAINOUT1: --out-root is optional, once, and never the repo, data, ~\\.jarvis, --root or --home."""

    WRITE = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "write_output", "arguments": {"name": "özet.md", "kind": ".md", "text": "SECRET\r\nB"}}}

    def test_forbidden_or_malformed_out_roots_are_dropped_and_writes_answer_no_output_root(self):
        # BRAINOUTCHIP1RFIX3: a refused --out-root no longer stops the server; the ask goes on without it
        repo = Path(brain_serve.__file__).resolve().parents[1]
        before = (repo / "jarvis" / "out").exists()
        recs = self.tmp / "recs"
        recs.mkdir()
        for i, out in enumerate((
                str(repo), str(repo / "data"), str(repo / "jarvis" / "out"), str(Path.home() / ".jarvis"),
                str(Path.home() / ".jarvis" / "out"), str(self.root), str(self.root / "out"), str(self.home),
                str(self.home / "o"), str(self.tmp), "out", "", "\\\\host\\share\\o", str(self.tmp / ".." / "o"),
                # BRAINOUT1FIX F3: the repo's protected names (CLAUDE.md "Korunan yollar") anywhere in it
                str(self.tmp / "data" / "out"), str(self.tmp / "DATA."), str(self.tmp / ".env"),
                str(self.tmp / ".env.local" / "o"), str(self.tmp / "k" / "a.key"), str(self.tmp / "a.pem"),
                str(self.tmp / "a.db"), str(self.tmp / ".git" / "o"))):
            with self.subTest(out=out):
                record = str(recs / ("r%d.jsonl" % i))
                code, stdout, err = self.run_main(self.args(record=record) + ["--out-root", out],
                                                  frame(INIT, self.WRITE))
                self.assertEqual((code, err.count("\n")), (0, 1))
                self.assertTrue(err.startswith("brain_serve: --out-root dropped"))
                replies = [json.loads(line) for line in stdout.splitlines()]
                self.assertEqual([r["id"] for r in replies], [1, 2])  # the turn still answers
                self.assertTrue(replies[1]["result"]["isError"])
                self.assertEqual([(r["outcome"], r["reason"]) for r in brain_record.read(record)],
                                 [("refused", "no_output_root")])
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["brain", "recs", "svc"])  # nothing made
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["note.md"])
        self.assertFalse((self.home / "o").exists())
        self.assertEqual((repo / "jarvis" / "out").exists(), before)

    def test_repeated_or_unpaired_out_root_is_usage(self):
        out = str(self.tmp / "out")
        for argv in (self.args() + ["--out-root", out, "--out-root", out],
                     self.args() + ["--out-root", out, "--turn", str(self.tmp / "t.json")],
                     self.args()[:4] + ["--out-root", out]):
            with self.subTest(argv=argv[-4:]):
                self.refused(argv)

    def test_write_lands_in_the_out_root_and_the_record_keeps_only_the_name(self):
        att = self.tmp / "att"
        att.mkdir()
        out = self.tmp / "out"  # made on the first write, not at start
        argv = ["--out-root", str(out)] + self.args() + ["--turn", str(self.tmp / "t.json"), "--att-root", str(att)]
        code, stdout, err = self.run_main(argv, frame(INIT, self.WRITE))
        self.assertEqual((code, err), (0, ""))
        reply = json.loads(stdout.splitlines()[1])
        self.assertEqual(reply["result"]["content"][0]["text"], "written: özet.md")
        self.assertEqual((out / "özet.md").read_bytes(), "SECRET\r\nB".encode("utf-8"))
        records = brain_record.read(self.record)
        self.assertEqual([(r["tool"], r["outcome"], r["target"]) for r in records], [("write_output", "ok", "özet.md")])
        self.assertNotIn("SECRET", Path(self.record).read_text(encoding="utf-8"))

    def test_without_out_root_every_write_is_no_output_root(self):
        code, stdout, err = self.run_main(self.args(), frame(INIT, self.WRITE))
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(json.loads(stdout.splitlines()[1])["result"]["isError"])
        records = brain_record.read(self.record)
        self.assertEqual([(r["outcome"], r["reason"]) for r in records], [("refused", "no_output_root")])
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["brain", "rec.jsonl", "svc"])


if __name__ == "__main__":
    unittest.main()
