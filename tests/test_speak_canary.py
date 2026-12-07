"""SPEAKCANARY1: read-aloud end to end with a fake engine, on the production path and the local path.

(P) the service the host builds (a real talk_tts.Speaker over a fake engine, LocalService, DictationService)
served by net_server in process (the net-server Harness: fake connections, no socket), reached by a real
net_client.RemoteService whose opener is bridged to that Harness, under a real FaceView; the PC's own window
reads the same service through port.LOCAL_DEVICE. (L) the same stack in process, no server. No audio device,
no disk audio, no network: the sink factory, the engine, the clock and the job records are fakes.
"""

import dataclasses
import hashlib
import io
import logging
import os
import threading
import unittest

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtGui import QGuiApplication  # noqa: E402

import jarvis.face.composer as composer  # noqa: E402
import jarvis.face.dictation as dictation  # noqa: E402
import jarvis.face.net_client as net_client  # noqa: E402
import jarvis.face.port as port  # noqa: E402
from jarvis import talk_redact, talk_tg_wire, talk_tts  # noqa: E402
from jarvis.face import outbox  # noqa: E402
from tests.test_face_dictation import FakeTranscriber  # noqa: E402
from tests.test_face_net_server import TAIL, Harness  # noqa: E402
from tests.test_face_speak_bind import drain, window  # noqa: E402
from tests.test_face_speak_out_qt import wav  # noqa: E402
from tests import test_face_local_service as ls  # noqa: E402 - module alias: no TestCase rerun

APP = QGuiApplication.instance() or QGuiApplication([])
JARVIS = port.WHO["jarvis"]
OTHER = "b" * 16  # (L): a second device of the same in-process service
ANSWER = "Birinci cümle burada. İkinci cümle de burada. Üçüncü cümle sonda."
SECOND = "Yeni cevap geldi. Eski okuma kesilir."
SECRET = "Anahtar: " + talk_redact.FIXED_LINE
ANSWERS = {"soru": ANSWER, "yine": SECOND, "gizli": SECRET}


class Engine:
    """Fake TTS engine: one small valid WAV per call, each with its own PCM so the play order shows."""

    def __init__(self):
        self.calls, self.pcm, self.lock = [], [], threading.Lock()

    def speak(self, text):
        with self.lock:
            self.calls.append(text)
            pcm = bytes([len(self.pcm) + 1, 0]) * 8
            self.pcm.append(pcm)
        return wav(data=pcm)


class Jobs:
    """Fake job records (the Speaker's jobs=)."""

    def __init__(self):
        self.begun, self.ended = [], []

    def begin(self, kind, label, stoppable=False, handle=None):
        self.begun.append(kind)
        return "src%d" % len(self.begun)

    def end(self, src, ok):
        self.ended.append((src, ok))


class Resp:
    def __init__(self, status, body):
        self.status, self._body, self._size = status, io.BytesIO(body), len(body)

    def getheader(self, name, default=None):
        return str(self._size) if name.lower() == "content-length" else default

    def read1(self, n):
        return self._body.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Bridge:
    """RemoteService opener: each urllib Request becomes raw HTTP handed to the Harness as the tablet peer."""

    def __init__(self, harness, case):
        self.h, self.seen, self.lock, self.shut = harness, [], threading.Lock(), False
        case.addCleanup(self.close)  # after Harness(): runs before its temp dir is removed (LIFO)

    def close(self):
        """Wait out the in-flight request (the poll thread may be reading devices.json); refuse every later one."""
        with self.lock:
            self.shut = True

    def open(self, r, timeout=None):
        body = r.data or b""
        lines = ["%s %s HTTP/1.1" % (r.get_method(), r.selector), "Host: x"]
        lines += ["%s: %s" % kv for kv in r.header_items()]
        if r.get_method() == "POST":
            lines.append("Content-Length: %d" % len(body))
        with self.lock:  # the whole request: close() waits for it
            if self.shut:
                raise OSError("bridge closed")
            self.seen.append((r.get_method(), r.selector.split("?")[0], body))
            return Resp(*self.h.ask(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body, peer=TAIL))


class As:
    """(L) a second device's window over the same in-process service."""

    def __init__(self, svc, device):
        self.svc, self.device = svc, device

    def view(self):
        return self.svc.view(self.device)

    def send(self, command):
        return self.svc.send(command, device=self.device)

    def fetch_speech(self, job, index):
        return self.svc.fetch_speech(self.device, job, index)


class Grab(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.got = []

    def emit(self, record):
        self.got.append(record.getMessage())


@dataclasses.dataclass
class Win:
    face: object
    factory: object
    posted: list
    speech: object  # () -> this device's private speech field


@dataclasses.dataclass
class Rig:
    me: Win
    other: Win
    engine: Engine
    jobs: Jobs
    said: list
    bridge: object
    lines: list


class Stack(ls.Case):
    def tmp(self):
        path = super().tmp()
        self.roots.append(path)
        return path

    def setUp(self):
        self.roots, self.grab = [], Grab()
        root = logging.getLogger()
        level = root.level
        root.addHandler(self.grab)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, self.grab)

    def service(self, **kw):
        engine, jobs, said = Engine(), Jobs(), []
        speaker = talk_tts.Speaker(engine, lambda: said, talk_tg_wire.speech_redactor(), clock=lambda: 1000.0,
                                   jobs=jobs)  # as service_host._make_speaker builds it
        self.addCleanup(speaker.close)
        ob = outbox.Outbox(clock=lambda: 0.0)
        inner = super().service(ls.Brain(answer=ANSWERS.__getitem__), speaker=speaker, said=said, outbox=ob,
                                speak_wait=0.0)
        svc = dictation.DictationService(inner, FakeTranscriber())
        self.addCleanup(svc.stop)
        return svc, ob, engine, jobs, said

    def local_win(self, svc):
        face, factory, posted = window(svc)
        face.setConnection("local", "127.0.0.1")
        return Win(face, factory, posted, lambda: getattr(svc.view(port.LOCAL_DEVICE), "speech", None))

    def snapshot(self):
        got = {}
        for root in self.roots:
            for base, _dirs, files in os.walk(root):
                for name in files:
                    path = os.path.join(base, name)
                    with open(path, "rb") as fh:
                        got[path] = hashlib.sha256(fh.read()).hexdigest()
        return got


class Body:
    """A1-A6 against one rig; the subclass builds (P) or (L)."""

    def start(self, win, mode):
        self.assertTrue(ls.until(lambda: (win.face.refresh(), win.face._vm is not None)[1]))
        win.face.refresh()  # the first good view only learns the old rows
        self.assertIsNone(win.face._send({"name": "set_mode", "mode": mode}))
        self.assertTrue(ls.until(lambda: (win.face.refresh(), win.face._c.mode == mode)[1]))

    def ask(self, win, question):
        self.assertIsNone(win.face._send({"name": "send_text", "text": question}))

    def answer_id(self, win, text):
        def found():
            win.face.refresh()
            return [r.entry_id for r in win.face._vm.rows if r.who == JARVIS and r.text == text]
        self.assertTrue(ls.until(lambda: bool(found())))
        return found()[0]

    def play(self, win, engine, first=0, also=()):
        """Refresh until this device's job is done and every chunk of it played; each sink ends idle.

        Windows in also refresh in the same loop, so a wrongly routed chunk reaches them while this one plays."""
        idled = set()

        def step():
            for other in also:
                other.face.refresh()
                drain(other.posted)
            win.face.refresh()
            drain(win.posted)
            for sink in list(win.factory.sinks):
                if id(sink) not in idled and sink.on_state is not None:
                    idled.add(id(sink))
                    sink.on_state("idle")
                    drain(win.posted)
            sp = win.speech() or {}
            return sp.get("state") == "done" and len(win.factory.calls) - first == sp.get("ready")
        self.assertTrue(ls.until(step))
        return [pcm for _rate, pcm in win.factory.calls[first:]]

    def gets(self, rig):
        return [p for m, p, _b in rig.bridge.seen if m == "GET" and p.startswith("/blob/out/speech/")] \
            if rig.bridge else []

    def test_a1_sesli_new_answer_is_read_in_order(self):
        rig = self.rig()
        self.start(rig.me, "sesli")
        self.ask(rig.me, "soru")
        played = self.play(rig.me, rig.engine)
        self.assertGreaterEqual(len(rig.engine.calls), 2)
        self.assertEqual(played, rig.engine.pcm)  # every chunk, in order
        self.assertEqual(rig.jobs.begun, ["speech"])
        if rig.bridge:  # speak_request went first, then one GET per chunk, in index order
            posts = [b for m, p, b in rig.bridge.seen if m == "POST" and b"speak_request" in b]
            self.assertEqual(len(posts), 1)
            gets = self.gets(rig)
            self.assertEqual([int(g.rsplit("/", 1)[1]) for g in gets], list(range(len(played))))
            first_get = next(i for i, s in enumerate(rig.bridge.seen) if s[1].startswith("/blob/out/"))
            self.assertLess(next(i for i, s in enumerate(rig.bridge.seen) if b"speak_request" in s[2]), first_get)

    def test_a2_yazili_speak_entry_reads_the_same_way(self):
        rig = self.rig()
        self.start(rig.me, "yazili")
        self.ask(rig.me, "soru")
        eid = self.answer_id(rig.me, ANSWER)
        for _ in range(5):
            rig.me.face.refresh()
        self.assertEqual(rig.engine.calls, [])  # yazılı: nothing is read unasked
        self.assertIsNone(rig.me.face.speakEntry(eid))
        self.assertEqual(self.play(rig.me, rig.engine), rig.engine.pcm)
        self.assertGreaterEqual(len(rig.engine.calls), 2)

    def first_chunk(self, rig):
        self.start(rig.me, "sesli")
        self.ask(rig.me, "soru")
        self.assertTrue(ls.until(lambda: (rig.me.face.refresh(), drain(rig.me.posted),
                                          (rig.me.speech() or {}).get("state") == "done"
                                          and len(rig.me.factory.calls) >= 1)[-1]))
        self.assertEqual(len(rig.me.factory.calls), 1)  # chunk 0 is still playing: its sink never went idle
        return rig.me.factory.sinks[-1]

    def test_a3_mic_open_stops_playback(self):
        rig = self.rig()
        sink = self.first_chunk(rig)
        rig.me.face._commit(dataclasses.replace(rig.me.face._c, state=composer.LISTENING))
        self.assertGreaterEqual(sink.stops, 1)
        sink.on_state("idle")
        for _ in range(5):
            rig.me.face.refresh()
            drain(rig.me.posted)
        self.assertEqual(len(rig.me.factory.calls), 1)  # nothing more plays while the mic is open

    def test_a3_new_answer_cuts_the_old_reading(self):
        rig = self.rig()
        sink = self.first_chunk(rig)
        old_job, old = rig.me.speech()["job"], len(rig.engine.pcm)
        self.ask(rig.me, "yine")
        self.assertTrue(ls.until(lambda: (rig.me.face.refresh(), drain(rig.me.posted),
                                          (rig.me.speech() or {}).get("job") not in (None, old_job))[-1]))
        played = self.play(rig.me, rig.engine, first=1)
        self.assertGreaterEqual(sink.stops, 1)  # the old reading is cut
        self.assertEqual(played, rig.engine.pcm[old:])  # only the new answer's chunks follow
        self.assertEqual(rig.jobs.begun, ["speech", "speech"])

    def test_a4_only_the_requesting_device_gets_chunks(self):
        rig = self.rig()
        self.start(rig.other, "sesli")
        self.start(rig.me, "sesli")
        self.ask(rig.me, "soru")
        self.play(rig.me, rig.engine, also=(rig.other,))
        for _ in range(5):
            rig.other.face.refresh()
            drain(rig.other.posted)
        self.assertEqual(rig.other.factory.calls, [])
        self.assertIsNone(rig.other.speech())  # the other window's private speech field stays empty
        self.assertEqual(rig.jobs.begun, ["speech"])

    def test_a5_secret_answer_reads_only_the_fixed_line(self):
        rig = self.rig()
        self.start(rig.me, "sesli")
        self.ask(rig.me, "gizli")
        played = self.play(rig.me, rig.engine)
        self.assertEqual(rig.engine.calls, [talk_tts.SECRET_TEXT])
        self.assertEqual(rig.engine.calls, ["Gizli içerik yazıda."])
        self.assertEqual(played, rig.engine.pcm)

    def test_a6_no_disk_no_log_text(self):
        # Telegram: structural only - the canary stack builds no Telegram client (service_host's _telegram factory
        # path is not used), so there is nothing to assert against here.
        rig = self.rig()
        self.start(rig.me, "yazili")
        self.ask(rig.me, "soru")
        eid = self.answer_id(rig.me, ANSWER)
        before = self.snapshot()
        self.assertIsNone(rig.me.face.speakEntry(eid))
        self.play(rig.me, rig.engine)
        self.assertEqual(self.snapshot(), before)  # no audio and no text reached the test's own dirs
        spoken = rig.engine.calls + [ANSWER]
        for line in rig.lines + self.grab.got:
            for text in spoken:
                self.assertNotIn(text, line)


class ProductionPathTests(Body, Stack):
    """(P) RemoteService (bridged opener) -> net_server Harness -> DictationService -> LocalService -> Speaker."""

    def rig(self):
        svc, ob, engine, jobs, said = self.service()
        h = Harness(self, service=svc, sink=svc.sink, outbox=ob)
        _device, key = h.pair("tablet")
        bridge = Bridge(h, self)
        remote = net_client.RemoteService("100.64.0.1", 8765, key=key, opener=bridge)
        self.addCleanup(remote.close)
        face, factory, posted = window(remote)
        me = Win(face, factory, posted, lambda: getattr(remote.view(), "speech", None))
        return Rig(me, self.local_win(svc), engine, jobs, said, bridge, h.lines)


class LocalPathTests(Body, Stack):
    """(L) FaceView in "local" mode -> DictationService -> LocalService -> Speaker, in process."""

    def rig(self):
        svc, _ob, engine, jobs, said = self.service()
        face, factory, posted = window(As(svc, OTHER))
        other = Win(face, factory, posted, lambda: getattr(svc.view(OTHER), "speech", None))
        return Rig(self.local_win(svc), other, engine, jobs, said, None, [])


class RaceTests(Stack):
    """Two windows of one service refresh in either order around the answer: only the requester asks."""

    start, ask = Body.start, Body.ask

    def run_order(self, requester_first):
        svc, ob, engine, jobs, _said = self.service()
        h = Harness(self, service=svc, sink=svc.sink, outbox=ob)
        _device, key = h.pair("tablet")
        remote = net_client.RemoteService("100.64.0.1", 8765, key=key, opener=Bridge(h, self))
        self.addCleanup(remote.close)
        face, factory, posted = window(remote)
        me = Win(face, factory, posted, lambda: getattr(remote.view(), "speech", None))
        other = self.local_win(svc)
        self.start(other, "sesli")
        self.start(me, "sesli")
        self.ask(me, "soru")
        order = (me, other) if requester_first else (other, me)

        def step():
            for win in order:
                win.face.refresh()
                drain(win.posted)
            return (me.speech() or {}).get("state") == "done"
        self.assertTrue(ls.until(step))
        for _ in range(5):
            step()
        self.assertEqual(jobs.begun, ["speech"])  # one speak_request, from the requester
        self.assertTrue(factory.calls)
        self.assertEqual(other.factory.calls, [])
        self.assertIsNone(other.speech())

    def test_requester_first(self):
        self.run_order(True)

    def test_other_first(self):
        self.run_order(False)


if __name__ == "__main__":
    unittest.main()
