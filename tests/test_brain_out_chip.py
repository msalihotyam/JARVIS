"""BRAINOUTCHIP1: the output root reaches the tool server; written names chip the reply row and end the phone copy.

Temp dirs and fakes only: no model, network, Documents, real home or talk folder; no test opens a written file.
"""

import dataclasses
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import brain_out, brain_port, brain_record, brain_serve, brain_tools, job_sources, studio_xlsx, xlsx_verify
from jarvis import brain_runtime as br
from jarvis import talk_tg_out as out
from jarvis.face import local_service, service_config, service_host, view, wire
from jarvis.face import port as fport
from tests import test_brain_runtime as tbr
from tests import test_brain_serve as tbs
from tests import test_brain_tools as tbt
from tests import test_face_service_host as tsh
from tests import test_talk_tg_out as ttg
from tests.test_face_net_server import Harness, req
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each

ROOT = Path(__file__).resolve().parents[1]
TWO = ("a.md", "b.csv")
BAD_NAMES = ("../x.md", "a/b.md", "a\\b.md", "C:x.md", "C:\\x.md", "a\x01.md", "x" * 120 + ".md", "a.exe", "", 5, None)


def _root(value):
    return type(brain_out.DEFAULT_ROOT)(str(value))


class OutRootTest(unittest.TestCase):
    """The production getter: brain_out.DEFAULT_ROOT unless a guard refuses it; it never makes, lists or opens it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo, self.home = self.tmp / "repo", self.tmp / "service"
        self.repo.mkdir()
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"USERPROFILE": str(self.tmp / "user")})  # never the real home
        env.start()
        self.addCleanup(env.stop)

    def got(self, root):
        with mock.patch.object(brain_out, "DEFAULT_ROOT", _root(root)):
            return job_sources.out_root(str(self.repo), str(self.home))

    def test_a_new_folder_outside_the_guarded_trees_is_accepted_and_not_made(self):
        want = self.tmp / "docs" / "out"
        got = self.got(want)
        self.assertIs(type(got), str)
        self.assertEqual(Path(got), want)
        self.assertFalse((self.tmp / "docs").exists())

    def test_a_guarded_or_uncreatable_root_is_refused(self):
        (self.tmp / "f").write_text("x")
        for root in (self.repo, self.repo / "out", self.repo / "data" / "out", self.home, self.home / "out",
                     self.tmp / "user" / ".jarvis" / "out", self.tmp / "f" / "out"):
            with self.subTest(root=str(root)):
                self.assertIsNone(self.got(root))

    def test_it_never_opens_lists_or_makes_anything(self):
        def no(*_a, **_k):
            raise AssertionError("touched")
        with mock.patch("builtins.open", no), mock.patch.object(os, "listdir", no), \
                mock.patch.object(os, "scandir", no), mock.patch.object(os, "makedirs", no), \
                mock.patch.object(os, "mkdir", no):
            got = self.got(self.tmp / "docs" / "out")
        self.assertIsNotNone(got)

    def test_hostile_roots_never_raise(self):
        each(self, HOSTILE_PATH_PARTS,  # "x" prefix: always under tmp, never a UNC or drive path
             lambda p: self.assertIn(type(self.got(self.tmp / ("x" + str(p)))), (str, type(None))))

    def test_a_protected_out_root_answers_no_output_root_and_the_turn_still_answers(self):
        # BRAINOUTCHIP1RFIX3: no name check here; the serve side drops the root, so the brain still starts.
        for i, root in enumerate((self.tmp / "docs" / "data" / "out", self.tmp / ".git" / "out",
                                  self.tmp / "docs" / ".env", self.tmp / "k" / "a.key")):
            with self.subTest(root=str(root)):
                got = self.got(root)
                self.assertEqual(Path(got), root)
                rec = str(self.tmp / ("r%d.jsonl" % i))
                stdout, err = io.BytesIO(), io.StringIO()
                argv = ["--root", str(self.repo), "--home", str(self.home), "--record", rec, "--out-root", got]
                code = brain_serve.main(argv, stdin=io.BytesIO(tbs.frame(tbs.INIT, tbs.OutRootTests.WRITE)),
                                        stdout=stdout, stderr=err)
                self.assertEqual((code, err.getvalue().count("\n")), (0, 1))
                replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
                self.assertEqual([r["id"] for r in replies], [1, 2])
                self.assertTrue(replies[1]["result"]["isError"])
                self.assertEqual([(r["outcome"], r["reason"]) for r in brain_record.read(rec)],
                                 [("refused", "no_output_root")])
        for made in ("docs", ".git", "k"):
            self.assertFalse((self.tmp / made).exists())

    def test_out_args_only_for_a_nonempty_str(self):
        def boom(_r, _h):
            raise OSError("x")
        self.assertEqual(br._out_args(None, "r", "h"), ())
        self.assertEqual(br._out_args(boom, "r", "h"), ())
        for bad in (None, "", b"x", Path("x"), 3):
            self.assertEqual(br._out_args(lambda _r, _h, v=bad: v, "r", "h"), ())
        self.assertEqual(br._out_args(lambda _r, _h: "X", "r", "h"), ("--out-root", "X"))


class RuntimeOutputsTest(tbr.Base):
    """The runtime reads this turn's landed write_output names from its own record; the text never changes."""

    def setUp(self):
        super().setUp()
        os.environ["USERPROFILE"] = str(self.tmp / "user")  # inside Base's pinned environ: never the real home
        self.write = None

    def fake_run(self, argv, **kwargs):
        if self.write is not None:
            self.write(Path(self.server_args(argv)[8]))
        return super().fake_run(argv, **kwargs)

    def port_with(self, out_root):
        port = br.build_port(self.config(), str(self.home), out_root=out_root)
        patcher = mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        return port

    def ask(self, write, port=None):
        self.write = write
        reply = (port or self.port()).ask(tbr.PACKET)
        self.assertIs(type(reply), brain_port.Reply, reply)
        self.assertEqual(reply.text, "cevap")
        return reply.outputs

    @staticmethod
    def wrote(*calls, tail=b""):
        def write(path):
            w = brain_record.Writer(str(path), clock=lambda: 1.5)
            w.start()
            for tool, outcome, target in calls:
                w(tool, outcome, "", target)
            w.close()
            if tail:
                with open(path, "ab") as f:
                    f.write(tail)
        return write

    def test_two_landed_names_come_back_in_order(self):
        self.assertEqual(self.ask(self.wrote(("write_output", "ok", "a.md"), ("write_output", "ok", "b.csv"))), TWO)

    def test_state_reaches_the_reply(self):
        """XLSXCHECK1: from the real folder through the real tool and record to the reply; fake producer and reader."""
        good, bad = {"sheets": [{"name": "S", "rows": [["a", 1]]}]}, {"sheets": [{"name": "S", "rows": [["a", 2]]}]}
        reads = iter((good, brain_out.Refusal("bad_file"), bad))
        calls = (("a.xlsx", good), ("b.xlsx", good), ("c.xlsx", good), ("d.docx", {}), ("e.md", {}))

        def write(path):
            record = brain_record.Writer(str(path), clock=lambda: 1.5)
            record.start()
            tools = brain_tools.Tools(None, None, None, None, None, writer=brain_out.OutputFolder(str(self.tmp / "o")))
            asked = [tbt.INIT] + [dict(tbt.wcall({"name": n, "kind": os.path.splitext(n)[1], "text": json.dumps(v)}), id=i)
                                  for i, (n, v) in enumerate(calls, 2)]
            brain_tools.serve(io.BytesIO(b"".join(tbt.line(a) for a in asked)), io.BytesIO(), tools, record)
            record.close()
        made = {kind: lambda value: b"PK-made" for kind in (".xlsx", ".docx")}
        with mock.patch.dict(brain_out._PRODUCERS, made), \
                mock.patch.object(studio_xlsx, "load_xlsx", lambda data: next(reads)), \
                mock.patch.object(xlsx_verify, "read_date1904", lambda data: False):
            self.write = write
            reply = self.port().ask(tbr.PACKET)
        self.assertEqual(reply.outputs, ("a.xlsx", "b.xlsx", "d.docx", "e.md"))  # c.xlsx: mismatch, no file
        # OFFICEOUT1: a .docx is read back too; the stand-in bytes cannot be opened, so it is "unverified"
        self.assertEqual(reply.output_states, ("verified", "unverified", "unverified", "unknown"))

    def test_only_valid_landed_names_survive_at_most_ten(self):
        calls = [("write_output", "refused", "r.md"), ("write_output", "ok", "../x.md"),
                 ("write_output", "ok", "C:x.md"), ("write_output", "ok", "a.exe")]
        calls += [("write_output", "ok", f"n{i}.md") for i in range(12)]
        self.assertEqual(self.ask(self.wrote(*calls)), tuple(f"n{i}.md" for i in range(10)))

    def test_a_collision_suffixed_landed_name_comes_back(self):
        calls = (("write_output", "ok", "rapor.md"), ("write_output", "ok", "rapor (2).md"),
                 ("write_output", "ok", "rapor (1).md"), ("write_output", "ok", "rapor (2) (3).md"))
        self.assertEqual(self.ask(self.wrote(*calls)), ("rapor.md", "rapor (2).md"))

    def test_a_bad_or_missing_record_gives_no_names_and_the_turn_is_fine(self):
        for name, write in (("missing", lambda path: None),):
            with self.subTest(name):
                self.assertEqual(self.ask(write), ())

    def test_a_record_nobody_can_read_gives_no_names_and_stops_the_turn(self):
        """BRAINSTOPLATE1: it may hold the row of a security stop, so the turn is a stop, not an answer."""
        deep = deep_json(100)
        deep = deep if type(deep) is bytes else str(deep).encode()
        one = ("write_output", "ok", "a.md")
        for name, write in (("malformed", self.wrote(one, tail=b"{not json\n")),
                            ("deep", self.wrote(one, tail=deep + b"\n")),
                            ("oversize", self.wrote(one, tail=b" " * brain_record.MAX_FILE_BYTES))):
            with self.subTest(name):
                self.write, port = write, self.port()
                got = port.ask(tbr.PACKET)
                self.assertIs(type(got), brain_port.Failure, got)
                self.assertEqual((got.code, port._stop.__self__.stops), ("security_stop", 1))

    def test_argv_carries_the_out_root_only_when_accepted(self):
        want = self.tmp / "docs" / "out"
        for root, expect in ((want, True), (self.repo / "out", False), (self.home / "out", False)):
            with self.subTest(str(root)), mock.patch.object(brain_out, "DEFAULT_ROOT", _root(root)):
                self.ask(None, self.port_with(job_sources.out_root))
                args = self.server_args(self.calls[-1][0])
                self.assertEqual("--out-root" in args, expect)
                if expect:
                    self.assertEqual(args[-2], "--out-root")
                    self.assertEqual(Path(args[-1]), want)
        self.ask(None)
        self.assertNotIn("--out-root", self.server_args(self.calls[-1][0]))
        self.assertFalse((self.tmp / "docs").exists())


class BrainPortOutputsTest(unittest.TestCase):
    def test_valid_names_in_order_at_most_ten(self):
        self.assertEqual(brain_port._outputs(TWO), TWO)
        self.assertEqual(brain_port._outputs(("a.md", "../b.md", "c.csv")), ("a.md", "c.csv"))
        self.assertEqual(brain_port._outputs(tuple(f"n{i}.md" for i in range(12))), tuple(f"n{i}.md" for i in range(10)))
        for bad in ("a.md", None, 3, {"a.md": 1}):
            self.assertEqual(brain_port._outputs(bad), ())

    def test_a_path_drive_control_or_long_name_is_dropped(self):
        each(self, BAD_NAMES, lambda n: self.assertEqual(brain_port._outputs((n,)), ()))

    def test_a_collision_suffixed_name_is_kept_whole(self):
        # BRAINOUTCHIP1R-PSFIX3 (CDX F1): brain_out.write lands "rapor (2).md" when "rapor.md" is taken
        ok = ("rapor (2).md", "a (10).csv", "b (99).html", "ç ş (2).svg", "x  (2).md", "y" * 93 + " (2).md")
        each(self, ok, lambda n: self.assertEqual(brain_port._outputs(("rapor.md", n)), ("rapor.md", n)))

    def test_a_suffix_write_never_makes_is_dropped(self):
        bad = ("rapor (1).md", "rapor (100).md", "rapor (0).md", "rapor (02).md", "rapor (x).md", "rapor (2) (3).md",
               "rapor (٢).md", "rapor(2).md", "rapor (2)b.md", "rapor (2.md", "rapor 2).md", "rapor (2).MD",
               " (2).md", "(2).md", "CON (2).md", "../a (2).md", "a\\b (2).md", "C:a (2).md", "a\x01 (2).md",
               "rapor (2) .md", "rapor (2)\n.md", "y" * 94 + " (2).md", "rapor (2).exe", "rapor (-2).md")
        each(self, bad, lambda n: self.assertEqual(brain_port._outputs((n,)), ()))

    def test_names_the_real_folder_lands_twice_both_survive(self):
        with tempfile.TemporaryDirectory() as root:
            folder = brain_out.OutputFolder(root)
            names = tuple(folder.write("rapor.md", ".md", "x") for _ in range(3))
            self.assertEqual(names, ("rapor.md", "rapor (2).md", "rapor (3).md"))
            self.assertEqual(brain_port._outputs(names), names)

    def test_hostile_names_never_raise_and_never_keep_a_path(self):
        def check(t):
            got = brain_port._outputs((t,))
            self.assertIn(got, ((), (t,)))
            for n in got:
                self.assertFalse(set(n) & set("/\\:"))
        each(self, HOSTILE_TEXT, check)
        each(self, HOSTILE_PATH_PARTS, lambda p: check(str(p) + ".md"))


class Port:
    def __init__(self, outputs):
        self.outputs, self.entries = outputs, []

    def ask(self, text, entry=""):
        self.entries.append(entry)
        return brain_port.Reply("pong", False, None, outputs=self.outputs)


class PortBrainTest(unittest.TestCase):
    def test_a_pc_turn_keeps_its_names_under_the_reply_key(self):
        pb = local_service._PortBrain(Port(TWO))
        self.assertEqual(pb.ask("x", entry="in:pc:7"), "pong")
        self.assertEqual(pb.outputs_for("reply:7"), TWO)
        for key in ("reply:8", "in:pc:7", None, 7):
            self.assertEqual(pb.outputs_for(key), ())

    def test_no_names_or_no_pc_entry_keeps_nothing(self):
        for outputs, entry in (((), "in:pc:1"), (TWO, ""), (TWO, "in:tg:1"), (list(TWO), "in:pc:1")):
            pb = local_service._PortBrain(Port(outputs))
            self.assertEqual(pb.ask("x", entry=entry), "pong")
            self.assertEqual(pb._outputs, {})

    def test_outputs_race_many_threads(self):
        pb = local_service._PortBrain(Port(("a.md",)))
        errors, start = [], threading.Barrier(16)

        def run(i):
            try:
                start.wait()
                for j in range(40):
                    self.assertEqual(pb.ask("x", entry=f"in:pc:{i}-{j}"), "pong")
                    self.assertIn(pb.outputs_for(f"reply:{i}-{j}"), (("a.md",), ()))
            except Exception as exc:  # noqa: BLE001 - collected and asserted below
                errors.append(exc)
        threads = [threading.Thread(target=run, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        self.assertLessEqual(len(pb._outputs), 256)

    def test_only_whole_and_known_states_are_kept(self):
        """XLSXLABEL1: anything but one closed-list string per file keeps the files and no state."""
        class Text(str):
            pass

        names = ("a.xlsx", "b.xlsx")
        whole = (["verified", "verified"], ("verified",), ("verified",) * 3, "verified", None, 7, {}, ())
        for states in whole:
            with self.subTest(states=str(states)[:80]):
                pb = local_service._PortBrain(Port(names))
                pb._keep("in:pc:x", names, states)
                self.assertIs(pb.outputs_for("reply:x"), names)
                self.assertEqual(pb.output_states("reply:x", names), ())
        for odd in ("unknown", "VERIFIED", "", None, 1, 1.5, ["verified"], {}, Text("verified"), "x" * 5000):
            with self.subTest(odd=str(odd)[:80]):
                pb = local_service._PortBrain(Port(names))
                pb._keep("in:pc:x", names, (odd, "unverified"))
                kept = pb.output_states("reply:x", names)
                self.assertEqual(kept, ("", "unverified"))
                self.assertEqual([type(v) for v in kept], [str, str])

    def test_a_state_is_read_only_beside_its_own_files(self):
        """XLSXLABEL1: an equal tuple of another turn, an odd key or a key never kept gives no state."""
        names = tuple(["a.xlsx"])
        pb = local_service._PortBrain(Port(names))
        pb._keep("in:pc:x", names, ("verified",))
        self.assertEqual(pb.output_states("reply:x", names), ("verified",))
        for other in (tuple(["a.xlsx"]), ("b.xlsx",), ["a.xlsx"], (), None):
            with self.subTest(other=str(other)[:80]):
                self.assertEqual(pb.output_states("reply:x", other), ())
        for key in ("reply:y", "", None, 3, [], {}, ("reply:x",)):
            with self.subTest(key=str(key)[:80]):
                self.assertEqual(pb.output_states(key, names), ())

    def test_states_and_names_stay_together_under_threads(self):
        """XLSXLABEL1, C12: the same turn kept again and again never pairs one answer's files with another's states."""
        good, bad = (tuple(["a.xlsx", "b.xlsx"]), ("verified",) * 2), (tuple(["c.xlsx"]), ("unverified",))
        pb, gate, errors = local_service._PortBrain(Port(())), threading.Barrier(16), []

        def work(i):
            try:
                gate.wait(30)
                for _ in range(200):
                    if i % 2:
                        pb._keep("in:pc:x", *(good if i % 4 == 1 else bad))
                        continue
                    names = pb.outputs_for("reply:x")
                    states = pb.output_states("reply:x", names)
                    want = good[1] if names is good[0] else bad[1]
                    if states and states != want:
                        errors.append("mixed")
            except Exception as exc:  # noqa: BLE001 - the test reads the type below
                errors.append(type(exc).__name__)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])


class OutBrain(tsh.Brain):
    OUT = TWO

    def ask(self, text, entry=""):
        got = super().ask(text)
        return dataclasses.replace(got, outputs=self.OUT) if type(got) is brain_port.Reply else got


class NoOutBrain(OutBrain):
    OUT = ()


SUFFIXED = ("rapor.md", "rapor (2).md")


class SuffixBrain(OutBrain):
    OUT = brain_port._outputs(SUFFIXED)  # the names the real port lets through (BRAINOUTCHIP1R-PSFIX3)


class BookBrain(OutBrain):
    """XLSXLABEL1: three workbooks with each state and one other file whose state is never shown."""
    OUT = ("a.xlsx", "b.xlsx", "c.xlsx", "d.md")

    def ask(self, text, entry=""):
        got = super().ask(text, entry)
        states = (brain_port.VERIFIED, brain_port.UNVERIFIED, brain_port.UNKNOWN, brain_port.VERIFIED)
        return dataclasses.replace(got, output_states=states) if type(got) is brain_port.Reply else got


class TurnBrain(OutBrain):
    """XLSXPHONE1: each turn writes a workbook named after its question, with that question's own state."""

    def ask(self, text, entry=""):
        got, state = super().ask(text, entry), {"bir": brain_port.VERIFIED, "iki": brain_port.UNVERIFIED}.get(text, brain_port.UNKNOWN)
        return dataclasses.replace(got, outputs=(text + ".xlsx",), output_states=(state,))


class _Drawn:
    """Wraps the host's view push: each drawn view notifies a Condition, so the test waits on events, not time."""

    def __init__(self, inner, cond):
        self.inner, self.cond = inner, cond

    def show(self, model):
        self.inner.show(model)
        with self.cond:
            self.cond.notify_all()


class ServiceHostChipTest(unittest.TestCase):
    """K69 / C12b: service_host.build with a fake brain whose turn wrote files; the reply row's chips in the
    local window (port.LOCAL_DEVICE) and a paired remote (net_server Harness, FakeConn, no socket).

    DECISION (BRAINOUTCHIP1R-PSFIX): a brain-output chip keeps origin "" - port.CHIP_ORIGINS defines "" as
    "no attachment behind the chip", which is what a written output name is; no attachment id, no phone state."""

    def round_trip(self, brain, **more):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ticks, cond = [1000.0], threading.Condition()

        def clock():
            ticks[0] += 0.01
            return ticks[0]

        def service(*a, view, **k):
            return local_service.LocalService(*a, view=_Drawn(view, cond), **k)

        def serve(*_a, **_k):
            listening = threading.Event()
            listening.set()
            return NS(listening=listening, stop=lambda *_a: "stopped")
        store = NS(load=lambda *_a: fport.Refusal("missing"), load_address=lambda *_a: fport.Refusal("missing"),
                   save=lambda *_a: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": brain, "clock": clock, "wall": lambda: 1_700_000_000,
                 "service": service, "serve": serve, "server_options": {},
                 "dictation": tsh._no_home_dictation, "tts": tsh._no_tts, **more}
        config = service_config.ServiceConfig(telegram_enabled="telegram" in more)
        host = service_host.build(Path(tmp.name), config, parts)
        self.assertIsNone(host.start())
        self.addCleanup(host.stop, 5.0)
        svc = host._service
        self.assertIs(type(svc.send({"name": "send_text", "text": "hi"}, device=fport.LOCAL_DEVICE)), fport.Command)

        def pong(view):
            return [r for r in view.rows if r.text == "pong"]
        with cond:  # event-driven: every draw notifies; the timeout is only a hang guard, never asserted on
            self.assertTrue(cond.wait_for(lambda: pong(svc.view(fport.LOCAL_DEVICE)), 60))
        local = pong(svc.view(fport.LOCAL_DEVICE))
        h = Harness(self, service=svc)
        _dev, key = h.pair("remote")
        status, body = h.ask(req("GET", "/view?since=0", key=key))
        self.assertEqual(status, 200)
        remote = pong(wire.decode_view(body)[2])
        self.assertEqual((len(local), len(remote)), (1, 1))
        return host, remote[0], local[0]

    def test_written_files_chip_the_reply_row_in_the_local_and_remote_views(self):
        host, remote, local = self.round_trip(OutBrain)
        want = [("a.md", "file", None, "", "", ""), ("b.csv", "file", None, "", "", "")]
        for name, row in (("remote", remote), ("local", local)):
            with self.subTest(view=name):
                self.assertEqual([(c.name, c.kind, c.size, c.origin, c.attachment_id, c.phone) for c in row.chips],
                                 want)
                self.assertTrue(all(c.origin in fport.CHIP_ORIGINS for c in row.chips))
        self.assertEqual(host._names(local.entry_id), TWO)

    def test_without_outputs_the_view_is_unchanged(self):
        host, remote, local = self.round_trip(NoOutBrain)
        self.assertEqual((tuple(remote.chips), tuple(local.chips)), ((), ()))
        self.assertEqual(host._names(local.entry_id), ())

    def test_a_collision_suffixed_file_chips_the_reply_row_in_both_views(self):
        host, remote, local = self.round_trip(SuffixBrain)
        for name, row in (("remote", remote), ("local", local)):
            with self.subTest(view=name):
                self.assertEqual([c.name for c in row.chips], list(SUFFIXED))
        self.assertEqual(host._names(local.entry_id), SUFFIXED)

    def test_state_visible_through_service_host_build(self):
        _host, remote_row, local_row = self.round_trip(BookBrain)
        for row in (remote_row, local_row):
            self.assertEqual([c.name for c in row.chips], list(BookBrain.OUT))
            self.assertEqual([c.state for c in row.chips], ["verified", "unverified", "", ""])
            self.assertEqual([view.chip_dict(c).get("stateLabel") for c in row.chips],
                             ["doğrulandı", "üretildi, doğrulanmadı", "bilinmiyor", None])


    def phone(self):
        """(extra parts, the texts sent, its Condition): the host's real phone step over a client that records."""
        sent, cond, records = [], threading.Condition(), {}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        def call(_method, body):
            with cond:
                sent.append(body.get("text"))
                cond.notify_all()
            return ttg.Ok({})

        def append(key, line):
            with cond:
                return "exists" if records.setdefault(key, line) is not line else "ok"
        tg = {"client": NS(call=call, upload=lambda *_a: ttg.Ok({})), "chat_id": 4242, "redact": ttg.redact,
              "tg_inbox": NS(take=lambda _n: [], ack=lambda _h: True),
              "delivery_log": NS(append=append, read=lambda *_a: [dict(r) for r in list(records.values())])}
        return {"telegram": lambda *_a: tg, "phone_interval": 0.01, "out_root": lambda *_a: tmp.name}, sent, cond

    def test_the_phone_line_carries_the_state_the_windows_show(self):
        """XLSXPHONE1, C12b: one turn on service_host.build; local and remote chips and the phone copy agree."""
        more, sent, cond = self.phone()
        _host, remote_row, local_row = self.round_trip(BookBrain, **more)
        with cond:
            self.assertTrue(cond.wait_for(lambda: sent, 60))
        self.assertEqual(sent[0], "pong\nDosya: a[.]xlsx (doğrulandı), b[.]xlsx (üretildi, doğrulanmadı), "
                                  "c[.]xlsx (bilinmiyor), d[.]md")
        for row in (remote_row, local_row):
            self.assertEqual([view.chip_dict(c).get("stateLabel") for c in row.chips],
                             ["doğrulandı", "üretildi, doğrulanmadı", "bilinmiyor", None])

    def test_a_brain_without_states_leaves_the_phone_line_as_it_was(self):
        more, sent, cond = self.phone()
        host, _remote, local = self.round_trip(OutBrain, **more)
        with cond:
            self.assertTrue(cond.wait_for(lambda: sent, 60))
        self.assertEqual(sent[0], "pong\nDosya: a[.]md, b[.]csv")
        self.assertEqual(host._states(local.entry_id, ("a.md", "b.csv")), ())  # equal, but not that turn's own tuple
        host._port_brain = None
        self.assertEqual(host._states(local.entry_id, TWO), ())

    def test_race_two_devices_ask_and_each_line_keeps_its_own_state(self):
        """CK10: the PC's window and a paired phone ask at once; no line shows the other turn's state."""
        more, sent, cond = self.phone()
        host, _remote, _local = self.round_trip(TurnBrain, **more)
        h, gate = Harness(self, service=host._service), threading.Barrier(2)
        _dev, key = h.pair("phone")

        def local(text):
            gate.wait(60)
            host._service.send({"name": "send_text", "text": text}, device=fport.LOCAL_DEVICE)

        def remote(text):
            gate.wait(60)
            h.ask(req("POST", "/command", wire.encode_command(fport.Command("send_text", text=text)), key=key))
        threads = [threading.Thread(target=local, args=("bir",)), threading.Thread(target=remote, args=("iki",))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        with cond:
            self.assertTrue(cond.wait_for(lambda: len(sent) >= 3, 60), sent)
        self.assertEqual(sorted(sent), ["pong\nDosya: bir[.]xlsx (doğrulandı)", "pong\nDosya: hi[.]xlsx (bilinmiyor)",
                                        "pong\nDosya: iki[.]xlsx (üretildi, doğrulanmadı)"])


class PhoneTest(unittest.TestCase):
    """The phone copy's last line names the written files (names only); without names the copy is unchanged."""

    def send(self, redact=ttg.clean, text="cevap", **kw):
        log, client, _ = ttg.ports()
        out.step([ttg.reply(1, text)], log, client, ttg.Clock(), ttg.S, redact=redact, **kw)
        return client.calls, log.lines

    def test_the_last_line_names_the_files_only(self):
        calls, _ = self.send(names=lambda key: TWO if key == "reply:r1" else ())
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["text"], "cevap\nDosya: a[.]md, b[.]csv")

    def test_a_collision_suffixed_name_reaches_the_names_line(self):
        calls, _ = self.send(redact=ttg.redact, names=lambda key: brain_port._outputs(SUFFIXED))
        self.assertEqual([c[1]["text"] for c in calls], ["cevap\nDosya: rapor[.]md, rapor (2)[.]md"])

    def test_with_the_real_filter_the_copy_is_the_reply_plus_one_names_line(self):
        plain, _ = self.send(redact=ttg.redact)
        calls, _ = self.send(redact=ttg.redact, names=lambda key: TWO)
        self.assertEqual([c[1]["text"] for c in plain], ["cevap"])
        self.assertEqual([c[1]["text"] for c in calls], ["cevap\nDosya: a[.]md, b[.]csv"])

    def test_a_withheld_reply_sends_none_of_its_text_or_the_names_with_the_real_filter(self):
        probes = [(label, text) for label, text, _ in ttg.LEAK_PROBES] + list(ttg.SHAPES)
        for label, text in probes:
            with self.subTest(label=label):
                base = self.send(redact=ttg.redact, text=text)
                self.assertEqual(self.send(redact=ttg.redact, text=text, names=lambda key: TWO), base)
                self.assertEqual([c[1]["text"] for c in base[0]], [out.HELD_LINE])

    def test_a_names_line_the_real_filter_flags_leaves_the_plain_reply(self):
        # the dotted ones are flagged only before the "[.]" defang (F2 review hits)
        for name in ("ghp_abcdefghijklmnop1234.txt", "api.key=Sup3rS3cretValue9", "private.key=Sup3rS3cret9",
                     "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghijklmnop"):
            with self.subTest(name=name):
                calls, _ = self.send(redact=ttg.redact, names=lambda key: (name,))
                self.assertEqual([c[1]["text"] for c in calls], ["cevap"])

    def test_look_alike_slash_or_colon_names_leave_the_plain_reply(self):
        for name in ("∕etc∕passwd", "C꞉⁄Users⁄x", "a／b.md", "a∶b.md"):
            with self.subTest(name=name):
                calls, _ = self.send(names=lambda key: (name,))
                self.assertEqual([c[1]["text"] for c in calls], ["cevap"])

    def test_a_held_reply_sends_only_the_fixed_line_with_or_without_names(self):
        def held(text):
            return type("R", (), {"flagged": "cevap" in text})()
        base = self.send(redact=held)
        self.assertEqual([c[1]["text"] for c in base[0]], [out.HELD_LINE])
        self.assertEqual(self.send(redact=held, names=lambda key: TWO), base)

    def test_a_flagged_or_refused_names_line_never_silences_the_reply(self):
        base = self.send()

        def names_flagged(text):
            return type("R", (), {"flagged": "Dosya" in text})()
        calls, _ = self.send(redact=names_flagged, names=lambda key: TWO)
        self.assertEqual([c[1]["text"] for c in calls], ["cevap"])
        for name in ("evil．com", "t。me", "a․md"):  # guard-refused even defanged
            with self.subTest(name=name):
                self.assertEqual(self.send(names=lambda key, n=name: (n,)), base)

    def test_a_long_reply_keeps_the_names_on_its_last_message(self):
        calls, _ = self.send(text="x " * 4000, names=lambda key: TWO)
        self.assertGreater(len(calls), 1)
        self.assertTrue(calls[-1][1]["text"].endswith("\nDosya: a[.]md, b[.]csv"))
        self.assertNotIn("Dosya", "".join(c[1]["text"] for c in calls[:-1]))

    def test_a_held_verdict_is_final_even_if_a_later_scan_says_clean(self):
        def first_only(flag_on):
            seen = []

            def redact(text):
                seen.append(text)
                return type("R", (), {"flagged": len(seen) in flag_on})()
            return redact
        calls, _ = self.send(redact=first_only({1}), names=lambda key: TWO)
        self.assertEqual([c[1]["text"] for c in calls], [out.HELD_LINE])
        calls, _ = self.send(redact=first_only({3}), names=lambda key: TWO)
        self.assertEqual([c[1]["text"] for c in calls], ["cevap"])

    def test_a_raising_flag_on_the_names_line_still_sends_the_reply(self):
        def redact(text):
            class R:
                @property
                def flagged(self):
                    if "Dosya" in text:
                        raise ValueError("x")
                    return False
            return R()
        calls, _ = self.send(redact=redact, names=lambda key: TWO)
        self.assertEqual([c[1]["text"] for c in calls], ["cevap"])

    def test_names_never_split_or_add_a_message(self):
        for n in (3980, 3995):
            with self.subTest(n=n):
                base = self.send(text="x" * n)
                self.assertEqual(self.send(text="x" * n, names=lambda key: TWO), base)

    def test_without_valid_names_the_copy_is_byte_identical(self):
        base = self.send()

        def boom(_key):
            raise OSError("x")
        for names in (None, boom, lambda key: (), lambda key: None, lambda key: list(TWO), lambda key: "a.md",
                      lambda key: tuple(f"n{i}.md" for i in range(6)), lambda key: ("..",), lambda key: (" a.md",),
                      *[lambda key, n=n: (n,) for n in BAD_NAMES[:7]]):
            with self.subTest(names=names):
                self.assertEqual(self.send(names=names), base)

    def test_hostile_names_never_add_a_path_or_break_the_copy(self):
        def check(t):
            calls, _ = self.send(names=lambda key: (t,))
            text = calls[0][1]["text"]
            self.assertTrue(text == "cevap" or text.startswith("cevap\nDosya: ") and text.count("\n") == 1, text)
            if text != "cevap":
                self.assertFalse(set(str(t)) & set("/\\:"))
        each(self, HOSTILE_TEXT, check)


class StaticTest(unittest.TestCase):
    def test_the_service_never_names_the_output_root(self):
        for mod in (local_service, service_host):
            src = Path(mod.__file__).read_text(encoding="utf-8")
            self.assertNotIn("DEFAULT_ROOT", src)
            self.assertNotIn("brain_out", src)

    def test_the_canary_never_passes_an_out_root(self):
        src = (ROOT / "jarvis" / "brain_canary.py").read_text(encoding="utf-8")
        self.assertNotIn("out_root", src)
        self.assertNotIn("--out-root", src)

    def test_this_file_avoids_retired_names(self):
        src = Path(__file__).read_text(encoding="utf-8")
        self.assertNotIn("brain_" + "fs", src)
        self.assertNotIn("talk_" + "card", src)


if __name__ == "__main__":
    unittest.main()
