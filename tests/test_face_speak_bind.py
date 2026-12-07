"""FACESPEAKBIND1A2: FaceView reads JARVIS answers aloud per device (fake services, sinks and clock only)."""

import dataclasses
import os
import pathlib
import unittest

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtGui import QGuiApplication  # noqa: E402

import jarvis.face.composer as composer  # noqa: E402
import jarvis.face.dictation as dictation  # noqa: E402
import jarvis.face.port as port  # noqa: E402
import jarvis.face.view as view  # noqa: E402
import tests.adversarial as adversarial  # noqa: E402
from tests.test_face_dictation import FakeTranscriber  # noqa: E402
from tests.test_face_speak_out_qt import FakeFactory, wav  # noqa: E402
from jarvis.face import outbox  # noqa: E402
from tests import test_face_local_service as ls, test_face_speak_port as sp  # noqa: E402 - module aliases: no TestCase rerun

APP = QGuiApplication.instance() or QGuiApplication([])
ROOT = pathlib.Path(__file__).resolve().parent.parent
JOB_A, JOB_B = "a" * 32, "b" * 32


def row(eid, who="JARVIS"):
    return port.Row(entry_id=eid, kind="text", who=who, label=who, text="metin", time="12:00")


def speech(job=JOB_A, state="running", ready=0, error=None):
    return {"job": job, "state": state, "ready": ready, "error": error}


class Shared:
    """One fake service state reached by every device's window (CK10); the speech field is private per device."""

    def __init__(self, rows=(), mode="sesli", available=True):
        self.rows, self.mode, self.available = list(rows), mode, available
        self.speech, self.sent, self.fetched, self.refuse = {}, [], [], set()
        self.turn = 0  # FACECILA4D K74: the fake service's turn counter (receipt in:pc:t-<n>)

    def vm(self, device):
        got = port.ViewModel(tuple(self.rows), "idle", "", self.mode, "reader", link="ok",
                             speech=None, speech_available=self.available)
        object.__setattr__(got, "speech", self.speech.get(device))  # the raw field reaches the window unchecked
        return got


class Device:
    def __init__(self, shared, name="nitro"):
        self.shared, self.name = shared, name

    def view(self):
        return self.shared.vm(self.name)

    def send(self, d):
        self.shared.sent.append((self.name, d))
        got = port.validate(d, self.view())
        if type(d) is dict and d.get("name") == "send_text" and type(got) is port.Command:  # FACECILA4D K74
            self.shared.turn += 1
            got = port.Command(**{**{s: getattr(got, s) for s in port.Command.__slots__},
                                  "entry_id": "in:pc:t-%09d" % self.shared.turn})
        return got

    def fetch_speech(self, *args):
        self.shared.fetched.append((self.name,) + args)
        return port.Refusal("gone") if args[-1] in self.shared.refuse else wav()


class NoFetch(Device):
    fetch_speech = None


def window(service):
    """FaceView with a fake sink factory and a queued post (as Qt's): (face, factory, posted)."""
    posted, factory = [], FakeFactory()
    return view.FaceView(service, lambda: 100.0, speech_out=(factory, posted.append)), factory, posted


def drain(posted):
    while posted:
        posted.pop(0)()


class Rig:
    def setUp(self):
        self.shared = Shared([row("e1", "Salih"), row("e2")])
        self.svc = Device(self.shared)
        self.face, self.factory, self.posted = window(self.svc)

    def pull(self, **field):
        if field:
            self.shared.speech["nitro"] = speech(**field)
        self.face.refresh()
        drain(self.posted)

    def requests(self):
        return [d for _, d in self.shared.sent if d.get("name") == "speak_request"]

    def ask(self):
        self.assertIsNone(self.face._send({"name": "send_text", "text": "merhaba"}))


class AvailabilityTests(Rig, unittest.TestCase):
    def test_flag_false_sends_and_plays_nothing(self):
        self.shared.available = False
        self.pull()
        self.assertFalse(self.face.speechAvailable)
        self.assertIsNone(self.face.speakEntry("e2"))
        self.assertIsNone(self.face.stopSpeaking())
        self.ask()
        self.shared.rows.append(row("reply:t-000000001"))  # FACECILA4D K74: the reply bound to this turn
        self.pull(ready=2)
        self.assertEqual(self.requests(), [])
        self.assertEqual(self.shared.fetched, [])
        self.assertEqual([d["name"] for _, d in self.shared.sent], ["send_text"])

    def test_no_fetch_path_means_unavailable(self):
        f, factory, _ = window(NoFetch(self.shared))
        self.assertFalse(f.speechAvailable)
        self.assertIsNone(f.speakEntry("e2"))
        self.assertEqual(self.requests(), [])

    def test_rows_the_port_refuses_are_never_requested(self):
        """F1 class: a row that is no phone entry (kind outside KINDS, a card, not JARVIS) is never requested."""
        def make(eid, **kw):
            return port.Row(**{"entry_id": eid, "kind": "text", "who": "JARVIS", "label": "JARVIS",
                               "text": "metin", "time": "12:00", **kw})

        def check(kw):
            shared = Shared([make("x1", **kw)])
            f, _, posted = window(Device(shared))
            self.assertIs(type(f.speakEntry("x1")), port.Refusal)
            self.assertIsNone(f._send({"name": "send_text", "text": "merhaba"}))
            shared.rows.append(make("reply:t-000000001", **kw))  # FACECILA4D K74: bound to this turn
            f.refresh()
            drain(posted)
            self.assertEqual([d for _, d in shared.sent if d.get("name") == "speak_request"], [])
        adversarial.each(self, [{"kind": "turn"}, {"kind": "approval_card"}, {"card_id": "c1"},
                                {"who": "Salih", "label": "Salih"}], check)

    def test_predator_window_over_dictation_wrapper(self):
        """F3: the local window's service is the DictationService wrapper; it must expose the inner fetch."""
        f = window(dictation.DictationService(Device(self.shared), FakeTranscriber()))[0]
        self.assertTrue(f.speechAvailable)
        f._mode = "local"
        f._fetch(JOB_A, 0)
        self.assertEqual(self.shared.fetched[-1], ("nitro", port.LOCAL_DEVICE, JOB_A, 0))
        self.assertFalse(window(dictation.DictationService(NoFetch(self.shared), FakeTranscriber()))[0].speechAvailable)

    def test_flag_true_reads_one_entry_on_request(self):
        self.assertTrue(self.face.speechAvailable)
        self.assertIsNone(self.face.speakEntry("e2"))
        self.assertEqual(self.requests(), [{"name": "speak_request", "entry_id": "e2"}])
        self.assertIs(type(self.face.speakEntry("e1")), port.Refusal)  # Salih's row is not an answer
        self.assertEqual(len(self.requests()), 1)


class AutoRequestTests(Rig, unittest.TestCase):
    def test_only_a_new_answer_after_this_device_asked(self):
        self.shared.rows.append(row("e3"))
        self.pull()
        self.assertEqual(self.requests(), [])  # this device asked nothing
        self.ask()
        self.shared.rows.append(row("e4", "Salih"))
        self.pull()
        self.assertEqual(self.requests(), [])
        self.shared.rows.append(row("e5"))  # FACECILA4D K74: a JARVIS row bound to no turn of this device
        self.pull()
        self.assertEqual(self.requests(), [])
        self.shared.rows.append(row("reply:t-000000001"))  # the reply row bound to the turn this device sent
        self.pull()
        self.assertEqual(self.requests(), [{"name": "speak_request", "entry_id": "reply:t-000000001"}])
        self.shared.rows.append(row("e6"))
        self.pull()
        self.assertEqual(len(self.requests()), 1)

    def test_switching_sesli_on_reads_nothing_old(self):
        self.shared.mode = "yazili"
        self.pull()
        self.ask()
        self.shared.mode = "sesli"
        self.pull()
        self.assertEqual(self.face._c.mode, "sesli")
        self.assertEqual(self.requests(), [])

    def test_yazili_never_requests(self):
        self.shared.mode = "yazili"
        self.pull()
        self.ask()
        self.shared.rows.append(row("reply:t-000000001"))  # FACECILA4D K74: the reply bound to this turn
        self.pull()
        self.assertEqual(self.requests(), [])

    def test_a_new_connection_reads_nothing_old(self):
        self.ask()
        self.face.setConnection("remote", "10.0.0.2")
        self.shared.rows.append(row("reply:t-000000001"))  # FACECILA4D K74: bound to the old link's turn
        self.pull()
        self.assertEqual(self.requests(), [])


class PlaybackTests(Rig, unittest.TestCase):
    def got(self):
        return [f[-2:] for f in self.shared.fetched]

    def test_chunks_in_order_as_ready_grows(self):
        self.pull(ready=0)
        self.assertEqual(self.got(), [])
        self.pull(ready=2)
        self.assertEqual(self.got(), [(JOB_A, 0)])
        self.assertTrue(self.face.speaking)
        self.factory.sinks[-1].on_state("idle")
        drain(self.posted)
        self.assertEqual(self.got(), [(JOB_A, 0), (JOB_A, 1)])
        self.factory.sinks[-1].on_state("idle")
        drain(self.posted)
        self.assertEqual(len(self.got()), 2)  # chunk 2 is not ready yet
        self.pull(ready=3, state="done")
        self.assertEqual(self.got()[-1], (JOB_A, 2))

    def test_new_answer_cuts_old_reading(self):
        self.pull(ready=1)
        first = self.factory.sinks[-1]
        self.pull(job=JOB_B, ready=0)
        self.assertGreaterEqual(first.stops, 1)
        self.assertEqual(self.face._player.job_id, JOB_B)
        self.pull(job=JOB_B, ready=1)
        self.assertEqual(self.got(), [(JOB_A, 0), (JOB_B, 0)])

    def test_refused_fetch_stops_without_retry(self):
        self.shared.refuse = {1}
        self.pull(ready=2)
        self.factory.sinks[-1].on_state("idle")
        drain(self.posted)
        self.assertEqual(self.face._player.state, "stopped")
        self.pull(ready=4)
        self.assertEqual(self.got(), [(JOB_A, 0), (JOB_A, 1)])
        self.assertFalse(self.face.speaking)

    def test_mic_on_plays_no_chunk(self):
        self.pull(ready=1)
        sink = self.factory.sinks[-1]
        self.face._commit(dataclasses.replace(self.face._c, state=composer.LISTENING))
        self.assertGreaterEqual(sink.stops, 1)
        self.assertFalse(self.face.speaking)
        sink.on_state("idle")  # a late end of the cut chunk
        drain(self.posted)
        self.pull(ready=3)
        self.assertEqual(len(self.factory.sinks), 1)
        self.assertEqual(self.got(), [(JOB_A, 0)])

    def test_job_on_first_view_is_not_played(self):
        self.shared.speech["nitro"] = speech(ready=3)
        face, factory, posted = window(Device(self.shared))
        drain(posted)
        self.assertEqual(factory.calls, [])
        self.assertIsNone(face._player.job_id)

    def test_local_window_fetches_with_local_device(self):
        self.face._mode = "local"
        self.face._fetch(JOB_A, 0)
        self.assertEqual(self.shared.fetched[-1], ("nitro", port.LOCAL_DEVICE, JOB_A, 0))
        self.face._mode = "remote"
        self.face._fetch(JOB_A, 1)
        self.assertEqual(self.shared.fetched[-1], ("nitro", JOB_A, 1))
        self.assertIs(type(window(NoFetch(self.shared))[0]._fetch(JOB_A, 0)), port.Refusal)

    def test_stop_speaking(self):
        self.pull(ready=1)
        self.assertIsNone(self.face.stopSpeaking())
        self.assertGreaterEqual(self.factory.sinks[-1].stops, 1)
        self.assertEqual(self.shared.sent[-1], ("nitro", {"name": "speak_stop"}))
        self.assertFalse(self.face.speaking)


class InputContractTests(Rig, unittest.TestCase):
    def test_non_canonical_speech_starts_nothing(self):
        bad = [speech(job=v) for v in adversarial.HOSTILE_TEXT if v != JOB_A]
        bad += [speech(ready=v) for v in adversarial.HOSTILE_NUMBERS
                if not (type(v) is int and 0 <= v <= 255)]
        bad += [speech(state="playing"), speech(error="x" * 41), speech(error=""), speech(job=JOB_A.upper()),
                {**speech(), "extra": 1}, {"job": JOB_A}, [JOB_A], JOB_A, 7, b"x", True]
        bad += list(adversarial.HOSTILE_JSON)

        def check(value):
            self.shared.speech["nitro"] = value
            self.face.refresh()
            drain(self.posted)
            self.assertIsNone(self.face._player.job_id)
            self.assertEqual(self.factory.calls, [])
        adversarial.each(self, bad, check)
        self.pull(ready=1)
        self.assertEqual(len(self.factory.calls), 1)


class RaceTests(unittest.TestCase):
    """CK10: one service reached from the Predator local window and the Nitro remote window, refreshed in either
    order: only the asking device requests, and only its private speech field plays."""

    def run_order(self, order):
        shared = Shared([row("e1", "Salih"), row("e2")])
        faces = {name: window(Device(shared, name)) for name in ("predator", "nitro")}
        self.assertIsNone(faces["nitro"][0]._send({"name": "send_text", "text": "merhaba"}))
        shared.rows += [row("e3", "Salih"), row("e4"), row("reply:t-000000001")]  # FACECILA4D K74: e4 is unbound
        for name in order:
            faces[name][0].refresh()
        asked = [(n, d) for n, d in shared.sent if d.get("name") == "speak_request"]
        self.assertEqual(asked, [("nitro", {"name": "speak_request", "entry_id": "reply:t-000000001"})])
        shared.speech["nitro"] = speech(ready=1)
        for _ in range(2):
            for name in order:
                faces[name][0].refresh()
                drain(faces[name][2])
        self.assertEqual([f[0] for f in shared.fetched], ["nitro"])
        self.assertEqual(faces["predator"][1].calls, [])
        self.assertFalse(faces["predator"][0].speaking)
        self.assertTrue(faces["nitro"][0].speaking)

    def test_requester_first(self):
        self.run_order(("nitro", "predator"))

    def test_other_first(self):
        self.run_order(("predator", "nitro"))


class RebuildFlagTests(ls.Case):
    """FACESPEAKBIND1B acceptance 5 (CLREV/CDX-FACESPEAKBIND1A): the flag survives the view rebuild that
    set_mode and resize trigger (the rebuild lives in LocalService, which feeds FaceView)."""
    STEPS = ({"name": "set_mode", "mode": "sesli"}, {"name": "resize", "size": "large"},
             {"name": "set_mode", "mode": "yazili"}, {"name": "resize", "size": "ring"})

    def flags_after_each_step(self, svc):
        out = []
        for cmd in self.STEPS:
            self.assertIsNot(type(svc.send(cmd)), port.Refusal, cmd)
            out.append([svc.view(device).speech_available for device in (None, sp.A, sp.B)])
        return out

    def test_flag_survives_set_mode_and_resize(self):
        svc = self.service(speaker=sp.FakeSpeaker([]), said=[], outbox=outbox.Outbox(clock=lambda: 0.0),
                           speak_wait=0.0)
        self.assertEqual(self.flags_after_each_step(svc), [[True] * 3] * len(self.STEPS))

    def test_no_speaker_stays_false_after_rebuild(self):
        self.assertEqual(self.flags_after_each_step(self.service()), [[False] * 3] * len(self.STEPS))


class StaticTests(unittest.TestCase):
    def test_no_telegram_no_file_write(self):
        for rel in ("jarvis/face/view.py", "jarvis/face/speak_player.py", "jarvis/face/speak_out_qt.py"):
            text = (ROOT / rel).read_text(encoding="utf-8").lower()
            for word in ("telegram", " open(", "write_text", "write_bytes", "tofile"):
                with self.subTest(rel=rel, word=word):
                    self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
