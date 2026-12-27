"""BRAINVIEWSRV1: brain_turn_manifest's static guard (brain_fs only for its exclusion check, no other I/O)
and its refusals. Temp folders only."""

import ast
import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import brain_fs, brain_session, brain_view
from jarvis import brain_turn_manifest as tm
from tests.adversarial import HOSTILE_TEXT, each

SOURCE = Path(tm.__file__)


class StaticTests(unittest.TestCase):
    def setUp(self):
        self.tree = ast.parse(SOURCE.read_text(encoding="utf-8"))

    def test_imports_are_exactly_these(self):
        names = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                names |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names |= {node.module + "." + a.name for a in node.names}
        self.assertEqual(names, {"io", "json", "logging", "tempfile", "pathlib.Path", "jarvis.brain_fs",
                                 "jarvis.brain_session", "jarvis.brain_view"})

    def test_brain_fs_is_only_the_exclusion_check(self):
        used = {n.attr for n in ast.walk(self.tree)
                if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "brain_fs"}
        self.assertEqual(used, {"resolve", "Refusal"})

    def test_no_other_io(self):
        text = SOURCE.read_text(encoding="utf-8")
        for word in ("import os", "shutil", "subprocess", "socket", "environ", "getenv", "urllib", "http"):
            self.assertNotIn(word, text)
        calls = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                fn = node.func
                calls.add(fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", ""))
        banned = {"open", "read_text", "read_bytes", "write_text", "write_bytes", "rmtree", "remove", "rename",
                  "rmdir", "touch", "symlink_to", "exec", "eval", "system", "Popen", "run"}
        self.assertEqual(calls & banned, set())
        writes = {"mkdir", "mkstemp", "FileIO", "write", "replace", "unlink"}
        self.assertEqual(calls & (writes | {"mkdtemp", "TemporaryDirectory", "NamedTemporaryFile",
                                            "TemporaryFile", "fdopen"}), writes)
        self.assertEqual(text.count("FileIO("), 1)  # only around mkstemp's descriptor


class BehaviourTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.manifest = self.home / "talk" / "state" / "brain_turns" / "current.json"

    def doc(self):
        return json.loads(self.manifest.read_bytes())

    def test_paths_are_under_the_service_root(self):
        self.assertEqual(tm.paths(str(self.home)), (str(self.manifest), str(self.home / "data" / "talk_attachments")))

    def test_unexcluded_paths_are_refused(self):
        for answer in (object(), brain_fs.Refusal("other", ""), RuntimeError("x")):
            with self.subTest(answer=answer), mock.patch.object(
                    tm.brain_fs, "resolve", **({"side_effect": answer} if isinstance(answer, Exception)
                                               else {"return_value": answer})):
                self.assertEqual(tm.paths(str(self.home)), brain_session.Refused("att_not_excluded"))
                with self.assertLogs("jarvis.brain_turn_manifest", "WARNING"):
                    self.assertFalse(tm.prepare(str(self.home), "e1", None))
        self.assertFalse(self.manifest.exists())

    def test_hostile_entries_and_records_never_raise(self):
        def check(text):
            recs = [SimpleNamespace(attachment_id=text, sha256=text, bytes=text, kind="png", rel_path=text)]
            source = SimpleNamespace(for_entry=lambda entry: recs)
            self.assertFalse(tm.prepare(str(self.home), text, source))  # no attachment root: no flags
            doc = self.doc()
            self.assertIsNotNone(brain_view.parse_manifest(json.dumps(doc).encode("utf-8"))
                                 if doc["turn"] else b"ok")
            self.assertEqual(doc["attachments"], [])
        each(self, HOSTILE_TEXT, check)

    def test_duplicates_and_the_cap(self):
        recs = [SimpleNamespace(attachment_id="id%d" % (i % 70), sha256="c" * 64, bytes=1, kind="webp",
                                rel_path="a%d.webp" % i) for i in range(140)]
        (self.home / "data" / "talk_attachments").mkdir(parents=True)
        self.assertTrue(tm.prepare(str(self.home), "e1", SimpleNamespace(for_entry=lambda entry: recs)))
        ids = [a["id"] for a in self.doc()["attachments"]]
        self.assertEqual(ids, ["id%d" % i for i in range(brain_view.MAX_ATTACHMENTS)])

    def listed(self, recs):
        self.assertTrue(tm.prepare(str(self.home), "e1", SimpleNamespace(for_entry=lambda entry: recs)))
        return self.doc()["attachments"]

    def test_other_kinds_still_skipped(self):  # XLSXSRC1
        (self.home / "data" / "talk_attachments").mkdir(parents=True)
        kinds = ["pdf", "docx", "txt", "md", "csv", "json", "xls", "xlsm", "XLSX", ".xlsx", "xlsx ", "", None, 5,
                 ["xlsx"], "xlsx"]
        recs = [SimpleNamespace(attachment_id="id%d" % i, sha256="c" * 64, bytes=1, kind=kind, rel_path="a.xlsx")
                for i, kind in enumerate(kinds)]
        self.assertEqual([(a["id"], a["kind"]) for a in self.listed(recs)], [("id0", "pdf"), ("id1", "docx"), ("id15", "xlsx")])

    def test_xlsx_over_the_cap_is_not_listed_and_costs_no_other(self):
        (self.home / "data" / "talk_attachments").mkdir(parents=True)
        recs = [SimpleNamespace(attachment_id=aid, sha256="c" * 64, bytes=size, kind=kind, rel_path="a.bin")
                for aid, size, kind in (("big", brain_view.MAX_BYTES + 1, "xlsx"), ("max", brain_view.MAX_BYTES, "xlsx"),
                                        ("img", 1, "png"))]
        self.assertEqual([a["id"] for a in self.listed(recs)], ["max", "img"])

    def test_attached_xlsx_is_listed_and_read(self):
        root = self.home / "data" / "talk_attachments"
        root.mkdir(parents=True)
        data = b"PK\x03\x04 only bytes"
        (root / "f.xlsx").write_bytes(data)
        rec = SimpleNamespace(attachment_id="att_1", sha256=hashlib.sha256(data).hexdigest(), bytes=len(data),
                              kind="xlsx", rel_path="f.xlsx")
        self.assertEqual(self.listed([rec]), [{"id": "att_1", "sha256": rec.sha256, "bytes": len(data),
                                               "kind": "xlsx", "rel_path": "f.xlsx"}])
        viewer = brain_view.Viewer(*tm.paths(str(self.home)))
        self.assertEqual(viewer.read_xlsx("att_1", viewer.turn()), data)
        self.assertTrue(tm.clear(str(self.home)))  # the turn is over
        self.assertEqual(viewer.read_xlsx("att_1", "e1"), brain_view.Refused("no_attachment"))

    def test_attached_documents_are_listed_for_read_text_only(self):  # OFFICESRC1
        root = self.home / "data" / "talk_attachments"
        root.mkdir(parents=True)
        recs = []
        for kind in brain_view.DOC_KINDS:
            (root / ("f." + kind)).write_bytes(b"bytes")
            recs.append(SimpleNamespace(attachment_id=kind, sha256=hashlib.sha256(b"bytes").hexdigest(), bytes=5,
                                        kind=kind, rel_path="f." + kind))
        self.assertEqual([(a["id"], a["kind"]) for a in self.listed(recs)], [(k, k) for k in ("docx", "pdf", "pptx")])
        viewer = brain_view.Viewer(*tm.paths(str(self.home)))
        for kind in brain_view.DOC_KINDS:
            self.assertEqual(viewer.view(kind, "e1"), brain_view.Refused("unsupported"))
            self.assertNotIn(viewer.read_text(kind, "e1", None).reason, ("unsupported", "no_attachment", "unsafe_path"))
        self.assertTrue(tm.clear(str(self.home)))  # the turn is over
        for kind in brain_view.DOC_KINDS:
            self.assertEqual(viewer.read_text(kind, "e1", None), brain_view.Refused("no_attachment"))

    def test_xlsx_only_turn_lists_the_file_and_no_image(self):
        (self.home / "data" / "talk_attachments").mkdir(parents=True)
        recs = [SimpleNamespace(attachment_id="att_1", sha256="c" * 64, bytes=1, kind="xlsx", rel_path="f.xlsx")]
        self.assertEqual([(a["id"], a["kind"]) for a in self.listed(recs)], [("att_1", "xlsx")])
        viewer = brain_view.Viewer(*tm.paths(str(self.home)))
        self.assertEqual(viewer.view("att_9", viewer.turn()), brain_view.Refused("no_attachment"))
        recs.append(SimpleNamespace(attachment_id="att_2", sha256="c" * 64, bytes=1, kind="png", rel_path="f.png"))
        self.listed(recs)
        self.assertEqual(viewer.view("att_9", viewer.turn()), brain_view.Refused("unknown_id"))

    def test_broken_source_is_one_log_line_and_no_images(self):
        def boom(entry):
            raise RuntimeError("SECRET-SENTINEL")
        with self.assertLogs("jarvis.brain_turn_manifest", "WARNING") as logs:
            tm.prepare(str(self.home), "e1", SimpleNamespace(for_entry=boom))
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn("SECRET", logs.output[0])
        self.assertEqual(self.doc(), {"version": 1, "turn": "e1", "attachments": []})

    def test_clear_quiet_and_loud(self):
        self.assertTrue(tm.clear(str(self.home)))
        self.assertEqual(self.doc(), tm.EMPTY)
        with mock.patch.object(Path, "replace", side_effect=OSError("ro")):
            with self.assertNoLogs("jarvis.brain_turn_manifest"):
                self.assertFalse(tm.clear(str(self.home), quiet=True))
            with self.assertLogs("jarvis.brain_turn_manifest", "WARNING") as logs:
                self.assertFalse(tm.clear(str(self.home)))
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(sorted(p.name for p in self.manifest.parent.iterdir()), ["current.json"])


if __name__ == "__main__":
    unittest.main()
