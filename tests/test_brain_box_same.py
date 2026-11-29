"""BRAINBOXSAME1: the proposal box has one rule set on both sides.

Side (a) is the brain's "propose" tool: an in-process brain_tools Session over
real_tools (no process, no live model session). Side (b) is the application
side's box validator, talk_inbox.validate_record (TALKINBOX1). The same record
strings go through both and the verdicts (accept / refuse) are compared row by
row. Limits come from the module constants, never retyped.
"""

import ast
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_tools as bt
from jarvis import talk_home, talk_inbox

PROPOSE = "propose"
INIT = {"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {"protocolVersion": "2099-01-01"}}
_STORED = re.compile(r"stored: [A-Za-z0-9_.-]{1,64}")

TEXT_FIELDS = {kind: sorted((req | opt) - {"kind", "class", "cited_turns"})
               for kind, (req, opt) in talk_inbox.KIND_FIELDS.items()}
CHARS = {"nul": "\0", "bidi": "\u202e", "newline": "\n", "lone_surrogate": "\ud800"}
PATHS = {"dotdot": "..\\x", "drive": "C:\\x", "unc": "//server/x"}


def minimal(kind):
    """A smallest valid record of this kind: every required field, no optional one."""
    required, _ = talk_inbox.KIND_FIELDS[kind]
    rec = {}
    for name in sorted(required):
        if name == "kind":
            rec[name] = kind
        elif name == "class":
            rec[name] = talk_inbox.CLASSES[0]
        elif name == "cited_turns":
            rec[name] = ["t1"]
        else:
            rec[name] = "x"
    return rec


def full(kind):
    """Every allowed field of this kind present and valid."""
    rec = minimal(kind)
    rec.setdefault("cited_turns", ["t1"])
    for name in TEXT_FIELDS[kind]:
        rec[name] = "x"
    return rec


def dump(obj):
    return json.dumps(obj, ensure_ascii=False)


def sized(n):
    """A valid question record padded with JSON whitespace to exactly n UTF-8 bytes."""
    base = dump(minimal("question"))
    return base + " " * (n - len(base.encode("utf-8")))


def nested(depth):
    """A question record whose total bracket depth is exactly depth (top object counts as 1)."""
    return '{"kind":"question","question":"x","cited_turns":%s"t1"%s}' % ("[" * (depth - 1), "]" * (depth - 1))


def rows():
    out = [("minimal valid %s" % k, dump(minimal(k))) for k in talk_inbox.KIND_FIELDS]
    out += [("all fields valid %s" % k, dump(full(k))) for k in talk_inbox.KIND_FIELDS]
    for cap_name, cap in (("brain_tools.CONTENT_CAP", bt.CONTENT_CAP),
                          ("talk_inbox.MAX_TEXT_CHARS", talk_inbox.MAX_TEXT_CHARS)):
        for extra in (0, 1):
            out.append(("text of %s%s chars" % (cap_name, " + 1" if extra else ""),
                        dump(dict(minimal("question"), question="a" * (cap + extra)))))
    for mod_name, mod in (("brain_tools", bt), ("talk_inbox", talk_inbox)):
        for extra in (0, 1):
            out.append(("record of %s.MAX_RECORD_BYTES%s bytes" % (mod_name, " + 1" if extra else ""),
                        sized(mod.MAX_RECORD_BYTES + extra)))
        for extra in (0, 1):
            out.append(("depth %s.MAX_DEPTH%s" % (mod_name, " + 1" if extra else ""), nested(mod.MAX_DEPTH + extra)))
    out.append(("unknown field", dump(dict(minimal("question"), extra="x"))))
    out.append(("forbidden field name", dump(dict(minimal("question"), file="x"))))
    for kind, (required, _) in talk_inbox.KIND_FIELDS.items():
        for name in sorted(required):
            rec = minimal(kind)
            del rec[name]
            out.append(("%s missing %s" % (kind, name), dump(rec)))
    for kind in talk_inbox.KIND_FIELDS:
        base = full(kind)
        for name in sorted(base):
            if name == "cited_turns":
                wrongs = {"str": "t1", "int": 1, "empty": [], "int item": [1], "bool item": [True]}
            else:
                wrongs = {"int": 1, "list": ["x"], "null": None, "object": {}}
            wrongs["bool"] = True  # no int field exists on either side: bool goes where any value goes
            for label, value in wrongs.items():
                out.append(("%s.%s wrong type %s" % (kind, name, label), dump(dict(base, **{name: value}))))
    for kind, fields in TEXT_FIELDS.items():
        for name in fields:
            for label, ch in CHARS.items():
                out.append(("%s.%s has %s" % (kind, name, label), dump(dict(full(kind), **{name: "a" + ch + "b"}))))
            for label, value in PATHS.items():
                out.append(("%s.%s path-like %s" % (kind, name, label), dump(dict(full(kind), **{name: value}))))
    out += [("empty record", ""), ("empty object", "{}"), ("non-mapping list", "[]"),
            ("non-mapping string", '"x"'), ("non-mapping number", "1"), ("non-mapping null", "null"),
            ("byte order mark", "\ufeff" + dump(minimal("question"))),
            ("duplicate key", '{"kind":"question","question":"x","question":"y"}'),
            ("trailing data", dump(minimal("question")) + "{}")]
    return out


def compare(table, side_a, side_b):
    """Rows whose verdicts differ, as (row, verdict a, verdict b)."""
    diffs = []
    for label, record in table:
        a, b = side_a(record), side_b(record)
        if a[0] != b[0]:
            diffs.append((label, a, b))
    return diffs


class Box:
    """The box pointed at a temp directory: every store opens a new file inside it only."""

    def __init__(self, root):
        home = talk_home.ensure(root)
        assert isinstance(home, talk_home.Layout), home
        self.dir, self.opened = home.inbox, []

    def store(self, data):
        name = "rec-%d" % (len(self.opened) + 1)
        path = os.path.join(self.dir, name + ".json")
        self.opened.append(path)
        with open(path, "xb") as fh:
            fh.write(data)
        return name


def side_a(box, root):
    def verdict(record):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": PROPOSE, "arguments": {"record": record}}}
        data = b"".join(json.dumps(m).encode("utf-8") + b"\n" for m in (INIT, msg))
        out = io.BytesIO()
        bt.serve(io.BytesIO(data), out, bt.real_tools(root, box.store))  # fresh session: no proposal cap carried
        init, reply = (json.loads(r) for r in out.getvalue().splitlines())
        if "result" not in init or "error" in reply:  # propose refusals are tool results; an rpc error means it never ran
            raise AssertionError("propose did not run: %r %r" % (init, reply))
        result = reply["result"]
        text = result["content"][0]["text"]
        if result["isError"] is False and _STORED.fullmatch(text):
            return ("accept", text)
        if result["isError"] is True:
            return ("refuse", text)
        raise AssertionError("unclassified propose reply: %r" % (reply,))
    return verdict


def side_b(record):
    verdict = talk_inbox.validate_record(record.encode("utf-8", "surrogatepass"))
    if isinstance(verdict, talk_inbox.InboxRecord):
        return ("accept", verdict.kind)
    if isinstance(verdict, talk_inbox.Refusal):
        return ("refuse", verdict.reason)
    raise AssertionError("unclassified validator verdict: %r" % (verdict,))


class TempBox(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="brainbox_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "home")
        self.box = Box(self.root)


class SameRuleTests(TempBox):
    def test_every_row_has_the_same_verdict_on_both_sides(self):
        table = rows()
        diffs = compare(table, side_a(self.box, self.tmp), side_b)
        self.assertEqual(diffs, [], "\n".join("%s | a=%s | b=%s" % d for d in diffs))
        verdicts = [side_b(r)[0] for _, r in table]
        self.assertIn("accept", verdicts)
        self.assertIn("refuse", verdicts)
        for kind in talk_inbox.KIND_FIELDS:
            self.assertEqual(side_b(dump(minimal(kind)))[0], "accept", kind)

    def test_row_table_covers_the_contract(self):
        labels = [label for label, _ in rows()]
        for need in ("text of brain_tools.CONTENT_CAP chars", "text of brain_tools.CONTENT_CAP + 1 chars",
                     "record of brain_tools.MAX_RECORD_BYTES + 1 bytes", "depth brain_tools.MAX_DEPTH",
                     "depth brain_tools.MAX_DEPTH + 1", "unknown field", "empty record", "non-mapping list"):
            self.assertIn(need, labels)
        for kind, (required, _) in talk_inbox.KIND_FIELDS.items():
            for name in required:
                self.assertIn("%s missing %s" % (kind, name), labels)
        for kind, fields in TEXT_FIELDS.items():
            for name in fields:
                for label in list(CHARS) + list(PATHS):
                    self.assertTrue(any(lab.startswith("%s.%s " % (kind, name)) and lab.endswith(label)
                                        for lab in labels), (kind, name, label))
        self.assertEqual(len(sized(bt.MAX_RECORD_BYTES + 1).encode("utf-8")), bt.MAX_RECORD_BYTES + 1)

    def test_propose_tool_calls_the_box_validator_with_the_exact_bytes(self):
        self.assertIn(PROPOSE, bt.TOOL_NAMES)
        record = dump(minimal("question"))
        with mock.patch.object(talk_inbox, "validate_record", wraps=talk_inbox.validate_record) as spy:
            self.assertEqual(side_a(self.box, self.tmp)(record)[0], "accept")
        spy.assert_called_once_with(record.encode("utf-8"))


class NegativeTests(TempBox):
    def test_compare_reports_the_one_differing_row(self):
        table = [("r1", "a"), ("r2", "b"), ("r3", "c")]
        def fake_a(r):
            return ("accept", "") if r != "b" else ("refuse", "x")

        def fake_b(r):
            return ("accept", "")

        self.assertEqual(compare(table, fake_a, fake_b), [("r2", ("refuse", "x"), ("accept", ""))])
        self.assertEqual(compare(table, fake_b, fake_b), [])

    def test_writes_stay_inside_the_temp_box(self):
        self.assertEqual(self.box.dir, os.path.join(self.root, "inbox"))
        verdict = side_a(self.box, self.tmp)
        for kind in talk_inbox.KIND_FIELDS:
            self.assertEqual(verdict(dump(minimal(kind)))[0], "accept")
        self.assertEqual(len(self.box.opened), len(talk_inbox.KIND_FIELDS))
        for path in self.box.opened:
            self.assertEqual(os.path.commonpath([path, self.tmp]), self.tmp)
        self.assertEqual(sorted(os.listdir(self.box.dir)),
                         sorted(os.path.basename(p) for p in self.box.opened))

    def test_no_network_module_and_no_session(self):
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        banned = {"socket", "http", "urllib", "requests", "httpx", "aiohttp", "ssl", "asyncio", "subprocess",
                  "multiprocessing", "ftplib", "smtplib", "poplib", "imaplib", "telnetlib", "xmlrpc", "webbrowser",
                  "jarvis.brain_session", "jarvis.brain_port"}
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module or "")
                names.update("%s.%s" % (node.module, a.name) for a in node.names)
        for name in names:
            self.assertFalse(any(name == b or name.startswith(b + ".") for b in banned), name)


if __name__ == "__main__":
    unittest.main()
