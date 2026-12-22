"""BRAINTURNID1: the turn's view entry id rides from talk_core to the brain runtime's argv_for, nowhere else."""

from __future__ import annotations

import itertools
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_runtime as br
from jarvis import talk_boundary
from jarvis.brain_port import BrainPort, Reply
from jarvis.face import local_service as ls
from jarvis.face import wire
from jarvis.face.local_service import Inbox, KeyedFile, LocalService
from jarvis.face.port import Command, validate
from jarvis.talk_tg_media_work import TG_ENTRY
from tests.adversarial import HOSTILE_TEXT, each
from tests.test_brain_runtime import Base
from tests.test_face_local_service import Tick, text, until

HOSTILE_IDS = tuple(HOSTILE_TEXT) + ("in:pc:a\nb", "in:pc:a\x00b", "x" * 10_000)


class Rig:
    """A real BrainPort over a recording argv_for and runner; nothing starts."""

    def __init__(self, out=b"ok"):
        self.entries, self.argvs, self.stdins, self.out = [], [], [], out

    def argv_for(self, session, tool_server, *entry):
        self.entries.append(entry)
        return ["cli", "--tool", str(tool_server)]

    def runner(self, argv, stdin, timeout):
        self.argvs.append(list(argv))
        self.stdins.append(stdin)
        return 0, self.out, None, False

    def port(self):
        return BrainPort(self.runner, self.argv_for, "tool", {}, itertools.count().__next__, 30, 100_000)


class EndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.rig = Rig()

    def service(self, inbox=None):
        svc = LocalService(inbox or Inbox(), KeyedFile(self.tmp / "log.jsonl"), ls._PortBrain(self.rig.port()),
                           Tick(), boot="b00t")
        self.addCleanup(svc.stop)
        return svc

    def entry_of(self, svc, said):
        self.assertTrue(until(lambda: len(self.rig.entries) == 1 and any(
            r.text == "ok" for r in svc.view().rows)), svc.view().rows)
        row, = [r for r in svc.view().rows if r.text == said]
        return row.entry_id, self.rig.entries[0]

    def test_local_turn_entry_is_the_view_row_entry_id(self):  # acceptance 1-3, Predator window
        svc = self.service()
        svc.send(text("hello"))
        row_id, got = self.entry_of(svc, "hello")
        self.assertTrue(row_id)
        self.assertEqual(got, (row_id,))

    def test_remote_turn_over_the_wire_entry_is_the_view_row_entry_id(self):  # Nitro window, via net_server
        svc = self.service()
        cmd = wire.decode_command(wire.encode_command(Command("send_text", text="from nitro")))
        mapping = {"name": cmd.name, "text": cmd.text}
        self.assertIs(type(validate(mapping, svc.view(), "remote")), Command)
        svc.send(mapping)
        row_id, got = self.entry_of(svc, "from nitro")
        self.assertTrue(row_id)
        self.assertEqual(got, (row_id,))

    def test_phone_turn_gets_its_photo_bound_entry(self):  # Telegram, TGMEDIAINDEX1 acceptance 2
        inbox = Inbox()
        inbox.put({"id": "tg.42", "kind": "text", "text": "from phone"})
        svc = self.service(inbox)
        _, got = self.entry_of(svc, "from phone")
        self.assertEqual(got, ("in:pc:tg.42",))
        self.assertEqual(got, (TG_ENTRY % 42,))  # the entry the media worker binds the photo to
        self.assertEqual(self.rig.stdins and len(self.rig.stdins), 1)


class PacketTest(unittest.TestCase):
    def test_stdin_and_argv_are_byte_identical_with_and_without_entry(self):  # acceptance 4 (golden)
        bare, marked = Rig(), Rig()
        self.assertIs(type(bare.port().ask("packet")), Reply)
        self.assertIs(type(marked.port().ask("packet", entry="in:pc:b00t-000000001")), Reply)
        self.assertEqual(bare.stdins, [b"packet"])
        self.assertEqual(marked.stdins, bare.stdins)
        self.assertEqual(marked.argvs, bare.argvs)
        self.assertEqual((bare.entries, marked.entries), ([()], [("in:pc:b00t-000000001",)]))

    def test_hostile_entry_never_reaches_stdin_argv_or_log(self):  # negative: hostile id
        def check(hostile):
            rig = Rig()
            with self.assertNoLogs(level="DEBUG"):
                self.assertIs(type(rig.port().ask("packet", entry=hostile)), Reply)
            self.assertEqual(rig.stdins, [b"packet"])
            self.assertFalse(any(hostile in a for a in rig.argvs[0]))
        each(self, HOSTILE_IDS, check)


class AdapterTest(Base):
    """The real brain_runtime adapter: argv_for keeps the entry, the CLI never sees it."""

    def run_port(self, **entry):
        with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
            return br.build_port(self.config(), str(self.home)).ask("packet", **entry)

    def test_adapter_input_is_identical_with_and_without_entry(self):  # golden at the CLI boundary
        self.assertIs(type(self.run_port()), Reply)
        self.assertIs(type(self.run_port(entry="in:pc:b00t-000000001")), Reply)
        (_, bare), (_, marked) = self.calls
        self.assertEqual(bare["input"], marked["input"])
        self.assertEqual(bare["input"], (  # Base pins the clock
            '{"type": "user", "message": {"role": "user", "content": '
            '"[Yerel saat: 16.12.2026 17:20 Çarşamba UTC+03:00]\\npacket"}}\n').encode("utf-8"))

    def test_hostile_entry_never_reaches_cli_argv_input_or_log(self):  # negative: hostile id
        def check(hostile):
            self.calls.clear()
            with self.assertNoLogs(level="DEBUG"):
                self.assertIs(type(self.run_port(entry=hostile)), Reply)
            (argv, kwargs), = self.calls
            self.assertFalse(any(hostile in a for a in argv))
            self.assertNotIn(hostile.encode("utf-8", "surrogatepass"), kwargs["input"])
            self.assertFalse(any(hostile in v for v in kwargs["env"].values()))
        each(self, HOSTILE_IDS, check)

    def test_argv_for_keeps_the_entry_for_its_runner(self):
        runner, argv_for, _ = br.adapter(self.config(), str(self.home))
        built = dict(zip(argv_for.__code__.co_freevars, (c.cell_contents for c in argv_for.__closure__)))["built"]
        with mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen):
            argv = argv_for(None, None, "in:pc:b00t-000000001")
            self.assertEqual([b[2] for b in built], ["in:pc:b00t-000000001"])
            self.assertEqual(runner(argv, b"packet", 5)[0], 0)
            self.assertEqual(runner(argv_for(None, None), b"packet", 5)[0], 0)  # old two-argument call
        self.assertEqual(len(self.calls), 2)


class OldCallersTest(unittest.TestCase):  # acceptance 1: callers that pass no entry behave as before
    def test_boundary_over_a_one_argument_brain(self):
        class Raw:
            def ask(self, text):
                return "answer"
        self.assertEqual(talk_boundary.Brain(Raw()).ask("q"), talk_boundary.Answer("answer"))

    def test_port_brain_over_a_one_argument_port_still_answers_with_an_entry(self):
        class Port:
            def ask(self, packet):
                return BrainPort(Rig().runner, Rig().argv_for, "t", {}, itertools.count().__next__, 30, 9).ask(packet)
        self.assertEqual(ls._PortBrain(Port()).ask("q", entry="in:pc:x-1"), "ok")
        self.assertEqual(ls._PortBrain(Port()).ask("q"), "ok")

    def test_brain_port_with_a_two_argument_argv_for(self):
        rig = Rig()
        port = BrainPort(rig.runner, lambda session, tools: ["cli"], "t", {}, itertools.count().__next__, 30, 9)
        self.assertIs(type(port.ask("packet")), Reply)
        self.assertEqual(rig.stdins, [b"packet"])


if __name__ == "__main__":
    unittest.main()
