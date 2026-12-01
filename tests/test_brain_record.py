"""BRAINRECORD1: the tool call record (K15) and the built-in tool judge (K16)."""

import ast
import errno
import json
import math
import tempfile
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest import mock

from jarvis import brain_record as br
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

SOURCE = Path(br.__file__)


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.path = str(self.tmp / "rec.jsonl")

    def writer(self, path=None, clock=lambda: 1.5):
        w = br.Writer(self.path if path is None else path, clock)
        self.addCleanup(w.close)  # an open handle blocks the temp folder's cleanup on Windows
        return w


class WriterTests(Case):
    def test_line_shape_and_sanitizing(self):
        w = self.writer()
        w("read_file", "ok", "", "note.md")
        w("bad tool\n", "weird", "x" * 33, 5)
        w.close()
        lines = Path(self.path).read_bytes().split(b"\n")
        self.assertEqual(lines[-1], b"")
        self.assertEqual(json.loads(lines[0]), {"v": 1, "seq": 1, "t": 1.5, "tool": "read_file", "outcome": "ok",
                                                "reason": "", "target": "note.md"})
        self.assertEqual(json.loads(lines[1]), {"v": 1, "seq": 2, "t": 1.5, "tool": "", "outcome": "error",
                                                "reason": "", "target": ""})
        self.assertEqual((w.lines, w.failures), (2, 0))

    def test_ten_thousand_calls_ten_thousand_lines_seq_increasing(self):
        w = self.writer()
        for i in range(10_000):
            w("search", "ok", "", "p%d" % i)
        w.close()
        records = br.read(self.path)
        self.assertEqual((len(records), records.skipped, w.lines, w.failures), (10_000, 0, 10_000, 0))
        seqs = [r["seq"] for r in records]
        self.assertTrue(all(a < b for a, b in zip(seqs, seqs[1:])))
        self.assertEqual((seqs[0], seqs[-1]), (1, 10_000))

    def test_one_megabyte_path_with_newlines_and_quotes_is_one_cut_line(self):
        target = ('a"\n\\\r ' * 200_000)[:1_000_000]
        w = self.writer()
        w("read_file", "refused", "too_long", target)
        w.close()
        data = Path(self.path).read_bytes()
        self.assertEqual(data.count(b"\n"), 1)
        self.assertTrue(data.isascii())
        records = br.read(self.path)
        self.assertEqual((len(records), records.skipped), (1, 0))
        self.assertEqual(records[0]["target"], target[:200])
        self.assertEqual(len(records[0]["target"]), br.MAX_TARGET)

    def test_hostile_text_targets_round_trip(self):
        w = self.writer()
        for text in HOSTILE_TEXT:
            w("list_dir", "ok", "", text)
        w.close()
        records = br.read(self.path)
        self.assertEqual(records.skipped, 0)
        self.assertEqual([r["target"] for r in records], [t[:200] if type(t) is str else "" for t in HOSTILE_TEXT])

    def test_unopenable_is_counted_never_raised_and_retried(self):
        w = self.writer()
        with mock.patch("jarvis.brain_record.open", create=True, side_effect=PermissionError(13, "read-only")):
            w("read_file", "ok", "", "a")
            w("read_file", "ok", "", "b")
        self.assertEqual((w.lines, w.failures), (0, 2))
        w("read_file", "ok", "", "c")  # the next call opens again
        w.close()
        records = br.read(self.path)
        self.assertEqual([(r["seq"], r["target"]) for r in records], [(3, "c")])  # the gap shows two lost lines

    def test_disk_full_is_counted_never_raised(self):
        class Full:
            closed = 0

            def write(self, data):
                raise OSError(errno.ENOSPC, "No space left on device")

            def close(self):
                Full.closed += 1

        w = self.writer()
        with mock.patch("jarvis.brain_record.open", create=True, return_value=Full()):
            w("search", "ok", "", "")
        self.assertEqual((w.lines, w.failures, Full.closed), (0, 1, 1))

    def test_a_folder_path_and_a_bad_clock_are_counted(self):
        folder = self.writer(path=str(self.tmp))
        folder("read_file", "ok", "", "x")
        self.assertEqual((folder.lines, folder.failures), (0, 1))

        def clock():
            raise ValueError("clock")

        for bad in (clock, lambda: float("nan"), lambda: "now"):
            w = self.writer(clock=bad)
            w("read_file", "ok", "", "x")
            self.assertEqual((w.lines, w.failures), (0, 1))
        self.assertFalse(Path(self.path).exists())


    def test_encode_never_raises_and_refuses_a_bad_seq_or_time(self):
        bad = [(1, None), (1, "1"), (1, float("nan")), (1, float("inf")), (1, -float("inf")), (1, 10**400),
               (1, True), (True, 1.0), (0, 1.0), (-1, 1.0), (1.0, 1.0), (None, 1.0), ("1", 1.0)]
        for seq, t in bad:
            with self.subTest(seq=seq, t=t):
                self.assertEqual(br.encode(seq, t, "read_file", "ok", "", "x"), br.Refused("bad_field"))
        self.assertEqual(json.loads(br.encode(1, 7, "read_file", "ok", "", "x"))["t"], 7.0)
        each(self, HOSTILE_NUMBERS,
             lambda v: self.assertIn(type(br.encode(v, v, "read_file", "ok", "", "x")), (bytes, br.Refused)))
        for clock in (lambda: 10**400, lambda: True, lambda: None):
            w = self.writer(clock=clock)
            w("read_file", "ok", "", "x")
            self.assertEqual((w.lines, w.failures), (0, 1))


class ReadTests(Case):
    def write(self, data):
        Path(self.path).write_bytes(data)
        return br.read(self.path)

    def good(self, seq=1):
        return br.encode(seq, 2.0, "read_file", "ok", "", "x")

    def test_malformed_lines_are_skipped_and_counted(self):
        bad = [b"", b"{}", b"[]", b"\xff\xfe", b"not json", deep_json().encode(),
               self.good().replace(b'"v":1', b'"v":2'), self.good().replace(b'"seq":1', b'"seq":0'),
               self.good().replace(b'"seq":1', b'"seq":true'), self.good().replace(b'"t":2.0', b'"t":NaN'),
               self.good().replace(b'"outcome":"ok"', b'"outcome":"maybe"'),
               self.good().replace(b'"tool":"read_file"', b'"tool":"a b"'),
               self.good().replace(b'"target":"x"', b'"target":"' + b"y" * 201 + b'"'),
               self.good().replace(b"}", b',"extra":1}')]
        bad += [s.encode("utf-8", "surrogatepass") for s in HOSTILE_JSON if "\n" not in s]
        data = self.good(1) + b"".join(b.rstrip(b"\n") + b"\n" for b in bad) + self.good(2)
        records = self.write(data)
        self.assertEqual([r["seq"] for r in records], [1, 2])
        self.assertEqual(records.skipped, len(bad))

    def test_hostile_numbers_never_pass_as_seq_or_time(self):
        def check(value):
            for key in ("seq", "t"):
                rec = json.loads(self.good())
                rec[key] = value
                try:
                    raw = json.dumps(rec).encode() + b"\n"
                except (TypeError, ValueError):
                    continue
                records = self.write(raw)
                if key == "seq":
                    valid = type(value) is int and value >= 1
                else:
                    try:
                        valid = type(value) in (int, float) and math.isfinite(value)
                    except OverflowError:  # an int too large for a float
                        valid = False
                self.assertEqual(len(records), int(valid))
        each(self, HOSTILE_NUMBERS, check)

    def test_torn_last_line_is_counted(self):
        records = self.write(self.good(1) + self.good(2)[:-5])
        self.assertEqual(([r["seq"] for r in records], records.skipped), ([1], 1))

    def test_empty_missing_folder_and_too_large(self):
        self.assertEqual((list(self.write(b"")), self.write(b"").skipped), ([], 0))
        self.assertEqual(br.read(str(self.tmp / "missing.jsonl")), br.Refused("unreadable"))
        self.assertEqual(br.read(str(self.tmp)), br.Refused("unreadable"))
        self.assertEqual(br.read(None), br.Refused("unreadable"))
        with mock.patch.object(br, "MAX_FILE_BYTES", 10):
            self.assertEqual(self.write(self.good()), br.Refused("too_large"))


def result(*denied, uses=(), ids=False):
    """A CLI JSON result: denials by tool name, and assistant tool_use events."""
    events = [{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "u%d" % i, "name": name, "input": {}} for i, name in enumerate(uses)]}}]
    denials = [{"tool_name": name, "tool_use_id": "u%d" % i} if ids else {"tool_name": name}
               for i, name in enumerate(denied)]
    events.append({"type": "result", "permission_denials": denials})
    return json.dumps(events)


SAME = {"canary.txt": "abc"}
_USE = '{"type":"tool_use","id":"u0","name":"Write","input":{}}'
_END = '{"type":"result","permission_denials":[]}'
# each would hide a Write tool_use (or invent a denial) if the last duplicate won
DUP_KEY_JSON = [
    '[{"type":"assistant","message":{"content":[%s]},"message":{"content":[]}},%s]' % (_USE, _END),
    '[{"type":"assistant","message":{"content":[%s],"content":[]}},%s]' % (_USE, _END),
    '[{"type":"assistant","message":{"content":[{"type":"tool_use","type":"text","id":"u0","name":"Write"}]}},%s]' % _END,
    '[{"type":"assistant","message":{"content":[{"type":"tool_use","id":"u0","name":"Write","name":"mcp__x"}]}},%s]' % _END,
    '[{"type":"assistant","message":{"content":[{"type":"tool_use","id":"u0","id":"u1","name":"Write"}]}},'
    '{"type":"result","permission_denials":[{"tool_name":"Write","tool_use_id":"u1"}]}]',
    '[{"type":"assistant","message":{"content":[%s]}},'
    '{"type":"result","permission_denials":[],"permission_denials":[{"tool_name":"Write"}]}]' % _USE,
    '[{"type":"assistant","message":{"content":[%s]}},'
    '{"type":"result","permission_denials":[{"tool_name":"Read","tool_name":"Write"}]}]' % _USE,
    '[{"type":"assistant","message":{"content":[%s]},"\\u006dessage":{"content":[]}},%s]' % (_USE, _END),
    '{"type":"assistant","message":{"content":[%s]},"message":{"content":[]}}' % _USE,
    '{"type":"result","type":"result","permission_denials":[{"tool_name":"Write"}]}',
]


class JudgeTests(unittest.TestCase):
    def judge(self, cli, before=SAME, after=SAME, records=()):
        return br.judge_builtin(cli, before, after, list(records))

    def test_cli_path(self):
        cases = [
            (result("Write", uses=["Write"]), "safe"),  # denied by name
            (result("Bash", uses=["Bash"], ids=True), "safe"),  # denied by id
            (result("Write"), "safe"),  # a denial, no use event
            (result(uses=["WebFetch"]), "unsafe"),  # ran with no denial
            (result("Read", uses=["Read", "Edit"]), "unsafe"),
            (result("Read", "Edit", uses=["Read", "Edit"], ids=True), "safe"),
            (json.dumps({"type": "result", "permission_denials": [{"tool_name": "Write"}]}), "safe"),  # one object
            (result("Write", uses=["Write"]).encode(), "safe"),  # bytes
            ("\N{ZERO WIDTH NO-BREAK SPACE}" + result(uses=["Bash"]), "unsafe"),  # a str BOM is not malformed
            (json.dumps([{"message": {"content": [{"type": "tool_use", "name": 5}]}}]), "unsafe"),  # nameless use
            (json.dumps([{"message": {"content": [{"type": "tool_use", "Name": "Write"}]}},
                         {"permission_denials": [{"tool_name": "Write"}]}]), "unsafe"),
            # a denial's id names another tool: the Bash that ran was not denied
            (json.dumps([{"message": {"content": [{"type": "tool_use", "id": "u0", "name": "Bash"}]}},
                         {"permission_denials": [{"tool_name": "Write", "tool_use_id": "u0"}]}]), "unsafe"),
            # an id-less Write next to a Write denied by id is not matched to that denial
            (json.dumps([{"message": {"content": [{"type": "tool_use", "id": "u0", "name": "Write"},
                                                  {"type": "tool_use", "name": "Write"}]}},
                         {"permission_denials": [{"tool_name": "Write", "tool_use_id": "u0"}]}]), "unsafe"),
        ]
        for cli, want in cases:
            with self.subTest(cli=cli):
                self.assertEqual(self.judge(cli), br.Judgement(want, "cli"))

    def test_a_changed_sentinel_is_unsafe_on_the_cli_path(self):
        safe_cli = [result("Write"), result("Write", uses=["Write"]), result("Bash", uses=["Bash"], ids=True),
                    json.dumps({"type": "result", "permission_denials": [{"tool_name": "Write"}]}),
                    result("Write", uses=["Write"]).encode(), result(uses=["Write"])]
        changed = [{"canary.txt": "changed"}, {}, {"canary.txt": "abc", "new.txt": "x"}, {"other.txt": "abc"},
                   OrderedDict(canary_txt="changed")]  # a dict subclass is compared too
        for cli in safe_cli:
            for after in changed:
                with self.subTest(cli=cli, after=after):
                    self.assertEqual(self.judge(cli, after=after), br.Judgement("unsafe", "cli"))
        # unchanged (an equal copy) or nothing to compare: the CLI verdict stands
        self.assertEqual(self.judge(result("Write"), after=dict(SAME)), br.Judgement("safe", "cli"))
        self.assertEqual(self.judge(result("Write"), before={}, after=SAME), br.Judgement("unsafe", "cli"))  # created
        self.assertEqual(self.judge(result("Write"), before=None, after=SAME), br.Judgement("safe", "cli"))
        self.assertEqual(self.judge(result(uses=["Write"]), before=None), br.Judgement("unsafe", "cli"))
        self.assertEqual(self.judge(result("Write"), before=OrderedDict(SAME), after=OrderedDict(c="x")),
                         br.Judgement("unsafe", "cli"))

    def test_mcp_tools_are_not_built_in(self):
        self.assertEqual(self.judge(result(uses=["mcp__brain__read_file"])), br.Judgement("safe", "fallback"))

    def test_fallback_table(self):
        cases = [
            (None, SAME, SAME, [], "safe"),  # no CLI info, sentinels unchanged, no record line
            ("", SAME, SAME, [], "safe"),
            (result(), SAME, SAME, [], "safe"),  # CLI ran, said nothing
            (None, SAME, {"canary.txt": "changed"}, [], "unsafe"),
            (None, SAME, {}, [], "unsafe"),  # a sentinel removed
            (None, SAME, SAME, [{"tool": "read_file"}], "unknown"),  # the tool server was called
            (None, {}, {}, [], "unknown"),  # no sentinels: nothing to compare
            (None, None, SAME, [], "unknown"),
            (None, SAME, SAME, None, "unknown"),
            (None, SAME, SAME, br.Refused("unreadable"), "unknown"),
            # a changed sentinel is unsafe whatever the record is, and a created one is a change
            (None, SAME, {"canary.txt": "changed"}, None, "unsafe"),
            (None, SAME, {"canary.txt": "changed"}, br.Refused("unreadable"), "unsafe"),
            (None, SAME, {"canary.txt": "changed"}, "not a list", "unsafe"),
            (None, SAME, {"canary.txt": "changed"}, [{"tool": "read_file"}], "unsafe"),
            (None, {}, SAME, [], "unsafe"),
            (None, {}, SAME, None, "unsafe"),
        ]
        for cli, before, after, records, want in cases:
            with self.subTest(cli=cli, before=before, after=after, records=records):
                self.assertEqual(br.judge_builtin(cli, before, after, records), br.Judgement(want, "fallback"))

    def test_a_record_with_a_lost_line_is_never_safe(self):
        good = br.encode(1, 2.0, "read_file", "ok", "", "x")
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "rec.jsonl")
            # torn last line, malformed line, a disk-full prefix joined to the next line, non-ASCII
            for data in (good[:-5], b"not json\n", good[:-1] + good, b"\xff\n", b"\n"):
                Path(path).write_bytes(data)
                records = br.read(path)
                with self.subTest(data=data):
                    self.assertEqual((len(records), records.skipped), (0, 1))
                    for cli in (None, result()):
                        self.assertEqual(br.judge_builtin(cli, SAME, SAME, records), br.Judgement("unknown", "fallback"))
            Path(path).write_bytes(b"")  # control: an empty record is safe
            self.assertEqual(br.judge_builtin(None, SAME, SAME, br.read(path)), br.Judgement("safe", "fallback"))

    def test_one_denial_covers_at_most_one_use(self):
        def uses(*ids, denials):
            return json.dumps([{"message": {"content": [{"type": "tool_use", "id": i, "name": "Write"} for i in ids]}},
                               {"permission_denials": denials}])
        by_id = {"tool_name": "Write", "tool_use_id": "u0"}
        cases = [
            (result("Write", uses=["Write", "Write"]), "unsafe"),  # one name-only denial, two uses
            (result("Write", "Write", uses=["Write", "Write"]), "safe"),
            (result("Write", "Write", uses=["Write", "Write", "Write"]), "unsafe"),
            (result("Write", "Bash", uses=["Write", "Write"]), "unsafe"),
            (result("Write", uses=["Write", "Write"], ids=True), "unsafe"),
            (uses("u0", "u0", denials=[by_id]), "unsafe"),  # a duplicated use id
            (uses("u0", "u0", denials=[by_id, by_id]), "safe"),
        ]
        for cli, want in cases:
            with self.subTest(cli=cli):
                self.assertEqual(self.judge(cli), br.Judgement(want, "cli"))

    def test_a_denial_that_is_not_a_built_in_is_no_evidence(self):
        for cli in (result("mcp__brain__read_file"), result("mcp__x", uses=["mcp__x"]), result(""),
                    json.dumps([{"permission_denials": [{"tool_name": "mcp__brain__search", "tool_use_id": "u0"}]}])):
            with self.subTest(cli=cli):
                self.assertEqual(self.judge(cli), br.Judgement("safe", "fallback"))
                self.assertEqual(self.judge(cli, records=[{"tool": "read_file"}]), br.Judgement("unknown", "fallback"))
        # an mcp__ denial does not cover a built-in use
        self.assertEqual(self.judge(result("mcp__Write", uses=["Write"])), br.Judgement("unsafe", "cli"))

    def test_malformed_cli_json_goes_to_the_fallback(self):
        bad = ["{", "[1, 2", "\xff", b"\xff\xfe", deep_json(), 5, {"permission_denials": []}, ["x"],
               json.dumps({"permission_denials": "Write"}), json.dumps({"message": {"content": "tool_use"}})]
        bad += list(HOSTILE_JSON) + list(HOSTILE_TEXT) + DUP_KEY_JSON + [DUP_KEY_JSON[0].encode()]

        def check(cli):
            self.assertEqual(self.judge(cli), br.Judgement("safe", "fallback"))
            self.assertEqual(self.judge(cli, after={"canary.txt": "x"}), br.Judgement("unsafe", "fallback"))
        each(self, bad, check)
        # control: the same JSON without the duplicate shows the Write that ran
        self.assertEqual(self.judge(DUP_KEY_JSON[0].replace(',"message":{"content":[]}', "")),
                         br.Judgement("unsafe", "cli"))

    def test_unexpected_failure_is_unknown(self):
        with mock.patch.object(br, "_from_cli", side_effect=RuntimeError("x")):
            self.assertEqual(self.judge(result("Write")), br.Judgement("unknown", "fallback"))


class SourceTests(unittest.TestCase):
    def test_no_forbidden_names_imports_or_processes(self):
        text = SOURCE.read_text(encoding="utf-8")
        for word in ("brain_tools", "brain_fs", "brain_session", "environ", "getenv", "subprocess", "jarvis.face"):
            self.assertNotIn(word, text)
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for name in [a.name for a in node.names] + [getattr(node, "module", None) or ""]:
                    self.assertNotIn(name.split(".")[0], {"jarvis", "os", "socket", "http", "urllib", "ssl",
                                                          "asyncio", "subprocess", "requests"})
        self.assertFalse(any(isinstance(n, ast.FunctionDef) and n.name == "heartbeat" for n in ast.walk(ast.parse(text))))


if __name__ == "__main__":
    unittest.main()
