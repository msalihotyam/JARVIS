"""FACEDICT1C: the dictation wrapper of the service process (fakes only; no engine, no network)."""

import ast
import types
import unittest
from pathlib import Path

import jarvis.face.dictation as dictation
import jarvis.face.port as port
from tests.adversarial import each

ROOT = Path(__file__).resolve().parents[1]
UNKNOWN = "a" * 32


def result(status, text="", reason="", truncated=False):
    return types.SimpleNamespace(status=status, text=text, reason=reason, truncated=truncated)


class FakeTranscriber:
    def __init__(self, cap=4):
        self.jobs, self.cap, self.forgot, self.n = {}, cap, [], 0

    def submit(self, body):
        if body == b"bad":
            return port.Refusal("invalid_wav")
        if sum(r.status == "pending" for r in self.jobs.values()) >= self.cap:
            return port.Refusal("busy")
        self.n += 1
        job = f"{self.n:032x}"
        self.jobs[job] = result("pending")
        return job

    def result(self, job):
        return self.jobs.get(job)

    def forget(self, job):
        self.forgot.append(job)
        self.jobs.pop(job, None)


class FakeInner:
    def __init__(self):
        self.answer, self.sent = None, []

    def view(self):
        if isinstance(self.answer, Exception):
            raise self.answer
        return port.present([], {"ring": "idle"}, None, "yazili", "ring") if self.answer is None else self.answer

    def send(self, command):
        self.sent.append(command)
        return "inner"

    def counters(self):
        return {"n": 1}

    def stop(self, timeout=2.0):
        return "stopped"


class DictationTest(unittest.TestCase):
    def setUp(self):
        self.t, self.inner = FakeTranscriber(), FakeInner()
        self.svc = dictation.DictationService(self.inner, self.t)

    def test_audio_goes_to_submit_and_the_job_id_is_the_upload_id(self):
        got = self.svc.sink("audio", "a.wav", b"wav")
        self.assertIn(got, self.t.jobs)
        self.assertEqual(self.svc.view().transcripts[0].blob_id, got)

    def test_file_kind_bad_wav_and_no_engine_are_refused(self):
        self.assertEqual(self.svc.sink("file", "a.txt", b"x").reason, "not_available")
        self.assertEqual(self.svc.sink("audio", "a.wav", b"bad").reason, "invalid_wav")
        self.assertEqual((list(self.svc.sink.ids), self.t.jobs), ([], {}))
        bare = dictation.DictationService(self.inner, None)
        self.assertEqual(bare.sink("audio", "a.wav", b"wav").reason, "no_engine")
        self.assertEqual(bare.view().transcripts, ())

    def test_done_and_failed_fill_the_view_without_device_info(self):
        a, b = self.svc.sink("audio", "", b"1"), self.svc.sink("audio", "", b"2")
        self.t.jobs[a], self.t.jobs[b] = result("done", "merhaba"), result("failed", reason="empty")
        got = self.svc.view().transcripts
        self.assertEqual([(x.blob_id, x.state, x.text, x.reason) for x in got],
                         [(a, "done", "merhaba", ""), (b, "failed", "", "empty")])
        self.assertFalse(hasattr(self.svc, "text") or hasattr(self.svc.sink, "text"))

    def test_inner_view_failure_never_raises_and_keeps_transcripts(self):
        job = self.svc.sink("audio", "", b"1")
        refusal = port.Refusal("not_available")

        def check(answer):
            self.inner.answer = answer
            got = self.svc.view()
            if answer is refusal:
                self.assertIs(got, refusal)
            else:
                self.assertIs(type(got), port.ViewModel)
                self.assertEqual([x.blob_id for x in got.transcripts], [job])
            self.inner.answer = None
            self.assertEqual([x.blob_id for x in self.svc.view().transcripts], [job])
        each(self, [refusal, RuntimeError("boom"), "wrong", None], check)

    def test_clear_forgets_and_unknown_clear_changes_nothing(self):
        job = self.svc.sink("audio", "", b"1")
        before = self.svc.view()
        self.assertIs(type(self.svc.send({"name": "transcript_clear", "blob_id": UNKNOWN})), port.Command)
        self.assertEqual(self.svc.view().transcripts, before.transcripts)
        self.assertIs(type(self.svc.send({"name": "transcript_clear", "blob_id": job})), port.Command)
        self.assertEqual((self.t.forgot[-1], self.svc.view().transcripts), (job, ()))
        self.assertEqual(self.inner.sent, [])

    def test_other_commands_reach_inner_unchanged(self):
        command = {"name": "focus", "x": 1}
        self.assertEqual(self.svc.send(command), "inner")
        self.assertIs(self.inner.sent[0], command)
        self.assertEqual((self.svc.counters(), self.svc.stop(1.0)), ({"n": 1}, "stopped"))

    def test_hundred_uploads_at_most_four_waiting_view_at_most_eight(self):
        got = [self.svc.sink("audio", "", b"x") for _ in range(100)]
        accepted = [g for g in got if type(g) is str]
        self.assertLessEqual(len(accepted), 4)
        self.assertTrue(all(g.reason == "busy" for g in got if type(g) is not str))
        many = dictation.DictationService(self.inner, FakeTranscriber(cap=1000))
        for _ in range(20):
            many.sink("audio", "", b"x")
        self.assertLessEqual(len(many.view().transcripts), port.MAX_TRANSCRIPTS)

    def test_static_imports_and_forbidden_text(self):
        text = (ROOT / "jarvis" / "face" / "dictation.py").read_text(encoding="utf-8")
        tree = ast.parse(text)
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertFalse(any(isinstance(n, ast.ImportFrom) for n in ast.walk(tree)))
        self.assertEqual(names, {"collections", "time", "jarvis.face.port", "jarvis.talk_stt"})
        for bad in ("send_text", "inbox", "local_service", "socket", "urllib", "http", "subprocess",
                    "environ", "def heartbeat", "project_folders", "whisper", "vosk", "torch"):
            self.assertNotIn(bad, text)


if __name__ == "__main__":
    unittest.main()
