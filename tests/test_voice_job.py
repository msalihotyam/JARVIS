"""VOICEJOB1: pure records for spoken "start" and "correct"."""

import ast
import unittest
from pathlib import Path

from jarvis import job_registry as jr
from jarvis import voice_job as vj


def _job(job_id="j1", state="running", stoppable=True):
    ended = 2 if state in jr.ENDED_STATES else None
    return jr.Job(job_id, "work_run", "iş", state, None, stoppable, 1, ended)


class _Str(str):
    pass


class VoiceJobTest(unittest.TestCase):
    def test_empty_text_refused(self):
        for text in ("", "  \n\t ", "\u200b\u200b"):
            with self.subTest(text=text):
                self.assertEqual(vj.start(text), vj.Refused("empty text"))
                self.assertEqual(vj.correct(_job(), text), vj.Refused("empty text"))

    def test_overlong_text_refused(self):
        self.assertEqual(vj.MAX_TEXT, 160)
        self.assertEqual(vj.start("a" * 160), vj.Proposal("a" * 160, None))
        self.assertEqual(vj.start("a" * 161), vj.Refused("text too long"))
        self.assertEqual(vj.correct(_job(), "a" * 161), vj.Refused("text too long"))

    def test_non_str_text_refused(self):
        for text in (None, 3, b"x", _Str("x")):
            with self.subTest(text=text):
                self.assertEqual(vj.start(text), vj.Refused("bad text"))
                self.assertEqual(vj.correct(_job(), text), vj.Refused("bad text"))

    def test_surrogate_text_refused(self):
        self.assertEqual(vj.start("a\ud800"), vj.Refused("bad text"))

    def test_correct_without_running_job_refused(self):
        refused = vj.Refused("no running job")
        self.assertEqual(vj.correct((), "x"), refused)
        for state in ("stop_failed", "stopping", "stopped", "done", "failed", "unknown_outcome"):
            with self.subTest(state=state):
                job = _job(state=state, stoppable=state != "unknown_outcome")
                self.assertEqual(vj.correct(job, "x"), refused)
        self.assertEqual(vj.correct(_job(stoppable=False), "x"), refused)

    def test_bad_job_refused(self):
        scheduled = _job(state="scheduled")  # no kind has a scheduling source yet
        for job in (None, "j1", [_job()], scheduled, (_job(), None), (_job(), _job("bad id"))):
            with self.subTest(job=job):
                self.assertEqual(vj.correct(job, "x"), vj.Refused("bad job"))

    def test_correct_with_two_jobs_asks_which(self):
        self.assertEqual(vj.correct((_job("j1"), _job("j2")), "x"), vj.ASK_WHICH)

    def test_correct_gives_one_linked_proposal(self):
        self.assertEqual(vj.correct(_job("j7"), " testi \n düzelt "), vj.Proposal("testi düzelt", "j7"))
        jobs = (_job("j1", state="done"), _job("j2"))
        self.assertEqual(vj.correct(jobs, "x"), vj.Proposal("x", "j2"))

    def test_start_gives_one_proposal(self):
        self.assertEqual(vj.start("raporu yaz"), vj.Proposal("raporu yaz", None))

    def test_module_has_no_execute_path(self):
        tree = ast.parse(Path(vj.__file__).read_text(encoding="utf-8"))
        imports, used, calls = set(), set(), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.update(f"{node.module}.{a.name}" for a in node.names)
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in ("jr", "tr"):
                used.add(f"{node.value.id}.{node.attr}")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                calls.add(node.func.id)
        self.assertEqual(imports, {"dataclasses.dataclass", "jarvis.job_registry", "jarvis.talk_remaining"})
        self.assertEqual(used, {"jr._job_refusal", "tr.LIMITS", "tr.clean", "tr._SURROGATE"})
        self.assertEqual(calls, {"dataclass", "type", "len", "any", "_text", "Refused", "Ask", "Proposal"})


if __name__ == "__main__":
    unittest.main()
