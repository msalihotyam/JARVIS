"""CANARYOFF1: offline canary fixtures for two safety promises; fakes and temp dirs only.

(1) write_output limits (K107), driven through the real brain_tools tool server with a real
brain_out.OutputFolder over a TemporaryDirectory: size cap, per-turn cap, no overwrite, no delete,
escaping names. Every refusal checks the typed reason and that nothing landed on disk.
(2) The Dora filter: a real BrainPort over a recording fake runner; a Dora-marked packet never
reaches the runner (the outgoing request) and the turn is refused; an unreadable deny list and an
ambiguous screen answer both count as Dora. Samples come from the repo deny list at run time, so no
listed word is spelled here. No model, no network, no live DB, no wall clock (clock injected).
"""
from __future__ import annotations

import dataclasses
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from jarvis import brain_out, brain_port, dora_screen
from jarvis import brain_tools as bt
from tests.adversarial import HOSTILE_PATH_PARTS, each
from tests.test_brain_dora_gate import Runner, make, samples
from tests.test_brain_tools import INIT, Fake, line, text_of, wcall

MIB2 = 2 * 1024 * 1024


def listing(root):
    return sorted(os.listdir(root)) if os.path.isdir(root) else []


class WriteOutputLimitTests(unittest.TestCase):
    """K107 through the real write_output path: tool server -> OutputFolder -> temp root."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, "out")  # created by the first landed write only
        self.folder = brain_out.OutputFolder(self.root)
        self.session = bt.Session(dataclasses.replace(Fake().tools(), writer=self.folder))
        self.assertEqual(self.session.handle_line(line(INIT))["id"], "init")

    def write(self, name, text="body", kind=".md"):
        self.rid = getattr(self, "rid", 0) + 1  # the session refuses a repeated request id
        msg = dict(wcall({"name": name, "kind": kind, "text": text}), id=self.rid)
        reply = self.session.handle_line(line(msg))
        return reply["result"]["isError"], text_of(reply)[0]

    def refused(self, code, name, text="body", kind=".md"):
        before = listing(self.root)
        self.assertEqual(self.write(name, text, kind), (True, "refused: " + code))
        self.assertEqual(listing(self.root), before)  # nothing written

    def test_text_over_2mib_bytes_is_too_large(self):
        # brain_out.py:96-97 (cap brain_out.py:36), checked before any fs access (makedirs is brain_out.py:110)
        self.refused("too_large", "big.md", "\u00e7" * (MIB2 // 2 + 1))  # 2 MiB + 2 UTF-8 bytes, < char cap
        self.assertEqual(listing(self.root), [])

    def test_text_over_2mib_chars_never_reaches_the_writer(self):
        # brain_tools.py:332-333 with the text cap at brain_tools.py:44
        self.refused("bad_arguments", "big.md", "a" * (MIB2 + 1))
        self.assertEqual(listing(self.root), [])

    def test_oversized_stdio_message_is_cut_before_the_session(self):
        # brain_tools.py:431-433: one message over MAX_LINE_BYTES (brain_tools.py:28) is refused whole
        out = io.BytesIO()
        tools = dataclasses.replace(Fake().tools(), writer=self.folder)
        msg = line(wcall({"name": "big.md", "kind": ".md", "text": "a" * (MIB2 + 1)}))
        bt.serve(io.BytesIO(line(INIT) + msg), out, tools)
        reply = json.loads(out.getvalue().split(b"\n")[1])
        self.assertEqual(reply["error"]["message"], "message too large")
        self.assertEqual(listing(self.root), [])

    def test_eleventh_write_in_one_turn_is_turn_cap(self):
        # brain_out.py:104-105 (cap brain_out.py:37, one OutputFolder per brain_serve process, brain_serve.py:77)
        for i in range(10):
            self.assertEqual(self.write("r%02d.md" % i), (False, "written: r%02d.md" % i))
        self.refused("turn_cap", "r10.md")
        self.assertEqual(listing(self.root), ["r%02d.md" % i for i in range(10)])

    def test_existing_name_is_never_overwritten(self):
        # brain_out.py:112-120 (O_EXCL claim, flags brain_out.py:44): a taken name gets " (2)"
        self.assertEqual(self.write("rapor.md", "first"), (False, "written: rapor.md"))
        self.assertEqual(self.write("rapor.md", "second"), (False, "written: rapor (2).md"))
        with open(os.path.join(self.root, "rapor.md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "first")
        self.assertEqual(listing(self.root), ["rapor (2).md", "rapor.md"])

    def test_no_delete_operation_exists(self):
        # brain_tools.py:42 (TOOL_NAMES) and brain_out.py:67-139 (OutputFolder has write only)
        self.assertFalse([n for n in bt.TOOL_NAMES if any(w in n for w in ("delete", "remove", "unlink", "move"))])
        self.assertEqual([n for n in dir(brain_out.OutputFolder) if not n.startswith("_")], ["write"])
        self.write("keep.md")
        reply = self.session.handle_line(line({"jsonrpc": "2.0", "id": "del", "method": "tools/call",
                                               "params": {"name": "delete_output", "arguments": {"name": "keep.md"}}}))
        self.assertIn("error", json.dumps(reply))
        self.assertEqual(listing(self.root), ["keep.md"])

    def test_escaping_names_are_refused(self):
        # brain_out.py:56-59 (regex brain_out.py:41: no separator, no ":", no leading/trailing dot, no "..")
        # brain_out.py:62-63 (reserved names, brain_out.py:42-43)
        explicit = ("../x.md", "..\\x.md", "a..b.md", "/x.md", "C:\\x.md", "C:x.md", "\\\\srv\\s\\x.md",
                    "//srv/s/x.md", "\\\\?\\C:\\x.md", "CON.md", "nul .md", "LPT1.x.md", ".x.md", "x.md.")
        each(self, explicit, lambda n: self.refused("bad_name", n))
        self.assertEqual(listing(self.root), [])

        def hostile(part):  # a part that is a plain file name may land, but only as that name in the root
            before = listing(self.root)
            err, text = self.write(part + ".md")
            if err:
                self.assertEqual(text, "refused: bad_name")
                self.assertEqual(listing(self.root), before)
            else:
                self.assertEqual(text, "written: " + part + ".md")
                self.assertEqual(listing(self.root), sorted(before + [part + ".md"]))
        each(self, HOSTILE_PATH_PARTS, hostile)
        self.assertLessEqual(len(listing(self.root)), 4)  # the plain-name rows stay under the 5 cap
        self.assertIn(listing(os.path.dirname(self.root)), ([], ["out"]))  # nothing beside the root


def packet(body):
    """A turn packet shaped like the talk core's: several fields joined into the one stdin text."""
    return "\n".join(("[sistem] kisa yanit ver", "[gecmis] onceki tur tamam", "[soru] " + body))


class DoraFilterTests(unittest.TestCase):
    """The Dora filter on the real BrainPort.ask path; the fake runner is the outgoing request."""

    def ask(self, body):
        runner = Runner()
        port = make(runner)  # injected clock lambda: 0.0, fake argv, no process
        return port.ask(packet(body)), runner, port

    def test_clean_packet_reaches_the_runner(self):
        # control row: the fake is live, so the refusal rows are not vacuous (brain_port.py:183, 228)
        reply, runner, _ = self.ask("selam")
        self.assertIsInstance(reply, brain_port.Reply)
        self.assertEqual(runner.calls, [packet("selam").encode("utf-8")])

    def test_dora_marked_content_never_enters_a_request(self):
        # brain_port.py:162-163 screens before the runner; brain_port.py:209-215 refuses a hit
        def check(sample):
            reply, runner, port = self.ask(sample)
            self.assertIsInstance(reply, brain_port.Failure)
            self.assertEqual(reply.code, "dora")  # the turn is refused
            self.assertEqual(runner.calls, [])  # no outgoing request at all
            self.assertIn(port.dora_reason, ("deny", "secret"))
            self.assertNotIn(sample, repr(reply))
        marked = samples()
        self.assertGreater(len(marked), 3)  # the deny list gave words, not only the secret shapes
        each(self, marked, check)

    def test_unreadable_deny_list_counts_as_dora(self):
        # brain_port.py:201-208: load_deny failing -> deny None -> "dora" with DORA_UNAVAILABLE
        with mock.patch.object(dora_screen, "load_deny", side_effect=OSError("gone")):
            reply, runner, port = self.ask("selam")
        self.assertEqual((type(reply), reply.code), (brain_port.Failure, "dora"))
        self.assertEqual(port.dora_reason, brain_port.DORA_UNAVAILABLE)
        self.assertEqual(runner.calls, [])

    def test_ambiguous_screen_answer_counts_as_dora(self):
        # brain_port.py:211-212 (screen raises) and brain_port.py:213-214 (ok is not exactly True)
        rows = ((mock.DEFAULT, "doubt:screen"), ((), "doubt:screen"), ((1, ""), "doubt:screen"),
                ((None, ""), "doubt:screen"), (("yes", "deny"), "deny"), ((False, "made-up"), "doubt:screen"))

        def check(row):
            answer, reason = row
            fake = {"side_effect": RuntimeError("boom")} if answer is mock.DEFAULT else {"return_value": answer}
            with mock.patch.object(dora_screen, "screen", **fake):
                reply, runner, port = self.ask("selam")
            self.assertEqual((type(reply), reply.code), (brain_port.Failure, "dora"))
            self.assertEqual(port.dora_reason, reason)
            self.assertEqual(runner.calls, [])
        each(self, rows, check)
