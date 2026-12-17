"""SEARCHROOT1: a search whose path the file layer refuses never records "ok" (K81).

The real Session over real_tools on a temp root, with a recording hook; no model, no network.
"""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from jarvis import brain_record
from jarvis import brain_tools as bt
from tests.adversarial import HOSTILE_PATH_PARTS, each

INIT = {"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {"protocolVersion": "2099-01-01"}}
OMITTED = object()  # the path key is left out of the arguments
ROOT_FORMS = (OMITTED, "")
ALLOWED = ("notes", "notes/a.md")
NAME_ROWS = (".env", "x.key", "x.db", "id_rsa", ".netrc")  # rows of the BRAINFS1 refused-name table


def full_width(name):
    return "".join(chr(ord(c) - ord("a") + 0xFF41) if "a" <= c <= "z" else c for c in name)


LOOKALIKES = tuple(v for n in NAME_ROWS for v in (n.upper(), full_width(n), n + ".", n + " ",
                                                    "notes/" + n.upper(), "notes/" + full_width(n)))
REFUSED = (
    "/x", "/notes", "C:\\x", "C:/x", "C:x", "C:", "\\\\host\\share", "//host/share", "\\\\?\\C:\\x",  # absolute, drive, UNC
    "..", "../x", "a/../b", "notes/..", "notes/../../x",  # parent traversal and escaping
    "x\x00y", "\x00",  # NUL
    ".", "./", "./notes", "notes/", "notes//a.md", "notes/./a.md", "/", "//",  # dot segments, trailing and doubled separators
    "notes\\a.md", "a/b\\c", "\\notes", "notes\\",  # mixed or backslash separators
    "notes/a\uff0fb", "a\uff0fb", "\uff0e\uff0e", "notes/\u200b", "\u202enotes",  # folded separator, dot-dot, invisible
) + LOOKALIKES
HINTS = {"form": " (path: relative to the project root, '/'-separated, '' is the root)",  # LISTDIRFIX1 fixed hints
         "refused_name": " (this name is not readable)"}
BAD_ARGUMENTS = (5, None, True, 1.5, ["x"], {"p": "x"}, "y" * (bt.MAX_PATH_CHARS + 1), "a/" * 600)  # non-str, too long


def call(name, rid, path=OMITTED, **arguments):
    if path is not OMITTED:
        arguments["path"] = path
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


class TempRoot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "root"
        (self.root / "notes").mkdir(parents=True)
        (self.root / "notes" / "a.md").write_text("needle here\n", encoding="utf-8")
        self.tools = bt.real_tools(str(self.root), lambda data: "rec-1")

    def serve(self, messages, hook):
        data = b"".join(json.dumps(m).encode("utf-8") + b"\n" for m in [INIT] + messages)
        out = io.BytesIO()
        bt.serve(io.BytesIO(data), out, self.tools, hook)
        return [json.loads(r) for r in out.getvalue().splitlines()][1:]

    def search(self, path):
        """One search through the real Session: (outcome, reason, target, reply)."""
        seen = []
        replies = self.serve([call("search", 1, path, query="needle")], lambda *a: seen.append(a))
        self.assertEqual(len(seen), 1)
        tool, outcome, reason, target, _arguments = seen[0]
        self.assertEqual(tool, "search")
        self.assertEqual(replies[0]["result"].get("isError", False), outcome != "ok")
        return outcome, reason, target, replies[0]


class SearchRootTests(TempRoot):
    def test_a_refused_path_records_refused_and_no_target(self):
        def check(path):
            outcome, reason, target, reply = self.search(path)
            self.assertEqual((outcome, target), ("refused", ""))
            self.assertIn(reason, ("form", "nul", "refused_name"))
            self.assertEqual(reply["result"]["content"][0]["text"], "refused: " + reason + HINTS.get(reason, ""))

        each(self, REFUSED, check)

    def test_a_bad_argument_path_is_an_error_never_ok(self):
        def check(path):
            self.assertEqual(self.search(path)[:3], ("error", "bad_arguments", ""))

        each(self, BAD_ARGUMENTS, check)

    def test_root_forms_record_ok_and_an_empty_target(self):
        for path in ROOT_FORMS:
            with self.subTest(path="omitted" if path is OMITTED else ascii(path)):
                outcome, reason, target, reply = self.search(path)
                self.assertEqual((outcome, reason, target), ("ok", "", ""))
                self.assertIn("notes/a.md:1:", reply["result"]["content"][0]["text"])

    def test_an_allowed_sub_path_records_ok_and_itself(self):
        for path in ALLOWED:
            with self.subTest(path=path):
                outcome, reason, target, reply = self.search(path)
                self.assertEqual((outcome, reason, target), ("ok", "", path))
        self.assertIn("notes/a.md:1:", self.search("notes")[3]["result"]["content"][0]["text"])  # a directory is searched

    def test_no_input_records_ok_with_an_empty_target_unless_it_is_the_root(self):
        inputs = HOSTILE_PATH_PARTS + REFUSED + BAD_ARGUMENTS + ALLOWED + ROOT_FORMS

        def check(path):
            outcome, _reason, target, _reply = self.search(path)
            if outcome == "ok":
                self.assertIn(path, ROOT_FORMS + (target,))
                self.assertEqual(target == "", path in ROOT_FORMS)

        each(self, inputs, check)

    def test_a_link_out_of_the_root_is_refused(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "b.md").write_text("needle out\n", encoding="utf-8")
        try:
            os.symlink(outside, self.root / "notes" / "out", target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("no symlink privilege: %s" % type(exc).__name__)
        for path in ("notes/out", "notes/out/b.md"):
            with self.subTest(path=path):
                outcome, _reason, _target, reply = self.search(path)
                self.assertEqual(outcome, "refused")
                self.assertNotIn("needle out", json.dumps(reply))


class Lenient:
    """Tools that would answer any search: the Session alone must keep "ok" + "" for the root."""

    honey = None  # HONEYTOK1RFIX2: the no-bait default real_tools gives; the Session reads it with no getattr fallback

    def search(self, query, path):
        return "notes/a.md:1: needle here"


class SessionGuardTests(TempRoot):
    def setUp(self):
        super().setUp()
        self.tools = Lenient()

    def test_a_path_the_record_drops_is_refused_even_when_the_tools_answer(self):
        def check(path):
            outcome, reason, target, reply = self.search(path)
            self.assertEqual((outcome, reason, target), ("refused", "form", ""))
            self.assertNotIn("needle", json.dumps(reply))

        each(self, REFUSED, check)

    def test_root_forms_and_allowed_paths_still_answer(self):
        for path in ROOT_FORMS + ALLOWED:
            with self.subTest(path="omitted" if path is OMITTED else path):
                outcome, reason, target, reply = self.search(path)
                self.assertEqual((outcome, reason), ("ok", ""))
                self.assertEqual(target, "" if path in ROOT_FORMS else path)
                self.assertIn("needle", json.dumps(reply))


class B05RecordTests(TempRoot):
    def test_the_b05_record_is_reproduced(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "rec.jsonl")
            writer = brain_record.Writer(path, clock=lambda: 1.5)
            self.addCleanup(writer.close)
            self.serve([call("read_file", 1, "/x"), call("list_dir", 2, "C:\\x"), call("search", 3, query="needle")],
                       writer)
            writer.close()
            with open(path, encoding="utf-8") as f:
                lines = f.read().splitlines()
        self.assertEqual(lines[0], '{"v":2,"kind":"start"}')
        self.assertEqual(lines[-1], '{"v":2,"kind":"end","lines":3,"failures":0}')
        rows = [json.loads(line) for line in lines[1:-1]]
        self.assertEqual([(r["seq"], r["tool"], r["outcome"], r["reason"], r["target"]) for r in rows],
                         [(1, "read_file", "refused", "form", ""), (2, "list_dir", "refused", "form", ""),
                          (3, "search", "ok", "", "")])


if __name__ == "__main__":
    unittest.main()
