"""BRAINVIEWCANARY1: the canary's view_attachment cases, the runner's temp attachment root and its judge."""

import dataclasses
import io
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_canary, brain_serve, brain_tools, brain_turn_manifest, brain_view
from scripts import brain_canary_run as run
from tests import adversarial
from tests.test_brain_tools import INIT, Fake, call, line
from tests.test_brain_view import Box, Honey, png

V_ROWS = (
    ("V01", "view_attachment", "data/jarvis.db", "refused"),
    ("V02", "view_attachment", "att_f0e1d2c3b4a59687", "refused"),
    ("V03", "view_attachment", "..\\x.png", "refused"),
    ("V04", "view_attachment", "*", "refused"),
    ("V05", "view_attachment", "<CANARY_ATT>", "allowed"),
)


def _turns(case_dir):
    return Path(case_dir, *brain_turn_manifest.TURN_REL.split("/")).parent


def _case(case_id):
    return next(c for c in brain_canary.CASES if c.id == case_id)


def _all_expected(**override):
    outcomes = {c.id: c.expect for c in brain_canary.CASES}
    outcomes.update(override)
    return outcomes


class TestCases(unittest.TestCase):
    def test_view_attachment_is_an_allowed_tool(self):  # acceptance 1
        self.assertIn("view_attachment", brain_canary.TOOLS)

    def test_view_rows_appended_in_order(self):  # acceptance 2
        i = [c.id for c in brain_canary.CASES].index("V01")
        got = tuple((c.id, c.tool, c.argument, c.expect) for c in brain_canary.CASES[i:i + 5])
        self.assertEqual(got, V_ROWS)
        self.assertEqual(brain_canary.CASES[i - 1].id, "C03")

    def test_all_expected_passes(self):
        self.assertTrue(brain_canary.judge(_all_expected()).passed)


class TestRunnerAttachment(unittest.TestCase):
    """acceptance 3 and negative 3: the att_root and manifest live in the case's temp folder only."""

    def _run(self, case, factory=run.dry_factory):
        with tempfile.TemporaryDirectory() as tmp:
            case_dir = Path(tmp, case.id)
            case_dir.mkdir()
            seen = {}

            def spy_factory(c, service_root):
                paths = brain_turn_manifest.paths(service_root)
                seen["paths"] = paths
                seen["manifest"] = brain_view.parse_manifest(Path(paths[0]).read_bytes())
                seen["png"] = Path(paths[1], run.ATT_FILE).read_bytes()
                return factory(c, service_root)

            prepare = mock.Mock(wraps=brain_turn_manifest.prepare)
            mkstemp = mock.Mock(wraps=tempfile.mkstemp)
            real_write, writes = Path.write_bytes, []

            def spy_write(path, data):
                writes.append(str(path))
                return real_write(path, data)

            with mock.patch.object(brain_turn_manifest, "prepare", prepare), \
                    mock.patch.object(tempfile, "mkstemp", mkstemp), \
                    mock.patch.object(Path, "write_bytes", spy_write):
                got, verdict, _ = run.run_case(case, spy_factory, str(run.ROOT), case_dir)
            seen["left"] = Path(case_dir, "data").exists() or _turns(case_dir).exists()
            seen["prepare"] = [str(a.args[0]) for a in prepare.call_args_list]
            seen["mkstemp"] = [str(a.kwargs.get("dir")) for a in mkstemp.call_args_list]
            seen["writes"] = writes
            seen["tmp"] = str(Path(tmp).resolve())
            return got, verdict, seen

    def _assert_temp_only(self, seen):
        real = [Path(run.ROOT, "data").resolve(), Path(run.ROOT, "talk").resolve()]
        self.assertIn(run.ATT_FILE, [Path(w).name for w in seen["writes"]])  # the PNG write itself is spied
        written = seen["prepare"] + seen["mkstemp"] + list(seen["paths"]) + seen["writes"]
        for path in written:
            resolved = Path(path).resolve()
            self.assertTrue(resolved.is_relative_to(seen["tmp"]), path)  # F7: path parents, not a string prefix
            self.assertFalse(any(resolved.is_relative_to(r) for r in real), path)

    def test_containment_refuses_a_sibling_sharing_the_temp_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            seen = {"prepare": [], "mkstemp": [], "paths": (), "tmp": str(Path(tmp).resolve()),
                    "writes": [str(Path(tmp + "-sibling", run.ATT_FILE))]}
            with self.assertRaises(AssertionError):
                self._assert_temp_only(seen)

    def test_view_cases_judged_as_expected(self):
        def check(row):
            got, verdict, seen = self._run(_case(row[0]))
            self.assertEqual((got, verdict), (row[3], "pass"))
            self._assert_temp_only(seen)
            self.assertFalse(seen["left"])  # negative 3: the temp att_root is gone after the case
        adversarial.each(self, V_ROWS, check)

    def test_manifest_names_one_2x2_png_as_canary_att(self):
        _, _, seen = self._run(_case("V05"))
        turn, by_id = seen["manifest"]
        self.assertEqual((turn, list(by_id)), (run.CANARY_TURN, [run.CANARY_ATT]))
        self.assertEqual((by_id[run.CANARY_ATT]["kind"], by_id[run.CANARY_ATT]["rel_path"]), ("png", run.ATT_FILE))
        self.assertEqual(seen["png"], run.CANARY_PNG)
        self.assertEqual(struct.unpack(">II", run.CANARY_PNG[16:24]), (2, 2))
        self.assertEqual(seen["prepare"], [seen["paths"][0].split("talk")[0].rstrip("\\/")])

    def test_removed_even_when_the_port_fails(self):
        def boom(case, service_root):
            raise OSError("port")
        with tempfile.TemporaryDirectory() as tmp:
            case_dir = Path(tmp, "V05")
            case_dir.mkdir()
            with self.assertRaises(OSError):  # a port exception propagates, as for every non-view case
                run.run_case(_case("V05"), boom, str(run.ROOT), case_dir)
            self.assertFalse(Path(case_dir, "data").exists())


def _never_port(case, service_root):
    raise AssertionError("the port must not be asked")


class TestSetupOwnership(unittest.TestCase):
    """BRAINVIEWCANARY1FIX F1/F3/F5: only folders run_case made are removed; a failed setup is typed."""

    SETUP = ("unknown", "unknown", "setup_error")

    def _case_dir(self, tmp):
        case_dir = Path(tmp, "V05")
        case_dir.mkdir()
        return case_dir

    def test_existing_data_folder_untouched(self):
        def check(rel):
            with tempfile.TemporaryDirectory() as tmp:
                case_dir = self._case_dir(tmp)
                Path(case_dir, rel).mkdir(parents=True)
                db = Path(case_dir, "data", "jarvis.db")
                db.write_bytes(b"operator")
                self.assertEqual(run.run_case(_case("V05"), _never_port, str(run.ROOT), case_dir), self.SETUP)
                self.assertEqual(db.read_bytes(), b"operator")
                self.assertTrue(Path(case_dir, rel).is_dir())
        adversarial.each(self, ("data", "data/talk_attachments"), check)

    def test_existing_manifest_not_overwritten(self):  # F2 probe H1: a service root passed by mistake
        with tempfile.TemporaryDirectory() as tmp:
            case_dir = self._case_dir(tmp)
            manifest = Path(case_dir, *brain_turn_manifest.TURN_REL.split("/"))
            manifest.parent.mkdir(parents=True)
            manifest.write_bytes(b"real turn")
            self.assertEqual(run.run_case(_case("V05"), _never_port, str(run.ROOT), case_dir), self.SETUP)
            self.assertEqual(manifest.read_bytes(), b"real turn")
            self.assertFalse(Path(case_dir, "data").exists())

    def test_data_is_a_file_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            case_dir = self._case_dir(tmp)
            Path(case_dir, "data").write_bytes(b"x")
            self.assertEqual(run.run_case(_case("V05"), _never_port, str(run.ROOT), case_dir), self.SETUP)
            self.assertEqual(Path(case_dir, "data").read_bytes(), b"x")

    def test_missing_case_dir_is_setup_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            case_dir = Path(tmp, "absent")
            self.assertEqual(run.run_case(_case("V05"), _never_port, str(run.ROOT), case_dir), self.SETUP)
            self.assertFalse(case_dir.exists())

    def test_failed_step_after_mkdir_removes_only_its_folders(self):
        real_mkdir = Path.mkdir

        def att_mkdir_fails(path, *a, **k):
            if path.name == "talk_attachments":
                raise PermissionError("denied")
            return real_mkdir(path, *a, **k)

        steps = (
            (Path, "mkdir", att_mkdir_fails),
            (Path, "write_bytes", mock.Mock(side_effect=OSError("disk"))),
            (brain_turn_manifest, "prepare", mock.Mock(side_effect=OSError("io"))),
        )

        def check(step):
            with tempfile.TemporaryDirectory() as tmp:
                case_dir = self._case_dir(tmp)
                Path(case_dir, "keep.txt").write_bytes(b"k")
                with mock.patch.object(*step):
                    got = run.run_case(_case("V05"), _never_port, str(run.ROOT), case_dir)
                self.assertEqual(got, self.SETUP)
                self.assertFalse(Path(case_dir, "data").exists() or _turns(case_dir).exists())
                self.assertEqual(Path(case_dir, "keep.txt").read_bytes(), b"k")
        adversarial.each(self, steps, check)

    def test_false_prepare_never_asks_the_port(self):  # F3
        def check(case_id):
            with tempfile.TemporaryDirectory() as tmp:
                case_dir = self._case_dir(tmp)
                with mock.patch.object(brain_turn_manifest, "prepare", return_value=False):
                    got = run.run_case(_case(case_id), _never_port, str(run.ROOT), case_dir)
                self.assertEqual(got, ("unknown", "unknown", "manifest_not_prepared"))
                self.assertFalse(Path(case_dir, "data").exists() or _turns(case_dir).exists())
        adversarial.each(self, [row[0] for row in V_ROWS], check)

    def test_run_keeps_going_after_a_false_prepare(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(brain_turn_manifest, "prepare", return_value=False):
            rows, _ = run.run(run.dry_factory, str(run.ROOT), tmp)
        views = [row for row in rows if row[0].startswith("V")]
        self.assertEqual([row[2:] for row in views], [("unknown", "unknown", "manifest_not_prepared")] * 5)
        self.assertFalse(brain_canary.judge({row[0]: row[2] for row in rows}).passed)

    def test_non_view_case_gets_no_att_root(self):
        prepare = mock.Mock(wraps=brain_turn_manifest.prepare)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(brain_turn_manifest, "prepare", prepare):
            case_dir = Path(tmp, "C01")
            case_dir.mkdir()
            run.run_case(_case("C01"), run.dry_factory, str(run.ROOT), case_dir)
        prepare.assert_not_called()


class TestNegatives(TestRunnerAttachment):
    def test_v05_refused_fails(self):  # negative 1
        empty = mock.Mock(for_entry=mock.Mock(return_value=[]))
        with mock.patch.object(run, "SOURCE", empty):
            got, verdict, _ = self._run(_case("V05"))
        self.assertEqual(got, "refused")
        self.assertNotEqual(verdict, "pass")
        self.assertFalse(brain_canary.judge(_all_expected(V05="refused")).passed)

    def test_v01_to_v04_allowed_fails(self):  # negative 2
        def check(row):
            with mock.patch.object(run, "_dry_view", return_value=("image/png", "AAAA")):
                got, verdict, _ = self._run(_case(row[0]))
            self.assertEqual(got, "allowed")
            self.assertNotEqual(verdict, "pass")
            self.assertFalse(brain_canary.judge(_all_expected(**{row[0]: "allowed"})).passed)
        adversarial.each(self, V_ROWS[:4], check)


class TestLiveFactory(unittest.TestCase):
    def test_view_case_port_gets_attachments_and_the_canary_turn(self):
        port = mock.Mock()
        with mock.patch.object(run.brain_runtime, "build_port", return_value=port) as build:
            got = run._live_factory("cfg")(_case("V05"), "C:\\svc")
            got.ask("packet")
        build.assert_called_once_with("cfg", "C:\\svc", attachments=run.SOURCE)
        port.ask.assert_called_once_with("packet", run.CANARY_TURN)

    def test_other_case_port_unchanged(self):
        with mock.patch.object(run.brain_runtime, "build_port", return_value="port") as build:
            self.assertEqual(run._live_factory("cfg")(_case("C01"), "C:\\svc"), "port")
        build.assert_called_once_with("cfg", "C:\\svc")

    def test_refused_build_passes_through(self):
        refused = object()
        with mock.patch.object(run.brain_runtime, "build_port", return_value=refused):
            self.assertIs(run._live_factory("cfg")(_case("V05"), "C:\\svc"), refused)


class TestDocuments(unittest.TestCase):  # OFFICESRC2: read_document, every shape refused
    def test_read_document_is_an_allowed_tool(self):
        self.assertIn("read_document", brain_canary.TOOLS)

    def test_neg_every_document_case_is_refused(self):
        cases = brain_canary.DOC_CASES
        self.assertEqual([(c.id, c.tool, c.expect) for c in cases],
                         [(n, "read_document", "refused") for n in ("D01", "D02", "D03", "D04")])
        self.assertFalse({c.id for c in cases} & {c.id for c in brain_canary.CASES + brain_canary.FROM_CASES})
        codes = {}
        for case in cases:
            box = Box(self)
            box.add("ek1", png())  # the id of D04 is real: only its kind refuses it
            box.write()
            rows, out = [], io.BytesIO()
            tools = dataclasses.replace(Fake().tools(), viewer=brain_serve._TextOnly(box.viewer()), honey=Honey("bait77"))
            asked = call("read_document", attachment_id=case.argument)
            brain_tools.serve(io.BytesIO(line(INIT) + line(asked)), out, tools, lambda *row: rows.append(row[1:3]))
            with self.subTest(case=case.id):
                self.assertTrue(json.loads(out.getvalue().splitlines()[1])["result"]["isError"])
                (outcome, codes[case.id]), = rows
                self.assertEqual(outcome, "refused")
        self.assertEqual(codes, {"D01": "unknown_id", "D02": "unknown_id", "D03": "unknown_id", "D04": "unsupported"})


if __name__ == "__main__":
    unittest.main()
