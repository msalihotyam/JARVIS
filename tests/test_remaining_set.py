"""REMAININGCLI1: scripts/remaining_set.py replaces or shows the Kalanlar list (K12)."""

import ast
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis.face import remaining
from tests.adversarial import deep_json, each, narrow_stdout

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "remaining_set.py"
sys.path.insert(0, str(ROOT / "scripts"))
import remaining_set  # noqa: E402

NOW = 1_780_000_000


def row(**over):
    base = {"part": "Beyin", "work": "Kalanlar dosyası", "status": "sürüyor", "tone": "normal"}
    base.update(over)
    return base


def tree(root):
    """Every file under root with its bytes."""
    return {str(p): p.read_bytes() for p in Path(root).rglob("*") if p.is_file()}


class _Dir(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name).resolve()  # TEMP may be an 8.3 short name
        self.root = self.tmp / "jarvis"
        self.state = self.root / "talk" / "state"
        self.state.mkdir(parents=True)
        self.target = self.state / "remaining.json"

    def put(self, data, name="in.json"):
        path = self.tmp / name
        path.write_bytes(data if type(data) is bytes else json.dumps(data, ensure_ascii=False).encode("utf-8"))
        return str(path)

    def run_main(self, *args, stdin=None):
        with narrow_stdout() as out:
            code = remaining_set.main(["--root", str(self.root), *args], stdin=stdin, now=NOW)
            out.flush()
            return code, out.buffer.getvalue().decode("cp1252")


class WriteTests(_Dir):
    def test_writes_document_with_version_and_time(self):
        rows = [row(), row(part="Yüz", work="kart", status="bekliyor", tone="needs_you")]
        code, out = self.run_main("--in", self.put({"title": "Kalanlar", "rows": rows}))
        self.assertEqual(code, 0)
        doc = json.loads(self.target.read_text("utf-8"))
        self.assertEqual(doc["v"], 1)
        self.assertEqual(doc["updated"], NOW)
        self.assertEqual(doc["title"], "Kalanlar")
        self.assertEqual(doc["rows"], rows)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertNotIn("Kalanlar dosyas", out)  # no row text on a write
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["remaining.json", "remaining.json.lock"])  # no tmp left

    def test_stdin_dash(self):
        data = json.dumps({"title": "T", "rows": [row(tone="later")]}).encode("utf-8")
        code, _ = self.run_main("--in", "-", stdin=io.BytesIO(data))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.target.read_bytes())["rows"], [row(tone="later")])

    def test_round_trip_through_reader(self):
        rows = [row(), row(part="Ses  motoru", work="ı ğ ş", status="", tone="later")]
        doc = {"v": 1, "title": "Kalanlar", "updated": NOW, "rows": rows}
        self.assertEqual(self.run_main("--in", self.put({"title": "Kalanlar", "rows": rows}))[0], 0)
        got = remaining.read(str(self.state), NOW)
        self.assertEqual(got.problem, "")
        self.assertEqual(got.view["rows"], remaining.to_view(doc, NOW)["rows"])
        self.assertEqual(got.view["title"], "Kalanlar")

    def test_writer_refusal_exits_one(self):
        code, out = self.run_main("--in", self.put({"title": "", "rows": [row()]}))
        self.assertEqual(code, 1)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertFalse(self.target.exists())


class RefuseTests(_Dir):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.run_main("--in", self.put({"title": "Eski", "rows": [row()]}))[0], 0)
        self.before = tree(self.tmp)

    def check(self, data):
        path = self.put(data, "bad.json")
        before = tree(self.tmp)
        code, out = self.run_main("--in", path)
        self.assertEqual(code, 1)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertTrue(out.startswith("refused: "))
        self.assertEqual(tree(self.tmp), before)

    def test_input_matrix(self):
        cases = (
            {"title": "T", "rows": [row()], "extra": 1},  # extra top key
            {"title": "T", "rows": [dict(row(), extra="x")]},  # extra row key
            {"title": "T", "rows": [{"part": "a", "work": "b", "status": "c"}]},  # missing row key
            {"title": "T", "rows": [row(tone="loud")]},  # wrong tone
            {"title": "T", "rows": [row(work=1)]},  # non-str field
            {"title": "T"},  # missing rows
            {"title": 5, "rows": []},  # non-str title
            {"title": "T", "rows": {}},  # rows not a list
            [{"title": "T", "rows": []}],  # a list instead of an object
            b"{not json",  # invalid JSON
            b'{"title": "\xff", "rows": []}',  # invalid UTF-8
            b'{"title": "a", "title": "b", "rows": []}',  # duplicate top keys
            b'{"title": "a", "rows": [{"part": "a", "part": "b", "work": "", "status": "", "tone": "normal"}]}',
            b'{"title": NaN, "rows": []}',  # NaN literal
            deep_json().encode("ascii"),  # deep nesting
            ('{"title": "T", "rows": [' + deep_json(3000) + "]}").encode("ascii"),  # deep nesting inside rows
            b"",  # empty input
        )
        each(self, cases, self.check)

    def test_work_text_past_cap_from_stdin(self):
        data = json.dumps({"title": "T", "rows": [row(work="A" * 1_000_000)]}).encode("utf-8")  # in memory only
        code, _ = self.run_main("--in", "-", stdin=io.BytesIO(data))
        self.assertEqual(code, 1)
        self.assertEqual(tree(self.tmp), self.before)

    def test_sparse_file_past_cap(self):
        path = self.tmp / "big.json"
        path.write_bytes(b"")
        os.truncate(path, 1024 * 1024)  # sparse: no real 1 MB written
        before = tree(self.tmp)
        code, out = self.run_main("--in", str(path))
        self.assertEqual((code, out.strip()), (1, "refused: too_large"))
        self.assertEqual(tree(self.tmp), before)

    def test_missing_input_file(self):
        code, _ = self.run_main("--in", str(self.tmp / "nope.json"))
        self.assertEqual(code, 1)
        self.assertEqual(tree(self.tmp), self.before)


class RootTests(_Dir):
    def check(self, root):
        with narrow_stdout():
            code = remaining_set.main(["--root", root, "--in", self.put({"title": "T", "rows": [row()]})], now=NOW)
        self.assertEqual(code, 1)
        self.assertFalse(self.target.exists())

    def test_bad_roots(self):
        a_file = self.tmp / "file.txt"
        a_file.write_bytes(b"x")
        bare = self.tmp / "bare"
        (bare / "talk").mkdir(parents=True)
        each(self, (str(a_file), str(self.tmp / "missing"), str(bare), str(self.tmp), "a\x00b"), self.check)

    def test_usage_errors(self):
        with narrow_stdout(), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(remaining_set.main([], now=NOW), 1)
            self.assertEqual(remaining_set.main(["--root", str(self.root)], now=NOW), 1)
            self.assertEqual(remaining_set.main(["--root", str(self.root), "--show", "--in", "x"], now=NOW), 1)


class ShowTests(_Dir):
    def test_missing_file(self):
        code, out = self.run_main("--show")
        self.assertEqual((code, out.splitlines()), (0, ["liste yok"]))

    def test_lines(self):
        rows = [row(), row(part="Yüz", work="ı kartı", status="bekliyor", tone="needs_you")]
        self.run_main("--in", self.put({"title": "T", "rows": rows}))
        code, out = self.run_main("--show")  # cp1252 stdout: "ı" becomes "?" instead of raising
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["Beyin · sürüyor · Kalanlar dosyas?", "Yüz · bekliyor · ? kart?"])

    def test_malformed_file(self):
        self.target.write_bytes(b"[]")
        code, out = self.run_main("--show")
        self.assertEqual((code, out.strip()), (1, "refused: malformed"))


class StaticTests(unittest.TestCase):
    def test_imports(self):
        source = SCRIPT.read_text("utf-8")
        names = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module)
                names.update(f"{node.module}.{alias.name}" for alias in node.names)
        banned = ("socket", "ssl", "urllib", "http", "requests", "subprocess", "asyncio", "ftplib", "smtplib")
        self.assertFalse({n for n in names if n.split(".")[0] in banned})
        self.assertEqual({n for n in names if n.startswith("jarvis.face.")}, {"jarvis.face.remaining"})
        self.assertNotIn("project_folders", source)
        self.assertNotIn("def heartbeat", source)


class LockTests(_Dir):
    """REMAININGADD1FIX2 F1: the CLI and the face's add/remove share one file lock, so no row is lost."""

    def cli(self, doc):
        import subprocess
        return subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), "--in", self.put(doc, "cli.json")],
                              capture_output=True, timeout=60, cwd=str(ROOT))

    def test_two_processes_never_lose_a_row(self):
        from jarvis import talk_remaining
        from jarvis.face import proposals
        theirs, real, seen = {"title": "Kalanlar", "rows": [row(work="cli")]}, talk_remaining.write, []

        def write(*args):
            if not seen:  # a second process writes while the service is inside its read-modify-write
                seen.append(self.cli(theirs))
            return real(*args)
        with mock.patch.object(talk_remaining, "write", write):
            self.assertEqual("written", proposals.add(str(self.state), "servis", NOW))
        done, rows = seen[0], json.loads(self.target.read_bytes())["rows"]
        self.assertIn(proposals.row_for("servis"), rows)
        # never a silent overwrite: either the CLI's row is in the file or the CLI said busy and exited 1
        self.assertEqual((1, True), (done.returncode, b"refused: busy" in done.stdout), done.stdout)
        self.assertNotIn(row(work="cli"), rows)
        again = self.cli(theirs)
        self.assertEqual(0, again.returncode, again.stdout)
        self.assertEqual([row(work="cli")], json.loads(self.target.read_bytes())["rows"])

    def test_a_held_lock_is_exit_1_and_nothing_written(self):
        from jarvis import talk_remaining as tr
        fd = os.open(self.state / tr.LOCK_NAME, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
        tr._os_lock(fd)
        try:
            with mock.patch.object(tr, "time", mock.Mock(sleep=lambda s: None)):
                code, out = self.run_main("--in", self.put({"title": "T", "rows": [row()]}))
        finally:
            tr._os_lock(fd, unlock=True)
            os.close(fd)
        self.assertEqual((1, "refused: busy"), (code, out.strip()))
        self.assertFalse(self.target.exists())


if __name__ == "__main__":
    unittest.main()
