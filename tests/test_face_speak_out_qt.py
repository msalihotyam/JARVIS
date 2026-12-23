"""FACEPLAYQT1: the Qt audio output adapter, with a fake sink factory only (QtMultimedia is never imported)."""
import ast
import enum
import inspect
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

from jarvis.face import speak_out_qt as so
from jarvis.face import speak_player as sp
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each

MODULE = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "speak_out_qt.py"
BAD, NO_OUTPUT = so.Refused("bad_audio"), so.Refused("no_output")


def le(value, size):
    return value.to_bytes(size, "little")


def wav(rate=16000, channels=1, bits=16, kind=1, data=b"\x01\x00" * 8, align=None, byte_rate=None, fmt_size=16,
        order="fd", riff_extra=0):
    align = channels * bits // 8 if align is None else align
    byte_rate = rate * align if byte_rate is None else byte_rate
    fmt_body = (le(kind, 2) + le(channels, 2) + le(rate, 4) + le(byte_rate, 4) + le(align, 2) + le(bits, 2))[:fmt_size]
    chunks = {"f": b"fmt " + le(fmt_size, 4) + fmt_body, "d": b"data" + le(len(data), 4) + data}
    body = b"WAVE" + b"".join(chunks[c] for c in order)
    return b"RIFF" + le(len(body) + riff_extra, 4) + body


class FakeSink:
    def __init__(self, fail_start=False):
        self.on_state, self.stops, self.fail_start = None, 0, fail_start

    def start(self, on_state):
        if self.fail_start:
            raise OSError("device gone")
        self.on_state = on_state

    def stop(self):
        self.stops += 1


class FakeFactory:
    def __init__(self, result="sink"):
        self.result, self.calls, self.sinks = result, [], []

    def __call__(self, rate, pcm):
        self.calls.append((rate, pcm))
        if isinstance(self.result, BaseException):
            raise self.result
        if self.result == "sink":
            self.sinks.append(FakeSink())
            return self.sinks[-1]
        return self.result


class Rig:
    """The adapter wired like the shell wires it: on_done -> Player.chunk_done, on_error -> Player.stop (posted)."""

    def __init__(self, audio=None, factory=None):
        self.audio = {} if audio is None else audio
        self.factory = factory or FakeFactory()
        self.queue, self.done, self.errors = [], [], []
        self.out = so.QtOutput(self.source, self.on_done, self.on_error, factory=self.factory, post=self.queue.append)
        self.player = sp.Player(self.out)

    def source(self, job_id, index):
        return self.audio.get((job_id, index), wav())

    def on_done(self, job_id, index):
        self.done.append((job_id, index))
        self.player.chunk_done(job_id, index)

    def on_error(self, job_id, index, refused):
        self.errors.append((job_id, index, refused))
        self.player.stop()

    def flush(self):
        while self.queue:
            self.queue.pop(0)()


class ContractTest(unittest.TestCase):
    def test_good_wav_plays_its_pcm_at_its_rate(self):
        for rate in (16000, 22050, 48000):
            with self.subTest(rate=rate):
                factory = FakeFactory()
                out = so.QtOutput(lambda j, i: wav(rate=rate, data=b"\x02\x00" * 4), lambda j, i: None, factory=factory)
                self.assertEqual(out.play("a", 0), "playing")
                self.assertEqual(factory.calls, [(rate, b"\x02\x00" * 4)])

    def test_each_contract_line_refuses_bad_audio_and_plays_nothing(self):
        big = wav(data=b"\x00\x00" * (so.MAX_BYTES // 2))
        cases = {
            "riff magic": b"RIFX" + wav()[4:], "wave magic": wav()[:8] + b"WAVX" + wav()[12:],
            "riff size": wav(riff_extra=2), "truncated": wav()[:-2], "over 2 MiB": big,
            "float": wav(kind=3), "extensible": wav(kind=0xFFFE), "stereo": wav(channels=2),
            "8 bit": wav(bits=8), "24 bit": wav(bits=24), "rate low": wav(rate=15999), "rate high": wav(rate=48001),
            "align": wav(align=4, byte_rate=32000), "byte rate": wav(byte_rate=16000),
            "fmt short": wav(fmt_size=14), "data first": wav(order="df"), "no data": wav(order="f"),
            "no fmt": wav(order="d"), "two fmt": wav(order="ffd"), "empty data": wav(data=b""),
            "odd data": wav(data=b"\x01\x00\x01"), "chunk overrun": wav()[:40] + le(10**6, 4) + wav()[44:],
            "short": b"RIFF", "empty": b"",
        }
        self.assertGreater(len(big), so.MAX_BYTES)
        for name, data in cases.items():
            with self.subTest(case=name):
                factory = FakeFactory()
                out = so.QtOutput(lambda j, i, d=data: d, lambda j, i: None, factory=factory)
                self.assertEqual(so.check_wav(data), BAD)
                self.assertEqual(out.play("a", 0), BAD)
                self.assertEqual(factory.calls, [])

    def test_broken_header_is_bad_audio_even_without_a_device(self):  # negative 1
        out = so.QtOutput(lambda j, i: b"RIFF\xff\xff\xff\xffWAVEjunk", lambda j, i: None, factory=FakeFactory(None))
        self.assertEqual(out.play("a", 0), BAD)

    def test_hostile_source_values_are_bad_audio(self):
        def check(value):
            out = so.QtOutput(lambda j, i: value, lambda j, i: None, factory=FakeFactory())
            self.assertEqual(out.play("a", 0), BAD)
        each(self, (*HOSTILE_TEXT, *HOSTILE_NUMBERS, *HOSTILE_JSON, bytearray(wav()), memoryview(wav())), check)

    def test_failing_source_and_hostile_ids_never_raise(self):
        def boom(job_id, index):
            raise OSError("gone")
        self.assertEqual(so.QtOutput(boom, lambda j, i: None, factory=FakeFactory()).play("a", 0), BAD)
        each(self, HOSTILE_TEXT, lambda v: self.assertIn(
            so.QtOutput(lambda j, i: wav(), lambda j, i: None, factory=FakeFactory()).play(v, v), ("playing",)))


class NoOutputTest(unittest.TestCase):
    def test_no_device_no_qtmultimedia_or_a_failing_sink_is_no_output(self):
        for name, factory in (("no device", FakeFactory(None)), ("no QtMultimedia", FakeFactory(ImportError("Qt"))),
                              ("device error", FakeFactory(RuntimeError("x")))):
            with self.subTest(case=name):
                self.assertEqual(so.QtOutput(lambda j, i: wav(), lambda j, i: None, factory=factory).play("a", 0),
                                 NO_OUTPUT)
        factory = FakeFactory(FakeSink(fail_start=True))
        out = so.QtOutput(lambda j, i: wav(), lambda j, i: None, factory=factory)
        self.assertEqual(out.play("a", 0), NO_OUTPUT)
        self.assertEqual(factory.result.stops, 1)

    def test_window_opens_without_qtmultimedia(self):  # A2: nothing Qt at import or construction
        loaded = "PySide6.QtMultimedia" in sys.modules
        out = so.QtOutput(lambda j, i: wav(), lambda j, i: None)
        self.assertEqual(out.stop(), "stopped")
        self.assertEqual("PySide6.QtMultimedia" in sys.modules, loaded)
        top = [n for n in ast.parse(MODULE.read_text(encoding="utf-8")).body if isinstance(n, (ast.Import, ast.ImportFrom))]
        self.assertEqual([(n.module, [a.name for a in n.names]) for n in top], [("dataclasses", ["dataclass"])])

    def test_a_refusal_is_posted_to_on_error_never_called_inside_play(self):
        rig = Rig(factory=FakeFactory(None))
        rig.player.new_job("a")
        rig.player.chunk_ready("a", 0)
        self.assertEqual((rig.errors, rig.player.state), ([], sp.PLAYING))  # the Player ignores play()'s result
        rig.flush()
        self.assertEqual(rig.errors, [("a", 0, NO_OUTPUT)])
        self.assertEqual(rig.player.state, sp.STOPPED)  # Sustur is not left showing over silence

    def test_a_stale_posted_refusal_is_dropped(self):
        rig = Rig(audio={("a", 0): b"junk"})
        rig.player.new_job("a")
        rig.player.chunk_ready("a", 0)
        rig.player.new_job("b")
        rig.player.chunk_ready("b", 0)
        rig.flush()
        self.assertEqual((rig.errors, rig.player.state, rig.player.job_id), ([], sp.PLAYING, "b"))

    def test_a_sink_error_while_playing_is_no_output(self):
        rig = Rig()
        rig.player.new_job("a")
        rig.player.chunk_ready("a", 0)
        rig.factory.sinks[0].on_state("error")
        rig.flush()
        self.assertEqual((rig.done, rig.errors, rig.player.state), ([], [("a", 0, NO_OUTPUT)], sp.STOPPED))


class StopTest(unittest.TestCase):
    def test_finished_chunk_advances_the_player(self):
        rig = Rig()
        rig.player.new_job("a")
        rig.player.chunk_ready("a", 0)
        rig.player.chunk_ready("a", 1)
        rig.factory.sinks[0].on_state("active")
        self.assertEqual(rig.done, [])
        rig.factory.sinks[0].on_state("idle")
        self.assertEqual(rig.done, [("a", 0)])
        self.assertEqual((len(rig.factory.sinks), rig.player.state), (2, sp.PLAYING))
        rig.factory.sinks[0].on_state("idle")  # the same chunk finishing twice counts once
        self.assertEqual(rig.done, [("a", 0)])

    def test_stop_cuts_at_once(self):
        rig = Rig()
        rig.player.new_job("a")
        rig.player.chunk_ready("a", 0)
        self.assertEqual(rig.player.stop(), sp.STOPPED)
        self.assertEqual(rig.factory.sinks[0].stops, 1)

    def test_late_finished_after_stop_changes_nothing(self):  # negative 2
        rig = Rig()
        rig.player.new_job("a")
        rig.player.chunk_ready("a", 0)
        rig.player.chunk_ready("a", 1)
        rig.player.stop()
        before = (rig.player.state, rig.player.job_id, rig.player._next)
        rig.factory.sinks[0].on_state("idle")
        rig.factory.sinks[0].on_state("error")
        rig.flush()
        self.assertEqual((rig.done, rig.errors, len(rig.factory.sinks)), ([], [], 1))
        self.assertEqual((rig.player.state, rig.player.job_id, rig.player._next), before)

    def test_late_finished_of_an_old_job_does_not_touch_the_new_job(self):  # race: Sustur then a new answer
        rig = Rig()
        rig.player.new_job("a")
        rig.player.chunk_ready("a", 0)
        rig.player.new_job("b")
        rig.player.chunk_ready("b", 0)
        rig.factory.sinks[0].on_state("idle")
        self.assertEqual((rig.done, rig.player.state, rig.player.job_id, rig.player._next), ([], sp.PLAYING, "b", 0))
        rig.factory.sinks[1].on_state("idle")
        self.assertEqual(rig.done, [("b", 0)])

    def test_failing_callbacks_never_raise(self):
        def boom(*args):
            raise OSError("x")
        out = so.QtOutput(lambda j, i: wav(), boom, boom, factory=FakeFactory(), post=boom)
        self.assertEqual(out.play("a", 0), "playing")
        out._sink.on_state("idle")
        self.assertEqual(so.QtOutput(lambda j, i: b"", boom, boom, factory=FakeFactory(), post=boom).play("a", 0), BAD)


class FakeSignal:
    def __init__(self, log):
        self.log, self.slots = log, []

    def connect(self, slot):
        self.slots.append(slot)

    def disconnect(self, slot):
        self.log.append("disconnect")
        self.slots.remove(slot)


class FakeQAudioSink:
    def __init__(self, log, fail=False):
        self.log, self.fail, self.stateChanged = log, fail, FakeSignal(log)

    def start(self, buffer):
        self.log.append("start")

    def stop(self):
        self.log.append("stop")
        if self.fail:
            raise RuntimeError("backend gone")


class FakeBuffer:
    def __init__(self, log, fail=False):
        self.log, self.fail = log, fail

    def size(self):
        return 16

    def seek(self, pos):
        self.log.append(("seek", pos))
        if self.fail:
            raise RuntimeError("seek")

    def close(self):
        self.log.append("close")


class QtSinkStopTest(unittest.TestCase):  # TTSQBUF1: the buffer stays open at EOF after stop
    def make(self, fail=False):
        log = []
        return log, so._QtSink(FakeQAudioSink(log, fail), FakeBuffer(log, fail), object())

    def test_stop_order_is_disconnect_stop_then_seek_to_end_never_close(self):
        log, sink = self.make()
        sink.start(lambda word: None)
        sink.stop()
        self.assertEqual(log, ["start", "disconnect", "stop", ("seek", 16)])
        self.assertEqual(sink._sink.stateChanged.slots, [])

    def test_stop_twice_is_safe_and_never_closes(self):
        log, sink = self.make()
        sink.start(lambda word: None)
        sink.stop()
        sink.stop()  # the slot is already gone: a second disconnect raises inside _call
        self.assertNotIn("close", log)
        self.assertEqual(log.count(("seek", 16)), 2)

    def test_a_raising_stop_or_seek_is_swallowed(self):
        log, sink = self.make(fail=True)
        sink.start(lambda word: None)
        self.assertIsNone(sink.stop())
        self.assertEqual(log, ["start", "disconnect", "stop", ("seek", 16)])

    def test_stop_before_start_still_seeks_to_end(self):
        log, sink = self.make()
        sink.stop()
        self.assertEqual(log, ["stop", ("seek", 16)])

    def test_factory_parents_the_buffer_to_the_sink_and_never_closes_it(self):  # F2, static: no audio device
        tree = ast.parse(MODULE.read_text(encoding="utf-8"))
        factory = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_qt_factory")
        calls = {ast.unparse(n): n.lineno for n in ast.walk(factory) if isinstance(n, ast.Call)}
        self.assertLess(calls["buffer.setParent(qsink)"], calls["_QtSink(qsink, buffer, QAudio)"])
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertNotIn("close", attrs)

    def rig(self):  # QAUDIOSLOT1: a real _QtSink over a fake QAudioSink that reports its own state and error
        log, made = [], []

        def factory(rate, pcm):
            made.append(so._QtSink(StatefulQAudioSink(log), FakeBuffer(log), FAKE_QAUDIO))
            return made[-1]
        done = []
        out = so.QtOutput(lambda j, i: wav(), lambda j, i: done.append((j, i)), factory=factory, post=lambda fn: None)
        self.assertEqual(out.play("a", 0), "playing")
        qsink = made[0]._sink
        (slot,) = qsink.stateChanged.slots
        return out, qsink, slot, done

    def test_state_slot_takes_no_argument_and_reports_idle_exactly_once(self):  # QAUDIOSLOT1 (a)
        out, qsink, slot, done = self.rig()
        self.assertEqual(list(inspect.signature(slot).parameters), [])  # PySide never converts QAudio::State
        slot()  # ActiveState: still playing
        self.assertEqual(done, [])
        qsink.state_now = FAKE_QAUDIO.State.IdleState
        slot()
        slot()  # a second idle after the chunk ended is dropped
        self.assertEqual(done, [("a", 0)])

    def test_late_state_change_after_stop_changes_nothing(self):  # QAUDIOSLOT1 (c)
        out, qsink, slot, done = self.rig()
        out.stop()
        self.assertEqual(qsink.stateChanged.slots, [])
        for state in (FAKE_QAUDIO.State.IdleState, FAKE_QAUDIO.State.StoppedState):
            qsink.state_now, qsink.error_now = state, "IOError"
            slot()
        self.assertEqual(done, [])

    def test_state_or_error_raising_reports_error_and_never_raises(self):  # QAUDIOSLOT1 (d)
        def boom():
            raise RuntimeError("backend gone")
        for attr in ("state", "error"):
            with self.subTest(raising=attr):
                errors = []
                qsink = StatefulQAudioSink([])
                qsink.state_now = FAKE_QAUDIO.State.StoppedState
                setattr(qsink, attr, boom)
                sink = so._QtSink(qsink, FakeBuffer([]), FAKE_QAUDIO)
                sink.start(errors.append)
                self.assertIsNone(qsink.stateChanged.slots[0]())
                self.assertEqual(errors, ["error"])


FAKE_QAUDIO = SimpleNamespace(State=enum.Enum("State", "ActiveState IdleState StoppedState"),
                              Error=enum.Enum("Error", "NoError IOError"))


class StatefulQAudioSink(FakeQAudioSink):
    def __init__(self, log, fail=False):
        super().__init__(log, fail)
        self.state_now, self.error_now = FAKE_QAUDIO.State.ActiveState, "NoError"

    def state(self):  # another class than FAKE_QAUDIO's enums, like QtAudio vs QAudio: equal only by name
        return SimpleNamespace(name=self.state_now.name)

    def error(self):
        return SimpleNamespace(name=self.error_now)


class NoDiskTest(unittest.TestCase):
    def test_playing_writes_nothing_to_disk(self):  # A3
        writes, active = [], [True]

        def hook(event, args):
            if not active[0]:
                return
            if event == "open" and len(args) > 1 and isinstance(args[1], str) and set(args[1]) & set("wax+"):
                writes.append(args)
            if event == "open" and len(args) > 2 and isinstance(args[2], int) and args[2] & 0o3:  # os.open write flags
                writes.append(args)
            if event.startswith("tempfile."):
                writes.append(event)
        sys.addaudithook(hook)  # an audit hook cannot be removed: it goes quiet after the test
        try:
            rig = Rig()
            rig.player.new_job("a")
            rig.player.chunk_ready("a", 0)
            rig.factory.sinks[0].on_state("idle")
            rig.player.stop()
        finally:
            active[0] = False
        self.assertEqual(writes, [])

    def test_module_has_no_file_or_temp_api(self):
        tree = ast.parse(MODULE.read_text(encoding="utf-8"))
        modules = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        modules |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertFalse(modules & {"os", "io", "pathlib", "tempfile", "shutil", "wave", "struct"})
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}  # builtin open(); QBuffer.open is memory
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse(names & {"open", "QFile", "QTemporaryFile"})
        self.assertFalse(attrs & {"QFile", "QTemporaryFile", "setFileName", "write_bytes", "write_text"})


class StaticTest(unittest.TestCase):
    def test_no_port_no_forbidden_names(self):
        source = MODULE.read_text(encoding="utf-8")
        tree = ast.parse(source)
        modules = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        modules |= {f"{n.module}.{a.name}" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        self.assertFalse({m for m in modules if "port" in m.split(".") or m.startswith("jarvis")})
        for name in ("brain" + "_fs", "talk" + "_card", "def " + "heartbeat", "project" + "_folders"):
            self.assertNotIn(name, source)

    def test_adapter_matches_the_player_interface(self):  # A1
        out = so.QtOutput(lambda j, i: wav(), lambda j, i: None, factory=FakeFactory())
        self.assertEqual(sorted(n for n in ("play", "stop") if callable(getattr(out, n, None))), ["play", "stop"])
        player = sp.Player(out)
        player.new_job("a")
        self.assertEqual((player.chunk_ready("a", 0), player.stop()), (sp.PLAYING, sp.STOPPED))


class ActiveStampTest(unittest.TestCase):
    """FIRSTANSWIRE1: on_active says the device started on a chunk that still plays, and nothing else."""

    def rig(self, on_active):
        factory, queue, done = FakeFactory(), [], []
        out = so.QtOutput(lambda j, i: wav(), lambda j, i: done.append((j, i)), factory=factory, post=queue.append,
                          on_active=on_active)
        self.assertEqual(out.play("a", 0), "playing")
        return out, factory, queue, done

    def fire(self, sink, queue, word):
        sink.on_state(word)
        while queue:
            queue.pop(0)()

    def test_late_active_of_stopped_sink_ignored(self):
        seen = []
        out, factory, queue, done = self.rig(lambda j, i: seen.append((j, i)))
        old = factory.sinks[0]
        out.stop()
        self.fire(old, queue, "active")
        self.assertEqual(seen, [])  # stopped
        self.assertEqual(out.play("b", 1), "playing")
        self.fire(old, queue, "active")
        self.assertEqual(seen, [])  # replaced: the old sink's word is not the new chunk's start
        self.fire(factory.sinks[-1], queue, "active")
        self.assertEqual(seen, [("b", 1)])
        self.assertEqual(done, [])  # active never ends a chunk

    def test_another_word_is_no_start(self):
        seen = []
        _, factory, queue, done = self.rig(lambda j, i: seen.append((j, i)))
        for word in ("other", "idle"):
            self.fire(factory.sinks[0], queue, word)
        self.assertEqual((seen, done), ([], [("a", 0)]))

    def test_a_raising_on_active_never_disturbs_the_playback(self):
        def boom(job, index):
            raise RuntimeError("boom")
        _, factory, queue, done = self.rig(boom)
        self.fire(factory.sinks[0], queue, "active")
        self.fire(factory.sinks[0], queue, "idle")
        self.assertEqual(done, [("a", 0)])

    def test_only_the_active_state_is_a_start(self):
        words = []
        error = SimpleNamespace(name=FAKE_QAUDIO.Error.NoError.name)
        for name in ("ActiveState", "SuspendedState", "StoppedState", "IdleState"):
            state = SimpleNamespace(name=name)
            sink = so._QtSink(SimpleNamespace(state=lambda s=state: s, error=lambda: error), None, FAKE_QAUDIO)
            sink._on_state = words.append
            sink._changed()  # what Qt calls on every state change
        self.assertEqual(words, ["active", "other", "other", "idle"])

    def test_a_sink_that_fails_on_the_second_look_is_no_start(self):
        def states():
            yield SimpleNamespace(name="ActiveState")
            raise RuntimeError("deleted")
        look, words = states(), []
        sink = so._QtSink(SimpleNamespace(state=lambda: next(look)), None, FAKE_QAUDIO)
        sink._on_state = words.append
        sink._changed()
        self.assertEqual(words, ["other"])


if __name__ == "__main__":
    unittest.main()
