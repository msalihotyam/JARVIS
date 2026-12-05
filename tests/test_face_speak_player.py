"""FACEPLAY1: the window player state machine, with a fake audio adapter only."""
import ast
import unittest
from pathlib import Path

from jarvis.face import speak_player as sp
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

MODULE = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "speak_player.py"


class FakeAdapter:
    def __init__(self, fail_play=False, fail_stop=False):
        self.calls, self.fail_play, self.fail_stop = [], fail_play, fail_stop

    def play(self, job_id, index):
        self.calls.append(("play", job_id, index))
        if self.fail_play:
            raise OSError("device gone")

    def stop(self):
        self.calls.append(("stop",))
        if self.fail_stop:
            raise OSError("device gone")

    def plays(self):
        return [c[1:] for c in self.calls if c[0] == "play"]

    def stops(self):
        return sum(1 for c in self.calls if c[0] == "stop")


def player_in(state):
    adapter = FakeAdapter()
    player = sp.Player(adapter)
    if state != sp.IDLE:
        player.new_job("a")
    if state == sp.PLAYING:
        player.chunk_ready("a", 0)
    if state == sp.STOPPED:
        player.stop()
    assert player.state == state, (state, player.state)
    return player, adapter


class StatesTest(unittest.TestCase):
    def test_states_are_the_four(self):  # A1
        self.assertEqual(sp.STATES, ("idle", "buffering", "playing", "stopped"))
        for state in sp.STATES:
            self.assertEqual(player_in(state)[0].state, state)

    def test_stop_and_mic_on_from_every_state(self):  # A2, A3
        for state in sp.STATES:
            for event in ("stop", "mic_on"):
                with self.subTest(state=state, event=event):
                    player, adapter = player_in(state)
                    before = adapter.stops()
                    self.assertEqual(getattr(player, event)(), sp.STOPPED)
                    self.assertEqual(player.state, sp.STOPPED)
                    self.assertEqual(adapter.stops(), before + 1)
                    self.assertFalse(player.sustur_visible())

    def test_stopped_does_not_resume_on_a_chunk(self):
        player, adapter = player_in(sp.STOPPED)
        self.assertEqual(player.chunk_ready("a", 1), sp.Refused("stale job"))
        self.assertEqual(player.state, sp.STOPPED)
        self.assertEqual(player.new_job("b"), sp.BUFFERING)
        self.assertEqual(player.chunk_ready("b", 0), sp.PLAYING)
        self.assertEqual(adapter.plays(), [("b", 0)])

    def test_sustur_visible_only_in_playing(self):  # A6
        for state in sp.STATES:
            with self.subTest(state=state):
                self.assertEqual(player_in(state)[0].sustur_visible(), state == sp.PLAYING)


class JobTest(unittest.TestCase):
    def test_new_job_stops_the_old_job(self):  # A4
        player, adapter = player_in(sp.PLAYING)
        self.assertEqual(player.new_job("b"), sp.BUFFERING)
        self.assertEqual(adapter.stops(), 1)
        self.assertEqual(player.job_id, "b")

    def test_late_chunk_of_old_job_is_ignored(self):  # N1
        player, adapter = player_in(sp.PLAYING)
        player.new_job("b")
        self.assertEqual(player.chunk_ready("a", 1), sp.Refused("stale job"))
        self.assertEqual(player.chunk_done("a", 0), sp.Refused("not the playing chunk"))
        self.assertEqual(player.state, sp.BUFFERING)
        self.assertEqual(adapter.plays(), [("a", 0)])

    def test_chunk_before_any_job_is_ignored(self):
        player, adapter = player_in(sp.IDLE)
        self.assertEqual(player.chunk_ready("a", 0), sp.Refused("stale job"))
        self.assertEqual((player.state, adapter.calls), (sp.IDLE, []))


class OrderTest(unittest.TestCase):
    def test_chunks_play_in_order_and_a_gap_waits(self):  # A2, A5, N2
        player, adapter = player_in(sp.BUFFERING)
        self.assertEqual(player.chunk_ready("a", 2), sp.BUFFERING)
        self.assertEqual(player.chunk_ready("a", 1), sp.BUFFERING)
        self.assertEqual(adapter.plays(), [])  # out of order: waited for, not played
        self.assertEqual(player.chunk_ready("a", 0), sp.PLAYING)
        self.assertEqual(player.chunk_done("a", 0), sp.PLAYING)
        self.assertEqual(player.chunk_done("a", 1), sp.PLAYING)
        self.assertEqual(player.chunk_done("a", 2), sp.BUFFERING)  # chunk 3 missing: wait, never skip
        self.assertEqual(player.chunk_ready("a", 4), sp.BUFFERING)
        self.assertEqual(adapter.plays(), [("a", 0), ("a", 1), ("a", 2)])
        self.assertEqual(player.chunk_ready("a", 3), sp.PLAYING)
        self.assertEqual(player.chunk_done("a", 3), sp.PLAYING)
        self.assertEqual(adapter.plays(), [("a", 0), ("a", 1), ("a", 2), ("a", 3), ("a", 4)])

    def test_done_for_a_chunk_that_is_not_playing_is_ignored(self):
        player, adapter = player_in(sp.PLAYING)
        self.assertEqual(player.chunk_done("a", 1), sp.Refused("not the playing chunk"))
        self.assertEqual(player.chunk_ready("a", 0), sp.Refused("already played"))
        self.assertEqual((player.state, adapter.plays()), (sp.PLAYING, [("a", 0)]))


class RefusalTest(unittest.TestCase):
    def test_hostile_index_is_refused_without_change(self):
        player, adapter = player_in(sp.BUFFERING)

        def check(value):
            self.assertEqual(player.chunk_ready("a", value), sp.Refused("bad chunk"))
            self.assertEqual(player.chunk_done("a", value), sp.Refused("bad chunk"))
            self.assertEqual(player.state, sp.BUFFERING)
        each(self, HOSTILE_NUMBERS + (-1, sp.MAX_CHUNKS, 1.0), check)
        self.assertEqual(adapter.calls, [])

    def test_hostile_job_id_never_raises(self):
        def check(value):
            player, _ = player_in(sp.BUFFERING)
            for result in (player.new_job(value), player.chunk_ready(value, 0), player.chunk_done(value, 0)):
                self.assertTrue(result in sp.STATES or isinstance(result, sp.Refused), result)
        each(self, HOSTILE_TEXT + HOSTILE_NUMBERS + ("", "   ", "x" * (sp.MAX_JOB_ID + 1)), check)
        for bad in (None, "", "   ", 7, "x" * (sp.MAX_JOB_ID + 1)):
            self.assertEqual(sp.Player(FakeAdapter()).new_job(bad), sp.Refused("bad job id"))

    def test_failing_or_missing_adapter_ends_stopped(self):
        player = sp.Player(FakeAdapter(fail_play=True))
        player.new_job("a")
        self.assertEqual(player.chunk_ready("a", 0), sp.Refused("adapter play failed"))
        self.assertEqual(player.state, sp.STOPPED)
        player, _ = player_in(sp.PLAYING)
        player._adapter.fail_stop = True
        self.assertEqual(player.mic_on(), sp.Refused("adapter stop failed"))
        self.assertEqual(player.state, sp.STOPPED)
        player = sp.Player(None)
        self.assertEqual(player.new_job("a"), sp.BUFFERING)
        self.assertIsInstance(player.chunk_ready("a", 0), sp.Refused)
        self.assertEqual(player.state, sp.STOPPED)
        self.assertEqual(player.stop(), sp.Refused("adapter stop failed"))


def qt_or_port_imports(source):
    """Imported modules that are PySide6 or the face port, in any import form."""
    bad = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = ("." * node.level) + (node.module or "")
            mods = [base] + [f"{base}.{a.name}" for a in node.names]
        else:
            continue
        bad += [m for m in mods if m.split(".")[0] == "PySide6" or m in ("jarvis.face.port", ".port", "..port")]
    return bad


class StaticTest(unittest.TestCase):
    def test_module_imports_no_qt_and_no_port(self):  # N3
        source = MODULE.read_text(encoding="utf-8")
        self.assertEqual(qt_or_port_imports(source), [])
        imports = {(getattr(n, "module", None), tuple(a.name for a in n.names)) for n in ast.walk(ast.parse(source))
                   if isinstance(n, (ast.Import, ast.ImportFrom))}
        self.assertEqual(imports, {("dataclasses", ("dataclass",))})
        for name in ("brain" + "_fs", "talk" + "_card", "local_service"):
            self.assertNotIn(name, source)

    def test_the_static_check_catches_qt_and_port(self):  # N3: the guard is not vacuous
        for source in ("import PySide6.QtCore", "from PySide6.QtMultimedia import QMediaPlayer",
                       "from jarvis.face import port", "import jarvis.face.port", "from . import port"):
            with self.subTest(source=source):
                self.assertTrue(qt_or_port_imports(source))


if __name__ == "__main__":
    unittest.main()
