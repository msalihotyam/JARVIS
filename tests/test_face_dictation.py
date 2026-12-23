"""FACEDICT1C: the dictation wrapper of the service process (fakes only; no engine, no network)."""

import ast
import contextlib
import io
import random
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import jarvis.face.dictation as dictation
import jarvis.face.net_server as net_server
import jarvis.face.port as port
from jarvis import job_sources
from jarvis.face import service_config, service_host
from tests.adversarial import HOSTILE_TEXT, each
from tests.test_face_service_host import REMOTE, fakes
from tests.test_talk_stt import wav

ROOT = Path(__file__).resolve().parents[1]
UNKNOWN = "a" * 32


def result(status, text="", reason="", truncated=False):
    return types.SimpleNamespace(status=status, text=text, reason=reason, truncated=truncated)


class FakeTranscriber:
    def __init__(self, cap=4):
        self.jobs, self.cap, self.forgot, self.n = {}, cap, [], 0

    def submit(self, body, source="pc"):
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

    def send(self, command, device=""):
        self.sent.append(command)
        return "inner"

    def counters(self):
        return {"n": 1}

    def stop(self, timeout=2.0):
        return "stopped"


class FetchSpeechPassthroughTest(unittest.TestCase):
    """FACESPEAKBIND1A2S F3: the local Predator window reaches inner.fetch_speech through the wrapper."""

    def wrap(self, inner):
        return dictation.DictationService(inner, FakeTranscriber())

    def test_present_when_inner_has_it(self):
        calls = []

        class Inner(FakeInner):
            def fetch_speech(self, *args):
                calls.append(args)
                return b"RIFF" if args[-1] == 0 else port.Refusal("not_ready")

        fetch = getattr(self.wrap(Inner()), "fetch_speech", None)
        self.assertTrue(callable(fetch))
        self.assertEqual(fetch(port.LOCAL_DEVICE, UNKNOWN, 0), b"RIFF")
        self.assertEqual(fetch(port.LOCAL_DEVICE, UNKNOWN, 1), port.Refusal("not_ready"))
        self.assertEqual(calls, [(port.LOCAL_DEVICE, UNKNOWN, 0), (port.LOCAL_DEVICE, UNKNOWN, 1)])

    def test_absent_when_inner_has_none(self):
        class Gone(FakeInner):
            fetch_speech = None

        class Text(FakeInner):
            fetch_speech = "not callable"

        class Boom(FakeInner):
            @property
            def fetch_speech(self):
                raise RuntimeError("attribute access fails")

        def check(inner):
            self.assertFalse(callable(getattr(self.wrap(inner), "fetch_speech", None)))
        each(self, [FakeInner(), Gone(), Text(), Boom()], check)

    def test_a_keyword_call_never_raises(self):
        """F2 review hit: a keyword call reaches inner instead of raising TypeError in the wrapper."""
        class Inner(FakeInner):
            def fetch_speech(self, device, job, index):
                return (device, job, index)
        got = self.wrap(Inner()).fetch_speech(port.LOCAL_DEVICE, job="a" * 32, index=2)
        self.assertEqual(got, (port.LOCAL_DEVICE, "a" * 32, 2))

    def test_a_raising_inner_fetch_answers_a_refusal(self):
        class Inner(FakeInner):
            def fetch_speech(self, *args):
                raise OSError("outbox broke")

        got = self.wrap(Inner()).fetch_speech(port.LOCAL_DEVICE, UNKNOWN, 0)
        self.assertIs(type(got), port.Refusal)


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

    def current(self, server):
        return net_server.Server._current(server, None)  # the server's own versioning, run on a stand-in

    def test_transcript_change_releases_a_waiting_view(self):  # ACC4
        server = types.SimpleNamespace(_view_lock=threading.Lock(), _service=self.svc, _version=0, _views={})
        since, _ = self.current(server)
        job = self.svc.sink("audio", "", b"1")
        steps = [lambda: None, lambda: self.t.jobs.__setitem__(job, result("done", "merhaba")),
                 lambda: self.svc.send({"name": "transcript_clear", "blob_id": job})]
        for step in steps:
            step()
            version, view = self.current(server)
            self.assertGreater(version, since)  # the waiting /view loop answers at its next poll
            self.assertEqual(self.current(server), (version, view))  # no change, no new version
            since = version

    def test_version_never_goes_backwards(self):  # NEG5 property: seeded random changes
        server = types.SimpleNamespace(_view_lock=threading.Lock(), _service=self.svc, _version=0, _views={})
        rng, other = random.Random(0x1D1C), port.present([], {"ring": "idle"}, None, "yazili", "ring", link="ok")
        version, view = self.current(server)
        for _ in range(400):
            ids = list(self.svc.sink.ids) + [UNKNOWN]
            pick = rng.randrange(5)
            if pick == 0:
                self.svc.sink("audio", "", rng.choice([b"x", b"bad"]))
            elif pick == 1:
                self.t.jobs[rng.choice(ids)] = rng.choice([result("pending"), result("done", rng.choice("ab")),
                                                           result("failed", reason="empty")])
            elif pick == 2:
                self.svc.send({"name": "transcript_clear", "blob_id": rng.choice(ids)})
            elif pick == 3:
                self.inner.answer = rng.choice([None, other])
            else:
                self.t.jobs.pop(rng.choice(ids), None)
            got, seen = self.current(server)
            self.assertEqual(got, version + (seen != view))
            version, view = got, seen

    def test_static_imports_and_forbidden_text(self):
        text = (ROOT / "jarvis" / "face" / "dictation.py").read_text(encoding="utf-8")
        tree = ast.parse(text)
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertFalse(any(isinstance(n, ast.ImportFrom) for n in ast.walk(tree)))
        self.assertEqual(names, {"collections", "time", "jarvis.face.port", "jarvis.talk_stt", "jarvis.engine_proc",
                                 "jarvis.engine_conf"})  # STTENGINE1FIX2: the engine from engines.json
        # STTENGINE1: "faster_whisper" is now the worker's --adapter argument; a whisper import stays banned above
        for bad in ("send_text", "inbox", "local_service", "socket", "urllib", "http", "subprocess",
                    "environ", "def heartbeat", "project_folders", "import whisper", "vosk", "torch"):
            self.assertNotIn(bad, text)


class HostWiringTest(unittest.TestCase):  # ACC6: the real default queue, fake servers, a temp root
    def test_host_starts_without_an_engine_and_refuses_uploads(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log, sinks = [], []
        parts, _state = fakes(log)
        serve = parts["serve"]
        parts["serve"] = lambda *a, **k: sinks.append(a[5]) or serve(*a, **k)
        host = service_host.build(Path(tmp.name), service_config.ServiceConfig(remote_bind=REMOTE), parts)
        self.assertIsNone(host.start())
        self.addCleanup(host.stop)
        self.assertEqual(len(sinks), 2)
        self.assertIs(sinks[0], sinks[1])
        each(self, sinks, lambda sink: self.assertEqual(sink("audio", "a.wav", b"RIFF").reason, "no_engine"))
        self.assertEqual(sinks[0]("file", "a.txt", b"x").reason, "unknown_device")
        got = sinks[0]("file", "a.txt", b"x", device="dev-a")
        self.assertIs(type(got), str)
        self.assertRegex(got, r"\A[0-9a-f]{32}\Z")
        self.assertIs(type(sinks[0].transcriber), job_sources.Dictations)
        self.assertIs(type(sinks[0].transcriber._inner), dictation.talk_stt.Transcriber)
        self.assertEqual(log, ["lock", "service", "loopback", "remote"])


class FileStoreSinkTest(unittest.TestCase):  # FILEBLOB1: kind "file" goes to the store, audio as before
    def setUp(self):
        from jarvis.face.file_blobs import FileBlobs
        self.t, self.store = FakeTranscriber(), FileBlobs(clock=lambda: 0.0)
        self.svc = dictation.DictationService(FakeInner(), self.t, files=self.store)

    def test_files_is_the_store_and_read_only(self):
        self.assertIs(self.svc.files, self.store)
        self.assertIs(self.svc.sink.files, self.store)
        with self.assertRaises(AttributeError):
            self.svc.files = None
        self.assertIsNone(dictation.DictationService(FakeInner(), self.t).files)

    def test_a_file_goes_to_the_store_never_to_the_transcriber_or_the_view(self):
        got = self.svc.sink("file", "a.txt", b"x", device="dev-a")
        self.assertRegex(got, r"\A[0-9a-f]{32}\Z")
        self.assertEqual((self.t.jobs, list(self.svc.sink.ids), self.svc.view().transcripts), ({}, [], ()))
        self.assertIsNone(self.store.take(got, "dev-b"))
        self.assertEqual(self.store.take(got, "dev-a"), ("a.txt", b"x"))

    def test_store_refusals_become_port_refusals(self):
        cases = [(("", "a.txt", b"x"), "unknown_device"), (("d", "a.txt", "x"), "bad_input"),
                 (("d", 7, b"x"), "bad_input")]

        def check(case):
            (device, name, body), reason = case
            got = self.svc.sink("file", name, body, device=device)
            self.assertEqual(got, port.Refusal(reason))
        each(self, cases, check)
        for _ in range(4):
            self.svc.sink("file", "a.txt", b"x", device="d")
        self.assertEqual(self.svc.sink("file", "a.txt", b"x", device="d"), port.Refusal("too_many"))

    def test_a_broken_store_answer_is_sink_error(self):
        answers = [("", ""), ("A" * 32, ""), ("", 7), None, ("x",), ("a" * 31, "")]

        def check(answer):
            self.svc.sink.files = types.SimpleNamespace(put=lambda *a: answer)
            self.assertEqual(self.svc.sink("file", "a.txt", b"x", device="d"), port.Refusal("sink_error"))
        each(self, answers, check)

    def test_audio_is_unchanged_with_a_store_present(self):
        bare = dictation.DictationService(FakeInner(), FakeTranscriber())
        for body in (b"wav", b"bad", b"wav"):
            self.assertEqual(self.svc.sink("audio", "a.wav", body, device="d"), bare.sink("audio", "a.wav", body))
        self.assertEqual(list(self.t.jobs), list(bare.sink.transcriber.jobs))
        self.assertEqual(repr(self.store), "FileBlobs(pending=0, bytes=0)")


def engine_code_gaps(source):
    """What lets a reason of engine_proc.py pass the literal check unseen: Refused(reason) outside _fault, a
    _fault that binds reason again, or the name Refused anywhere but in a direct call or an isinstance check."""
    def named(node, text):  # any string field: a name, an argument, an import or except alias, a string constant
        return any(value == text for _, value in ast.iter_fields(node))

    tree = ast.parse(source)
    nodes = list(ast.walk(tree))
    calls = [node for node in nodes if isinstance(node, ast.Call)]
    faults = [node for node in nodes if isinstance(node, ast.FunctionDef) and node.name == "_fault"]
    inside = [node for fault in faults for node in ast.walk(fault)]
    gaps = [f"outside _fault: {node.lineno}" for node in calls
            if ast.unparse(node) == "Refused(reason)" and node not in inside]
    params = [arg for fault in faults for arg in fault.args.args]
    gaps += [f"reason bound in _fault: {node.lineno}" for node in inside if named(node, "reason") and node not in params
             and not isinstance(node, (ast.Constant, ast.Attribute, ast.keyword))
             and not (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load))]
    fine = [node.func for node in calls]
    fine += [node.args[1] for node in calls if ast.unparse(node.func) == "isinstance" and len(node.args) == 2]
    fine = [node for node in fine if isinstance(node, ast.Name)]
    fine += [node for node in tree.body if isinstance(node, ast.ClassDef)]  # its own definition
    return gaps + [f"Refused used: {getattr(node, 'lineno', 0)}" for node in nodes
                   if named(node, "Refused") and node not in fine]


class EngineRefusalTest(unittest.TestCase):  # DICTREASON1: a Refused is engine_error with one code-only line
    SECRET = "C:/Users/secret/talk/stt/a.wav"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    @staticmethod
    def checked(answer):
        return dictation._Checked(dictation.engine_proc.Stt(types.SimpleNamespace(request=lambda kind, body: answer)))

    def queue_result(self, engine):
        queue = dictation.talk_stt.Transcriber(engine, None, lambda: 1234, self.root / "talk" / "stt", dictation.talk_stt.Limits())
        self.addCleanup(queue.close)
        job = queue.submit(wav())
        deadline = time.monotonic() + 30.0
        while True:
            got = queue.result(job)
            if got.status != "pending":
                return got
            if time.monotonic() >= deadline:
                self.fail("no terminal result")
            time.sleep(0.005)

    def test_a_refused_prints_its_code_only_and_the_job_fails_engine_error(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            got = self.queue_result(self.checked(dictation.engine_proc.Refused("engine_error", detail=self.SECRET)))
        self.assertEqual((got.status, got.reason), ("failed", "engine_error"))
        self.assertEqual(out.getvalue(), "stt: engine_refused engine_error\n")
        self.assertNotIn("secret", out.getvalue())

    def test_a_str_passes_through(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            got = self.queue_result(self.checked("merhaba"))
        self.assertEqual((got.status, got.text), ("done", "merhaba"))
        self.assertEqual(out.getvalue(), "")

    def test_any_other_answer_is_returned_as_is(self):
        def check(value):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertIs(self.checked(value)("a.wav"), value)
            self.assertEqual(out.getvalue(), "")
        each(self, ("merhaba", "", None, b"merhaba", 5, ["x"], object()), check)

    def test_hostile_reasons_print_refused_never_the_text(self):
        def check(reason):
            with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(dictation._EngineRefused):
                self.checked(dictation.engine_proc.Refused(reason, detail=self.SECRET))("a.wav")
            self.assertEqual(out.getvalue(), "stt: engine_refused refused\n")
        each(self, ("x" * 33, "a" * 32, "a b", "no-engine", "", self.SECRET, None, 5, b"no_engine", ["x"])
             + tuple(HOSTILE_TEXT), check)

    def test_engine_codes_print_as_is(self):  # DICTREASON1-PS: the accept side of the code check
        def check(reason):
            with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(dictation._EngineRefused):
                self.checked(dictation.engine_proc.Refused(reason, detail=self.SECRET))("a.wav")
            self.assertEqual(out.getvalue(), f"stt: engine_refused {reason}\n")
        each(self, ("engine_down", "bad_frame", "crashed", "stale_reply", "bad_input", "bad_request", "engine_error",
                    "no_engine", "relative_path", "timeout"), check)

    def test_engine_codes_match_engine_proc_literals(self):
        tree = ast.parse((ROOT / "jarvis" / "engine_proc.py").read_text(encoding="utf-8"))
        literals, computed = set(), []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if name not in ("Refused", "_fault"):  # _fault(reason) answers Refused(reason)
                continue
            first = node.args[0] if node.args else None
            if isinstance(first, ast.Constant) and type(first.value) is str:
                literals.add(first.value)
            else:
                computed.append(ast.unparse(node))
        self.assertEqual(literals, dictation.ENGINE_CODES)
        self.assertEqual(computed, ["Refused(reason)"])  # the one in _fault: a new computed reason needs a look here
        self.assertEqual(engine_code_gaps(self.engine_source()), [])

    @staticmethod
    def engine_source():
        return (ROOT / "jarvis" / "engine_proc.py").read_text(encoding="utf-8")

    def test_neg_reassigned_reason_is_seen(self):  # POLT3: CDX-DICTPOL1 F1
        source, head = self.engine_source(), "    def _fault(self, reason):\n"
        self.assertEqual(source.count(head), 1)

        def check(line):
            gaps = engine_code_gaps(source.replace(head, f"{head}        {line}\n"))
            self.assertEqual([gap.split(":")[0] for gap in gaps], ["reason bound in _fault"])
        each(self, ("reason = 'new_code'", "reason += '_new'", "x = (reason := 'new_code')", "import os as reason",
                    "for reason in ('new_code',): pass", "with self._lock as reason: pass"), check)
        moved = source.replace(head, f"    def _other(self, reason):\n        return Refused(reason)\n\n{head}")
        self.assertEqual([gap.split(":")[0] for gap in engine_code_gaps(moved)], ["outside _fault"])

    def test_neg_renamed_refused_is_seen(self):  # POLT3: CDX-DICTPOL1 F2
        def check(line):
            gaps = engine_code_gaps(f"{self.engine_source()}\n{line}\n")
            self.assertEqual([gap.split(":")[0] for gap in gaps], ["Refused used"])
        each(self, ("refuse = Refused; refuse('new_code')", "class Other(Refused): pass", "make = [Refused]",
                    "def make(kind=Refused): return kind('new_code')", "globals()['Refused']('new_code')",
                    "from jarvis.engine_proc import Refused as refuse", "engine_proc.Refused('new_code')",
                    "isinstance(Refused, type)"), check)

    def test_code_limit_is_32_characters(self):  # POLT3: CDX-DICTPOL1 F3; ENGINE_CODES hides the limit in _Checked
        self.assertEqual(dictation._code("a" * 32), "a" * 32)
        self.assertEqual(dictation._code("a" * 33), "refused")

    def test_unknown_engine_reason_prints_refused(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            got = self.queue_result(self.checked(dictation.engine_proc.Refused("some_new_code")))
        self.assertEqual((got.status, got.reason), ("failed", "engine_error"))
        self.assertEqual(out.getvalue(), "stt: engine_refused refused\n")

    def test_known_engine_reason_prints_itself(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            got = self.queue_result(self.checked(dictation.engine_proc.Refused("engine_down")))
        self.assertEqual((got.status, got.reason), ("failed", "engine_error"))
        self.assertEqual(out.getvalue(), "stt: engine_refused engine_down\n")

    def test_a_raising_print_still_fails_engine_error(self):
        with mock.patch("builtins.print", side_effect=OSError("no console")) as printed:
            got = self.queue_result(self.checked(dictation.engine_proc.Refused("engine_error")))
        self.assertEqual((got.status, got.reason), ("failed", "engine_error"))
        self.assertTrue(printed.called)

    def test_the_configured_engine_is_wrapped(self):
        stt = dictation.engine_proc.Stt(types.SimpleNamespace(request=lambda kind, body: "x"))
        conf = {"stt": (("venv", "script.py", "model"), "")}
        with mock.patch.object(dictation.engine_conf, "load", return_value=conf), \
                mock.patch.object(dictation.engine_proc, "stt", return_value=stt):
            got = dictation._engine(self.root, self.root)
        self.assertIs(type(got), dictation._Checked)
        self.assertIs(got.inner, stt)
        self.assertIs(got.engine, stt.engine)


if __name__ == "__main__":
    unittest.main()
