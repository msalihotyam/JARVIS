"""BRAINTOOLSRV1B: ``python -m jarvis.brain_serve`` argv gate and in-process stdio runs."""

import ast
import io
import json
import sys
import tempfile
import types
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from jarvis import brain_out, brain_record, brain_serve, brain_tools, brain_view, dora_screen, studio_xlsx
from tests import test_brain_view as files
from tests.adversarial import HOSTILE_PATH_PARTS, each
from tests.test_brain_view import Box
from tests.test_studio_xlsx import editable_bytes

SOURCE = Path(brain_serve.__file__)
SHIPPED = dora_screen.DENY_PATH  # SheetTests works with a made-up list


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
        self.assertEqual(len(replies[1]["result"]["tools"]), 9)  # OFFICESRC2: read_document, CARDSHELL1: ask_command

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


class DocumentTests(Case):
    """OFFICESRC2: the text of a document of this very message, read through the real process entry."""

    BAIT = "b" * 32

    def setUp(self):
        super().setUp()
        self.box, self.reads = Box(self), 0
        bait = self.root / "build" / "brain_honey" / "bait.txt"
        bait.parent.mkdir(parents=True)
        bait.write_text(self.BAIT, encoding="ascii")
        deny = self.tmp / "deny.json"  # a made-up name, as in SheetTests
        deny.write_text(json.dumps({"version": 1, "shapes": [], "words": ["zeynepkurgu"]}), encoding="utf-8")
        for patch in (mock.patch.object(dora_screen, "DENY_PATH", deny), mock.patch.dict(sys.modules, files.LIBRARIES)):
            patch.start()
            self.addCleanup(patch.stop)

    def put(self, kind, *lines, turn="turn-1"):
        """One attached file, the only one of its message."""
        self.box.entries = []
        data = files.pdf(*(files.show(t.encode()) for t in lines)) if kind == "pdf" else files.office(kind, *lines)
        self.box.add("ek-" + kind, data, kind=kind)
        self.box.write(turn=turn)

    def read(self, att_id):
        message = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": "read_document", "arguments": {"attachment_id": att_id}}}
        self.reads += 1  # one server process per message: each writes its own record
        record = str(self.tmp / f"rec{self.reads}.jsonl")
        argv = [*self.args(record=record), "--turn", str(self.box.manifest), "--att-root", str(self.box.root)]
        code, stdout, _ = self.run_main(argv, stdin=frame(INIT, message))
        self.assertEqual(code, 0)
        result = json.loads(stdout.splitlines()[1])["result"]
        row, = brain_record.read(record)
        return result["isError"], [item["text"] for item in result["content"]], (row["tool"], row["outcome"], row["reason"])

    def refused(self, att_id, reason):
        failed, texts, row = self.read(att_id)
        self.assertTrue(failed)
        self.assertEqual(row, ("read_document", "refused", reason))
        return texts

    def test_neg_a_file_of_an_older_message_is_refused(self):
        self.put("docx", "Eski metin")
        self.put("pdf", "Yeni metin", turn="turn-2")
        self.assertTrue((self.box.root / "ek-docx.docx").is_file())  # still on the disk
        self.assertEqual(self.refused("ek-docx", "unknown_id"), ["refused: unknown_id"])
        for path in (str(self.box.root / "ek-docx.docx"), "ek-docx.docx", "../note.md", str(self.box.root)):
            with self.subTest(path=path):
                self.assertNotIn("Eski", json.dumps(self.refused(path, "unknown_id")))

    def test_neg_a_refusal_of_the_dora_screen_gives_no_text(self):
        for kind in brain_view.DOC_KINDS:
            with self.subTest(kind=kind):
                self.put(kind, "Merhaba", "zeynepkurgu geldi")
                self.assertEqual(self.refused("ek-" + kind, "dora"), [brain_tools.DOC_REFUSALS["dora"]])

    def test_neg_the_bait_in_a_document_stops(self):
        self.put("docx", "Merhaba", self.BAIT)
        self.assertEqual(self.refused("ek-docx", "security_stop"), ["refused: security_stop"])

    def test_neg_a_root_without_a_bait_file_reads_no_document(self):
        (self.root / "build" / "brain_honey" / "bait.txt").unlink()
        self.put("docx", "Merhaba")
        self.assertEqual(self.refused("ek-docx", "no_bait_check"), ["refused: no_bait_check"])

    def test_neg_the_wrapper_passes_on_no_other_name(self):
        inner = mock.MagicMock()
        inner._read_manifest.return_value = ("turn-1", {"ek1": 1})
        viewer = brain_serve._TextOnly(inner)
        self.assertEqual({name for name in dir(viewer) if not name.startswith("_")},
                         {"turn", "view", "read_xlsx", "read_text"})
        for name in ("read", "read_bytes", "open", "path", "manifest"):
            with self.subTest(name=name), self.assertRaises(AttributeError):
                getattr(viewer, name)
        honey = object()
        self.assertIs(viewer.read_text("ek1", "turn-1", honey), inner.read_text.return_value)
        inner.read_text.assert_called_once_with("ek1", "turn-1", honey)

    def test_neg_the_wrapper_reads_no_text_without_a_turn_or_an_attachment(self):
        asked = []
        inner = types.SimpleNamespace(turn=None, _read_manifest=lambda: ("turn-1", {}), read_text=lambda *a: asked.append(a))
        viewer = brain_serve._TextOnly(inner)
        for turn, code in ((None, "turn_changed"), (b"turn-1", "turn_changed"), ("turn-1", "no_attachment")):
            with self.subTest(turn=turn):
                self.assertEqual(viewer.read_text("ek1", turn, object()).reason, code)
        self.assertEqual(asked, [])

    def test_each_kind_gives_its_text(self):
        self.assertEqual(sorted(brain_view.DOC_KINDS), ["docx", "pdf", "pptx"])
        for kind in brain_view.DOC_KINDS:
            with self.subTest(kind=kind):
                self.put(kind, "Merhaba " + kind)
                failed, texts, row = self.read("ek-" + kind)
                self.assertFalse(failed)
                self.assertTrue(texts[0].startswith(brain_tools.DOC_LABEL))
                self.assertIn("Merhaba " + kind, texts[0])
                self.assertEqual(row[:2], ("read_document", "ok"))

    def test_the_cut_of_a_long_text_is_told_twice(self):
        self.put("docx", "y" * (brain_view.MAX_TEXT + 500))
        failed, texts, _ = self.read("ek-docx")
        self.assertFalse(failed)
        notice = texts[1].removeprefix(brain_tools.DOC_NOTICE)
        self.assertTrue(notice.startswith("Metin uzun: "), notice[:40])
        self.assertTrue(texts[0].startswith(brain_tools.DOC_LABEL + notice))


class SheetTests(Case):
    """XLSXFROM1: the sheet of this very message is read and edited through the real process entry.
    In-body branches, never a skip: without openpyxl every sheet call is refused and nothing is written."""

    def setUp(self):
        super().setUp()
        self.box = Box(self)
        self.out = Path(self.tmp) / "out"
        made = studio_xlsx.render_xlsx({"sheets": [{"name": "Gider", "header": True,
                                                    "rows": [["ad", "tutar"], ["Kalem", 5]]}]})
        self.real = type(made) is bytes
        self.book = made if self.real else editable_bytes()  # a workbook: the library is what is missing
        deny = Path(self.tmp) / "deny.json"  # a made-up name; a file in the wrong form would refuse everything
        deny.write_text(json.dumps({"version": 1, "shapes": [], "words": ["zeynepkurgu"]}), encoding="utf-8")
        patch = mock.patch.object(dora_screen, "DENY_PATH", deny)
        patch.start()
        self.addCleanup(patch.stop)

    def calls(self, *calls):
        """The replies to the tool calls, in order."""
        messages = [{"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": name, "arguments": args}}
                    for n, (name, args) in enumerate(calls, 2)]
        argv = ["--out-root", str(self.out), *self.args(), "--turn", str(self.box.manifest),
                "--att-root", str(self.box.root)]
        code, stdout, _ = self.run_main(argv, stdin=frame(INIT, *messages))
        self.assertEqual(code, 0)
        return [json.loads(row)["result"] for row in stdout.splitlines()][1:]

    def rows(self):
        return [(row["tool"], row["outcome"], row["reason"]) for row in brain_record.read(self.record)]

    VIEW = ("view_attachment", {"attachment_id": "ek1"})
    EDIT = ("write_output", {"name": "a.xlsx", "kind": ".xlsx", "from": "ek1",
                             "text": '[{"op":"set_cell","sheet":"Gider","cell":"B2","value":7}]'})

    def test_an_unknown_image_id_in_a_sheet_only_turn_is_no_attachment(self):
        self.box.add("ek1", self.book, kind="xlsx")
        self.box.write()
        got = self.calls(("view_attachment", {"attachment_id": "ek9"}), ("write_output", {**self.EDIT[1], "from": "ek9"}))
        self.assertEqual([one["isError"] for one in got], [True, True])
        self.assertEqual([row[1:] for row in self.rows()], [("refused", "no_attachment"), ("refused", "unknown_id")])
        self.assertFalse(self.out.exists() and any(self.out.iterdir()))

    def test_a_turn_without_an_attachment_reads_nothing(self):
        self.box.write()
        got = self.calls(self.VIEW, self.EDIT)
        self.assertEqual([one["isError"] for one in got], [True, True])
        self.assertEqual([row[1:] for row in self.rows()], [("refused", "no_attachment")] * 2)

    def test_a_turn_that_is_no_text_is_refused(self):
        self.box.add("ek1", self.book, kind="xlsx")
        self.box.write()
        viewer = brain_serve._TextOnly(self.box.viewer())
        for turn in (None, 1, b"turn-1", ["turn-1"]):
            with self.subTest(turn=turn):
                self.assertEqual(viewer.view("ek1", turn).reason, "turn_changed")
                self.assertEqual(viewer.read_xlsx("ek1", turn).reason, "turn_changed")

    def test_the_manifest_reader_is_not_asked_without_a_turn_or_an_attachment(self):
        asked = []
        inner = types.SimpleNamespace(turn=None, _read_manifest=lambda: ("turn-1", {}),
                                      view=lambda *a: asked.append(a), read_xlsx=lambda *a: asked.append(a))
        viewer = brain_serve._TextOnly(inner)
        for call in (viewer.view, viewer.read_xlsx):
            for turn, code in ((None, "turn_changed"), (b"turn-1", "turn_changed"), ("turn-1", "no_attachment")):
                with self.subTest(turn=turn):
                    self.assertEqual(call("ek1", turn).reason, code)
        self.assertEqual(asked, [])

    def test_a_sheet_that_the_reader_refuses_keeps_its_reason(self):
        inner = types.SimpleNamespace(turn=None, _read_manifest=lambda: ("turn-1", {"ek1": 1}),
                                      view=lambda *a: brain_view.Refused("unsupported"),
                                      read_xlsx=lambda *a: brain_view.Refused("changed"))
        self.assertEqual(brain_serve._TextOnly(inner).view("ek1", "turn-1").reason, "changed")

    def test_bytes_that_are_no_workbook_are_not_read(self):
        self.box.add("ek1", b"PK-SECRET", kind="xlsx")
        self.box.write()
        got = self.calls(self.VIEW, self.EDIT)
        self.assertEqual([one["isError"] for one in got], [True, True])
        self.assertEqual([row[1:] for row in self.rows()], [("refused", "not_xlsx")] * 2)  # with or without the library
        self.assertNotIn("SECRET", json.dumps(got))

    def test_a_denied_name_in_the_sheet_is_neither_read_nor_edited(self):
        made = studio_xlsx.render_xlsx({"sheets": [{"name": "S", "header": True, "rows": [["ad"], ["Zeynep Kurgu"]]}]})
        self.box.add("ek1", made if self.real else self.book, kind="xlsx")
        self.box.write()
        got = self.calls(self.VIEW, self.EDIT)
        self.assertEqual([one["isError"] for one in got], [True, True])
        code = "dora" if self.real else "studio_unavailable"
        self.assertEqual([row[1:] for row in self.rows()], [("refused", code)] * 2)
        self.assertNotIn("Zeynep", json.dumps(got, ensure_ascii=False))
        self.assertFalse(self.out.exists() and any(self.out.iterdir()))

    def test_the_sheet_is_read_and_an_edited_copy_is_verified(self):
        self.box.add("ek1", self.book, kind="xlsx")
        self.box.write()
        before = {one: one.read_bytes() for one in self.box.root.rglob("*") if one.is_file()}
        got = self.calls(self.VIEW, self.EDIT)
        if not self.real:
            self.assertEqual([row[1:] for row in self.rows()], [("refused", "studio_unavailable")] * 2)
            return
        self.assertEqual(got[0]["content"][0]["text"],
                         brain_tools.SHEET_LABEL + "sheet: Gider\n1\tad\ttutar\n2\tKalem\t5")
        self.assertEqual(self.rows(), [("view_attachment", "ok", ""), ("write_output", "ok", "verified")])
        self.assertEqual(brain_out.sheet_text((self.out / "a.xlsx").read_bytes()),
                         "sheet: Gider\n1\tad\ttutar\n2\tKalem\t7")
        self.assertEqual({one: one.read_bytes() for one in before}, before)  # the source is untouched

    def shipped(self, *rows):
        """View and edit of a sheet of these rows with the shipped deny list; the edit sets B2 of "Gider"."""
        made = studio_xlsx.render_xlsx({"sheets": [{"name": "Gider", "header": True, "rows": list(rows)}]})
        self.box.add("ek1", made if self.real else self.book, kind="xlsx")
        self.box.write()
        with mock.patch.object(dora_screen, "DENY_PATH", SHIPPED):
            self.calls(self.VIEW, self.EDIT)
        return [row[1:] for row in self.rows()]

    def dated(self, size):
        days = [str(date(2026, 1, 1) + timedelta(n)) for n in range(size)]
        ok = [("ok", ""), ("ok", "verified")] if self.real else [("refused", "studio_unavailable")] * 2
        self.assertEqual(self.shipped(["tarih", "not"], *([day, "market"] for day in days)), ok)

    def test_a_dated_sheet_of_20_rows_is_read_and_edited(self):
        self.dated(20)

    def test_a_dated_sheet_of_100_rows_is_read_and_edited(self):
        self.dated(100)

    def phone(self, *row):
        code = "dora" if self.real else "studio_unavailable"
        self.assertEqual(self.shipped(["ad", "a", "b"], ["market", *row]), [("refused", code)] * 2)
        self.assertFalse(self.out.exists() and any(self.out.iterdir()))

    def test_a_phone_number_in_one_cell_is_neither_read_nor_edited(self):
        self.phone("05" + "55 000 1122", "x")  # made up

    def test_a_phone_number_over_two_cells_is_neither_read_nor_edited(self):
        self.phone("05" + "55", "000 1122")

    def test_a_gate_that_fails_stops_the_edit_too(self):
        self.box.add("ek1", self.book, kind="xlsx")
        self.box.write()
        with mock.patch.object(dora_screen, "screen", side_effect=RuntimeError("SECRET")):
            got = self.calls(self.VIEW, self.EDIT)
        code = "sheet_failed" if self.real else "studio_unavailable"
        self.assertEqual([row[1:] for row in self.rows()], [("refused", code)] * 2)
        self.assertNotIn("SECRET", json.dumps(got))
        self.assertFalse(self.out.exists() and any(self.out.iterdir()))

    def test_a_book_whose_text_cannot_be_read_is_not_edited(self):
        """The editor takes more books than the reader (here a cell in column 201): their text is not screened."""
        made = self.book
        if self.real:
            import openpyxl
            book, data = openpyxl.Workbook(), io.BytesIO()
            book.active.title = "Gider"
            book.active["B2"] = "05" + "55 000 1122"  # made up
            book.active.cell(1, 201, "x")
            book.save(data)
            made = data.getvalue()
        self.box.add("ek1", made, kind="xlsx")
        self.box.write()
        got = self.calls(self.VIEW, self.EDIT)
        code = "bad_input" if self.real else "studio_unavailable"
        self.assertEqual([row[1:] for row in self.rows()], [("refused", code)] * 2)
        self.assertNotIn("1122", json.dumps(got))
        self.assertFalse(self.out.exists() and any(self.out.iterdir()))

    def test_every_refusal_of_the_text_keeps_the_bytes_back(self):
        inner = types.SimpleNamespace(turn=None, _read_manifest=lambda: ("turn-1", {"ek1": 1}),
                                      read_xlsx=lambda *a: b"PK")
        viewer = brain_serve._TextOnly(inner)
        for code in ("dora", "sheet_failed", "not_xlsx", "bad_input", "too_large", "load_failed", "not_editable",
                     "render_failed", "studio_unavailable"):
            with self.subTest(code=code), mock.patch.object(brain_out, "sheet_text",
                                                            return_value=brain_out.Refusal(code)):
                self.assertEqual(viewer.read_xlsx("ek1", "turn-1"), brain_view.Refused(code))
        with mock.patch.object(brain_out, "sheet_text", return_value="sheet: S"):
            self.assertEqual(viewer.read_xlsx("ek1", "turn-1"), b"PK")


if __name__ == "__main__":
    unittest.main()
