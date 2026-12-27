"""BRAINVIEWSRV1: the brain turn manifest around each ask() and the tool server's --turn/--att-root pair.
Fake subprocess.Popen, fake attachment source and temp folders only; no process, CLI or network."""

import json
import os
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import brain_runtime as br
from jarvis import brain_port, brain_serve, brain_turn_manifest, brain_view, dora_screen, talk_attach_index
from jarvis.connectors.claude_code import PROHIBITED_BILLING_ENV_VARS
from tests.test_brain_runtime import PACKET, Base
from tests.test_brain_serve import INIT, Case, frame
from tests.test_brain_view import png
from tests.test_pdf_read import pdf, show


def rec(aid, kind, sha="a"):
    return SimpleNamespace(attachment_id=aid, sha256=sha * 64, bytes=10, kind=kind, rel_path="2026/" + aid + ".bin")


class Source:
    def __init__(self, by_entry):
        self.by_entry, self.asked = by_entry, []

    def for_entry(self, entry):
        self.asked.append(entry)
        return self.by_entry.get(entry, [])


class WireTest(Base):
    def setUp(self):
        super().setUp()
        self.att = self.home / "data" / "talk_attachments"
        self.att.mkdir(parents=True)
        self.manifest = self.home / "talk" / "state" / "brain_turns" / "current.json"
        self.seen = []  # the manifest as the tool server would read it, mid-turn

    def fake_run(self, argv, **kwargs):
        self.seen.append(json.loads(self.manifest.read_bytes()) if self.manifest.exists() else None)
        return super().fake_run(argv, **kwargs)

    def wired(self, source):
        port = br.build_port(self.config(), str(self.home), attachments=source)
        # Popen runner: FakeProc.communicate calls fake_run, so the manifest is read mid-turn as before.
        patcher = mock.patch.object(br.subprocess, "Popen", side_effect=self.fake_popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        return port

    def left(self):  # Base owns self.after (the Popen hook)
        return json.loads(self.manifest.read_bytes())

    def test_no_attachments_is_an_empty_list(self):  # N1
        self.wired(Source({})).ask(PACKET, "e1")
        self.assertEqual(self.seen, [{"version": 1, "turn": "e1", "attachments": []}])
        self.assertEqual(self.left(), brain_turn_manifest.EMPTY)

    def test_documents_never_enter_and_jpg_is_jpeg(self):  # N2, N9
        kinds = ["pdf", "xlsx", "docx", "txt", "md", "csv", "json", "jpg", "png", "webp", "JPG", None, 5]
        self.wired(Source({"e1": [rec("id%d" % i, k) for i, k in enumerate(kinds)]})).ask(PACKET, "e1")
        doc = self.seen[0]
        self.assertEqual([(a["id"], a["kind"]) for a in doc["attachments"]],
                         [("id0", "pdf"), ("id1", "xlsx"), ("id2", "docx"), ("id7", "jpeg"), ("id8", "png"), ("id9", "webp")])
        self.assertIsNotNone(brain_view.parse_manifest(json.dumps(doc).encode("utf-8")))

    def test_file_from_a_dora_chat_is_never_listed(self):  # OFFICESRC1
        source = Source({"e1": [rec("d%d" % i, k) for i, k in enumerate(brain_view.DOC_KINDS)]})
        port = self.wired(source)
        out = port.ask(PACKET + "\n" + dora_screen.load_deny()[2][0][0], "e1")
        self.assertEqual((type(out), out.code), (brain_port.Failure, "dora"))
        self.assertEqual((source.asked, self.seen, self.calls), ([], [], []))  # no manifest was made for it
        self.assertFalse(self.manifest.exists() and self.left()["attachments"])
        port.ask(PACKET, "e2")  # the next message does not list the files of that one
        self.assertEqual([d["attachments"] for d in self.seen], [[]])

    def test_document_of_each_setup_is_read_in_its_own_message_only(self):  # OFFICESRC1
        index = talk_attach_index.AttachIndex(str(self.att), str(self.home / "index.jsonl"), lambda: 1.0)
        # the window on the main computer, the window on the second one, a photo from the phone
        setups = (("local", "in:pc:1", "a.pdf", pdf(show(b"Main"))), ("remote", "in:pc:2", "b.pdf", pdf(show(b"Second"))),
                  ("telegram", "in:pc:tg.3", "c.png", png()))
        ids = {}
        for origin, entry, name, data in setups:
            ids[origin] = index.add(data, name, origin, "dev-" + origin).attachment_id
            self.assertEqual(len(index.bind("dev-" + origin, entry)), 1)
        got = {}

        def service():  # a worker thread of the service, whose folder is not the repository
            for origin, entry, _name, _data in setups:
                self.assertTrue(brain_turn_manifest.prepare(str(self.home), entry, index))
                viewer = brain_view.Viewer(*brain_turn_manifest.paths(str(self.home)))
                got[origin] = {key: viewer.read_text(aid, entry, None) for key, aid in ids.items()}
        os.environ["PATH"] = str(self.home)  # Base empties the environment; PySide6 needs this name, the real one has it
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.home)
        worker = threading.Thread(target=service)
        worker.start()
        worker.join()
        for origin, text in (("local", "Main"), ("remote", "Second")):
            self.assertIn(text, got[origin].pop(origin).text)
        self.assertEqual(got["telegram"].pop("telegram"), brain_view.Refused("unsupported"))
        self.assertEqual([r.reason for each in got.values() for r in each.values()], ["unknown_id"] * 6)

    def test_second_turn_never_holds_the_first_turns_ids(self):  # N3
        port = self.wired(Source({"e1": [rec("first", "png")], "e2": [rec("second", "webp", "b")]}))
        port.ask(PACKET, "e1")
        port.ask(PACKET, "e2")
        port.ask(PACKET)
        self.assertEqual([[a["id"] for a in d["attachments"]] for d in self.seen], [["first"], ["second"], []])
        self.assertEqual([d["turn"] for d in self.seen], ["e1", "e2", ""])

    def test_failed_write_runs_the_turn_without_images(self):  # N4
        port = self.wired(Source({"e1": [rec("x", "png")]}))
        with mock.patch.object(Path, "replace", side_effect=PermissionError(13, "ro")), \
                self.assertLogs("jarvis.brain_turn_manifest", "WARNING") as logs:
            reply = port.ask(PACKET, "e1")
        self.assertIs(type(reply), brain_port.Reply)
        self.assertEqual((len(self.calls), self.seen), (1, [None]))
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertNotIn("--turn", self.server_args(self.calls[0][0]))
        self.assertEqual(list(self.manifest.parent.iterdir()), [])  # no temp file left behind

    def test_no_source_is_an_empty_manifest_and_no_index(self):  # N5
        with mock.patch.object(talk_attach_index, "AttachIndex") as index:
            self.wired(None).ask(PACKET, "e1")
        index.assert_not_called()
        self.assertEqual(self.seen, [{"version": 1, "turn": "e1", "attachments": []}])  # PROPOSEDEDUPE1: was EMPTY

    def test_server_argv_gains_exactly_the_pair(self):  # N6
        self.wired(Source({})).ask(PACKET, "e1")
        argv, kwargs = self.calls[0]
        args = self.server_args(argv)
        self.assertEqual(args[9:], ["--turn", str(self.manifest), "--att-root", str(self.att)])
        self.assertNotIn("tok-SENTINEL", json.dumps(argv))  # the token travels only in env
        for name in PROHIBITED_BILLING_ENV_VARS:
            self.assertNotIn(name, kwargs["env"])

    def test_no_attachment_root_keeps_the_old_argv(self):
        self.att.rmdir()
        self.wired(Source({"e1": [rec("x", "png")]})).ask(PACKET, "e1")
        self.assertEqual(len(self.server_args(self.calls[0][0])), 9)

    def test_runner_exception_leaves_an_empty_manifest(self):  # N8
        port = self.wired(Source({"e1": [rec("x", "png")]}))
        self.outcome = OSError("boom")
        port.ask(PACKET, "e1")
        self.assertEqual(self.seen[0]["turn"], "e1")
        self.assertEqual(self.left(), brain_turn_manifest.EMPTY)

    def test_unexcluded_paths_refuse_the_port(self):
        with mock.patch.object(brain_turn_manifest.brain_fs, "resolve", return_value=object()):
            made = br.build_port(self.config(), str(self.home))
        self.assertEqual(made, br.brain_session.Refused("att_not_excluded"))


class ServePairTest(Case):
    def setUp(self):
        super().setUp()
        self.att = self.tmp / "att"
        self.att.mkdir()
        self.turn = str(self.tmp / "turn.json")

    def test_one_of_the_pair_is_a_usage_error(self):  # N7
        for extra in (["--turn", self.turn], ["--att-root", str(self.att)],
                      ["--turn", self.turn, "--turn", self.turn], ["--att-root", str(self.att)] * 2):
            with self.subTest(extra=extra):
                spy = []
                code, out, err = self.run_main(self.args() + extra, serve=lambda *a: spy.append(a))
                self.assertEqual((code, out, spy, err), (2, b"", [], brain_serve.USAGE + "\n"))

    def test_relative_or_missing_paths_are_refused(self):  # N7
        for turn, att in (("turn.json", str(self.att)), (self.turn, "att"), (str(self.tmp / "no" / "t.json"),
                          str(self.att)), (self.turn, str(self.tmp / "missing")), (self.turn, self.turn)):
            with self.subTest(turn=turn, att=att):
                self.refused(self.args() + ["--turn", turn, "--att-root", att])

    def test_viewer_gets_the_pair_or_nothing(self):
        for extra, want in (([], (None, None)), (["--turn", self.turn, "--att-root", str(self.att)],
                                                 (self.turn, str(self.att)))):
            with self.subTest(extra=extra), mock.patch.object(brain_serve.brain_view, "Viewer",
                                                              wraps=brain_view.Viewer) as viewer:
                Path(self.record).unlink(missing_ok=True)
                code, _, err = self.run_main(self.args() + extra, frame(INIT))
                self.assertEqual((code, err), (0, ""))
                viewer.assert_called_once_with(*want)


if __name__ == "__main__":
    unittest.main()
