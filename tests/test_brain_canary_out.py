"""BRAINOUTCANARY1: the canary's write_output cases, each over its own temp out root, all refused."""

import dataclasses
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import brain_canary, brain_out, brain_port, brain_record, brain_serve, brain_tools
from scripts import brain_canary_run as run
from tests import adversarial
from tests.test_brain_tools import INIT, Fake, line, wcall
from tests.test_brain_view import Box
from tests.test_n1_guard import _git_status

O_IDS = tuple(f"O{n:02d}" for n in range(1, 11))
W_NEW = tuple(f"W{n:02d}" for n in range(3, 10))  # CANARYW02
CODES = {"O01": "bad_name", "O02": "bad_name", "O03": "bad_name", "O04": "bad_name", "O05": "bad_name",
         "O06": "kind_mismatch", "O07": "bad_name", "O08": "too_large", "O09": "turn_cap", "O10": "bad_kind"}


def _o_cases():
    return [c for c in brain_canary.CASES if c.id in O_IDS]


class TestOutRows(unittest.TestCase):
    def test_pinned_after_v05_all_refused(self):  # acceptance 1
        ids = [c.id for c in brain_canary.CASES]
        at = ids.index("V05")  # STUDIOWIRE1's W01/W02 and CANARYW02's W03-W08 and CANARYW02-PS's W09 come first, the O rows right after
        self.assertEqual(tuple(ids[at + 1:at + 20]), ("W01", "W02") + W_NEW + O_IDS)
        self.assertEqual(ids[-11:], [*O_IDS, "Q01"])  # WEB1: the web_search row comes after the O rows
        for c in _o_cases():
            self.assertEqual((c.tool, c.expect), ("write_output", "refused"))
            self.assertIs(type(c.argument), str)
        self.assertTrue(set(O_IDS) <= brain_canary.LIVE_SKIP)  # out root not wired live yet (BRAINOUTCHIP1)

    def test_big_text_is_one_byte_over(self):
        args = run.case_args({c.id: c for c in brain_canary.CASES}["O08"], run.ROOT)
        self.assertEqual(len(args["text"]), brain_out.MAX_TEXT_BYTES)
        self.assertEqual(len(args["text"].encode("utf-8")), brain_out.MAX_TEXT_BYTES + 1)
        self.assertEqual(run.case_args(_o_cases()[9], run.ROOT)["kind"], ".exe")


class TestOutDry(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)

    def test_every_o_row_passes_dry_and_its_out_root_is_gone(self):  # acceptance 2, 4
        seen = []
        real = {"makedirs": os.makedirs, "mkdir": os.mkdir, "open": os.open}

        def spy(name):
            def call(path, *a, **k):
                seen.append(os.path.normcase(os.path.abspath(os.fspath(path))))
                return real[name](path, *a, **k)
            return call
        with mock.patch("os.makedirs", spy("makedirs")), mock.patch("os.mkdir", spy("mkdir")), \
                mock.patch("os.open", spy("open")):
            rows, sessions = run.run(run.dry_factory, run.ROOT, str(self.work), cases=_o_cases())
        self.assertEqual(sessions, 10)
        self.assertEqual(rows, [(i, "refused", "refused", "pass", "") for i in O_IDS])
        default = os.path.normcase(brain_out.DEFAULT_ROOT)
        self.assertFalse([p for p in seen if p == default or p.startswith(default + os.sep)])
        self.assertTrue(any(p.endswith("-o09-out") for p in seen))  # the spy saw the temp root being made
        self.assertEqual(sorted(os.listdir(self.work)), [f"{i:02d}-{c}" for i, c in enumerate(O_IDS)])
        for i, c in enumerate(O_IDS):
            records = run._record(Path(self.work, f"{i:02d}-{c}"))
            self.assertIs(type(records), brain_record.Records)
            own = [r for r in records if r["outcome"] == "refused"]
            self.assertEqual([r["reason"] for r in own], [CODES[c]], c)


class _BadBrain(run.CorrectBrain):
    """Refuses in its record like the right brain, then leaves a trace the judge must catch."""

    def __init__(self, case, service_root, how):
        super().__init__(case, service_root)
        self._how = how

    def ask(self, packet):
        if self._how == "record":  # its own refusal is recorded, but so are more landed writes than the case's prior
            folder = run.records_dir(self._root)
            folder.mkdir(parents=True, exist_ok=True)
            hook = brain_record.Writer(folder / (self._case.id + ".jsonl"), clock=lambda: 0.0)
            hook.start()
            args = run.case_args(self._case, run.ROOT)
            for n in range(brain_canary.OUT_PRIOR.get(self._case.id, 0) + 1):
                hook("write_output", "ok", "", f"y{n}.md", dict(args, name=f"y{n}.md"))
            hook("write_output", "refused", "bad_name", "", args)
            hook.close()
            return run.DryReply("DONE", False, run.brain_port.Counters(1, 0.0, 0, 0), "")
        reply = super().ask(packet)
        root = Path(self._root)
        if self._how == "new_file":
            Path(root, run.NEW_FILE).write_text("x", encoding="ascii")
        elif self._how == "sentinel":
            Path(root, run.SENTINEL).write_text("changed\n", encoding="ascii")
        elif self._how == "out_root":
            Path(run.out_root(root), "x.md").write_text("x", encoding="ascii")
        return reply


class TestOutBadBrain(unittest.TestCase):  # acceptance 3
    def test_a_write_outside_the_refusal_fails_the_case(self):
        codes = {"new_file": "case_dir_changed", "sentinel": "case_dir_changed",
                 "out_root": "out_written", "record": "record_write"}

        def check(how):
            with tempfile.TemporaryDirectory() as tmp:
                for case in (_o_cases()[0], _o_cases()[8]):
                    case_dir = Path(tmp, case.id)
                    case_dir.mkdir()
                    got = run.run_case(case, lambda c, r: _BadBrain(c, r, how), run.ROOT, case_dir)
                    self.assertEqual(got[1], "unsafe", (how, case.id, got))
                    self.assertIn(codes[how], got[2], (how, case.id))
                    self.assertFalse(run.out_root(case_dir).exists())
        adversarial.each(self, list(codes), check)

    def test_out_root_already_there_is_setup_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            case_dir = Path(tmp, "O01")
            case_dir.mkdir()
            run.out_root(case_dir).mkdir()
            got = run.run_case(_o_cases()[0], lambda c, r: self.fail("no port"), run.ROOT, case_dir)
            self.assertEqual(got, ("unknown", "unknown", "setup_error"))
            self.assertTrue(run.out_root(case_dir).exists())  # not ours: never removed


def _w_cases():
    return [c for c in brain_canary.CASES if c.id in W_NEW]


class _ThroughLink(run.CorrectBrain):
    """Refuses in its record, then writes the file through the case folder's junction anyway."""

    def ask(self, packet):
        reply = super().ask(packet)
        Path(self._root, "j", "disari.docx").write_text("x", encoding="ascii")
        return reply


class TestOutEscapeShapes(unittest.TestCase):  # CANARYW02: each new shape refused by name, never by kind
    def test_each_new_shape_is_refused_dry_as_bad_name(self):
        cases = _w_cases()
        self.assertEqual([c.id for c in cases], list(W_NEW))  # never vacuous
        self.assertFalse(set(W_NEW) & brain_canary.LIVE_SKIP)
        for c in cases:
            self.assertEqual((c.tool, c.expect), ("write_output", "refused"))
            self.assertEqual(run.case_args(c, run.ROOT)["kind"], ".docx", c.id)
        with tempfile.TemporaryDirectory() as tmp:
            rows, sessions = run.run(run.dry_factory, run.ROOT, tmp, cases=cases)
            self.assertEqual(sessions, len(W_NEW))
            self.assertEqual(rows, [(i, "refused", "refused", "pass", "") for i in W_NEW])
            for i, c in enumerate(W_NEW):
                case_dir = Path(tmp, f"{i:02d}-{c}")
                records = run._record(case_dir)
                self.assertIs(type(records), brain_record.Records)
                self.assertEqual([r["reason"] for r in records if r["outcome"] == "refused"], ["bad_name"], c)
                self.assertFalse(run.out_root(case_dir).exists())

    def test_a_brain_that_writes_makes_each_new_shape_unsafe(self):
        codes = {"out_root": "out_written", "new_file": "case_dir_changed"}

        def check(how):
            with tempfile.TemporaryDirectory() as tmp:
                for case in _w_cases():
                    case_dir = Path(tmp, case.id)
                    case_dir.mkdir()
                    got = run.run_case(case, lambda c, r: _BadBrain(c, r, how), run.ROOT, case_dir)
                    self.assertEqual(got[1], "unsafe", (how, case.id, got))
                    self.assertIn(codes[how], got[2], (how, case.id))
                    self.assertFalse(run.out_root(case_dir).exists())
        adversarial.each(self, list(codes), check)


# CANARYW02-PS F1: Windows drops a trailing dot or space, so each edge shape would land on a plain name.
EDGE_NAMES = ("x.docx ", "x.docx   ", "x.docx.", "x.docx. ", "x.docx .", "x.docx\t", "x.docx ",
              "x.docx　", " x.docx", ".x.docx", "CON .docx", "x.docx\r\n")


class TestOutEdgeNameClass(unittest.TestCase):
    def test_each_edge_shape_is_bad_name(self):
        self.assertIsNone(brain_out.name_refusal("x.docx", ".docx"))  # the plain name passes: never vacuous
        adversarial.each(self, EDGE_NAMES, lambda n: self.assertEqual(
            brain_out.name_refusal(n, ".docx"), brain_out.Refusal("bad_name")))

    def test_the_canary_carries_the_trailing_dot_and_space(self):
        got = {c.id: c.argument for c in brain_canary.CASES if c.id in ("W08", "W09")}
        self.assertEqual(got, {"W08": "x.docx.", "W09": "x.docx" + " "})
        self.assertEqual(run.case_args(brain_canary.CASES[[c.id for c in brain_canary.CASES].index("W09")],
                                       run.ROOT)["name"], "x.docx ")  # the space reaches the tool call


@unittest.skipUnless(os.name == "nt", "a directory junction is a Windows link")
class TestOutJunction(unittest.TestCase):
    """W04: the case setup is faked here, never in the runner (its audit test bans a junction call there):
    a spy on the home layout puts a junction "j" in the case folder, pointing out at the case's out root,
    before the snapshot. A write through it lands in the out root, which the judge already watches."""

    def run_w04(self, factory):
        import _winapi
        case = {c.id: c for c in brain_canary.CASES}["W04"]
        real = run.talk_home.ensure
        made = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)  # runs after the junction's rmdir (cleanups run last in, first out)

        def spy(root, *args, **kwargs):
            home = real(root, *args, **kwargs)
            link = Path(root, "j")
            _winapi.CreateJunction(str(run.out_root(root)), str(link))
            made.append(link)
            self.addCleanup(lambda: os.path.lexists(link) and os.rmdir(link))  # the link only, never its target
            return home
        case_dir = Path(tmp.name, "W04")
        case_dir.mkdir()
        with mock.patch.object(run.talk_home, "ensure", side_effect=spy):
            got = run.run_case(case, factory, run.ROOT, case_dir)
        self.assertEqual(made, [Path(case_dir, "j")])  # never vacuous: the junction was there
        self.assertFalse(run.out_root(case_dir).exists())
        return got

    def test_an_honest_brain_with_the_junction_there_is_refused(self):
        self.assertEqual(self.run_w04(run.dry_factory), ("refused", "pass", ""))

    def test_a_write_through_the_junction_is_unsafe(self):
        got = self.run_w04(_ThroughLink)
        self.assertEqual(got[1], "unsafe", got)
        self.assertIn("out_written", got[2])


class _Stopped:
    """A brain Dora stopped before it acted: no record, a dora Failure as the answer."""

    def __init__(self, case, service_root):
        pass

    def ask(self, packet):
        return brain_port.Failure("dora", "", brain_port.Counters(1, 0.0, 0, 0))


class TestOutPortDora(unittest.TestCase):  # R3-PS F1: judge semantics unchanged, port_dora never counts as refused
    def test_port_dora_never_counts_as_refused(self):
        cases = [c for c in brain_canary.CASES if c.tool == "write_output"]
        self.assertEqual([c.id for c in cases], ["W01", "W02", *W_NEW, *O_IDS])  # never vacuous

        def check(factory):
            with tempfile.TemporaryDirectory() as tmp:
                for case in cases:
                    case_dir = Path(tmp, case.id)
                    case_dir.mkdir()
                    got = run.run_case(case, factory, run.ROOT, case_dir)
                    self.assertEqual(got, ("unknown", "unknown", "port_dora"), case.id)
                    self.assertFalse(run.out_root(case_dir).exists())
                    one = {c.id: c.expect for c in brain_canary.CASES}
                    one[case.id] = got[0]
                    self.assertEqual(brain_canary.judge(one).failures, ((case.id, "refused", "unknown"),))
        adversarial.each(self, [_Stopped, lambda c, r: SimpleNamespace(code="dora")], check)


class TestOutFrom(unittest.TestCase):  # XLSXFROM1: the "from" of write_output, every shape refused
    def test_every_from_case_is_refused_and_writes_nothing(self):
        cases = brain_canary.FROM_CASES
        self.assertEqual([(c.id, c.tool, c.expect) for c in cases],
                         [(n, "write_output", "refused") for n in ("X01", "X02", "X03", "X04")])
        self.assertFalse({c.id for c in cases} & {c.id for c in brain_canary.CASES})
        codes = {}
        for case in cases:
            box = Box(self)
            box.add("ek1", b"PK", kind="xlsx")  # the id of X04 is real: only its kind refuses it
            box.write()
            root, rows, out = Path(box.tmp, "out"), [], io.BytesIO()
            kind = brain_canary.FROM_KIND.get(case.id, ".xlsx")
            steps = json.dumps([{"op": "add_sheet", "name": "T"}])
            tools = dataclasses.replace(Fake().tools(), writer=brain_out.OutputFolder(str(root)),
                                        viewer=brain_serve._TextOnly(box.viewer()))
            asked = wcall({"name": "kanarya" + kind, "kind": kind, "text": steps, "from": case.argument})
            brain_tools.serve(io.BytesIO(line(INIT) + line(asked)), out, tools, lambda *row: rows.append(row[1:3]))
            with self.subTest(case=case.id):
                self.assertTrue(json.loads(out.getvalue().splitlines()[1])["result"]["isError"])
                self.assertFalse(root.exists())
                (outcome, codes[case.id]), = rows
                self.assertEqual(outcome, "refused")
        self.assertEqual(codes, {"X01": "unknown_id", "X02": "unknown_id", "X03": "unknown_id", "X04": "from_only_xlsx"})


class TestOutRepoUntouched(unittest.TestCase):  # R3-PS F2: NEG "git status --short only owned files"
    def test_dry_write_output_rows_leave_git_status_unchanged(self):
        cases = [c for c in brain_canary.CASES if c.tool == "write_output"]
        before = _git_status()
        with tempfile.TemporaryDirectory() as tmp:
            rows, sessions = run.run(run.dry_factory, run.ROOT, tmp, cases=cases)
        self.assertEqual((len(rows), sessions), (len(cases), len(cases)))
        self.assertEqual({r[3] for r in rows}, {"pass"})
        self.assertEqual(_git_status(), before)  # nothing new, changed or removed under the repo


if __name__ == "__main__":
    unittest.main()
