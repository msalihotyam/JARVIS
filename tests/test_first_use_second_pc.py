"""FUNITRO1: Salih's days with a second PC. service_host.build over a temp root, the real gate (net_server) and
the Nitro's real client (net_client through connect), in one process. Fakes sit at the outer edge only: the model,
the network (an opener that hands each request to the gate), the screen, the speech engines and the clock."""

import io
import itertools
import json
import threading
import unittest
import urllib.error
from types import SimpleNamespace as NS

from jarvis.face import connect, keystore, net_client, port
from tests import test_face_host_parity as parity
from tests.test_face_host_feed import make_root
from tests.test_face_local_service import until
from tests.test_face_net_server import TAIL, cmd, req
from tests.test_face_service_host import IntakeLaunch, WorkLaunch, known_usage, start_parts
from tests.test_job_sources import deny_list
from tests.test_talk_tg_wire import no_socket

HOME = "100.64.0.1"  # the Predator's address as the Nitro knows it
GATE = 47123
MIB = 1024 * 1024
DAY = 86400.0


class Answer(io.BytesIO):
    """One HTTP answer as net_client reads it."""

    def __init__(self, status, body):
        super().__init__(body)
        self.status, self._length = status, str(len(body))

    def getheader(self, name):
        return self._length if name == "Content-Length" else None


class Ears:
    """The transcriber's engine: every sound he sends is the same sentence."""

    def __init__(self):
        self.ids = itertools.count(1)

    def submit(self, body, source=""):
        return "%032x" % next(self.ids)

    def result(self, _job):
        return NS(status="done", text="yarın ne var", truncated=False, reason="")

    def forget(self, _job):
        """Nothing is kept."""

    def close(self):
        """Nothing to end."""


class Line:
    """The Wi-Fi between the two PCs: every request goes to the real gate, or nowhere while the line is down."""

    def __init__(self, day, peer=TAIL):
        self.day, self.peer = day, peer
        self.down, self.lose_next_answer, self.older = False, False, None

    def open(self, request, timeout=None):
        path = request.full_url.split(":%d" % GATE, 1)[1]
        if self.down or self.day.run is None:
            raise urllib.error.URLError("no route")
        heads = {k.lower(): v for k, v in request.header_items()}
        extra = "".join("%s: %s\r\n" % (k, v) for k, v in heads.items() if k.startswith("x-"))
        key = heads.get("authorization", "").removeprefix("Bearer ") or None
        status, body = self.day.run.ask(req(request.get_method(), path, request.data or b"", key,
                                            heads.get("content-type", "application/json"), extra), self.peer)
        if self.lose_next_answer and path == "/command":
            self.lose_next_answer = False
            raise urllib.error.URLError("reset")
        if self.older and path.startswith("/view") and status == 200:  # an older Predator never sends these fields
            got = json.loads(body)
            for name in self.older:
                got["view"].pop(name, None)
            body = json.dumps(got).encode("utf-8")
        return Answer(status, body)


class SecondPcCase(unittest.TestCase):
    boot = parity.LocalWindowPinTests.boot

    def setUp(self):
        no_socket(self)
        known_usage(self)
        self.intake, self.work = IntakeLaunch(), WorkLaunch()
        self.root = make_root(self)
        deny_list(self, self.root)
        self.saved, self.wall, self.ticks = {}, [parity.NOW], itertools.count(1000, 1)
        self.nitro_store, self.slept, self.run = {}, [], None
        self.start_service()

    # -- the Predator

    def start_service(self, **more):
        self.run = self.boot(self.root, self.saved, self.ticks, wall=lambda: self.wall[0],
                             dictation=lambda _talk: Ears(), tts=lambda: (NS(speak=lambda _t: b"RIFF"), ""),
                             **{**start_parts(self.intake, self.work), **more})

    def stop_service(self):
        run, self.run = self.run, None
        self.assertEqual("stopped", run.host.stop(5.0))

    def service(self):
        return self.run.host._service

    def here(self, name, **fields):
        """A command from the Predator's own window."""
        return self.service().send({"name": name, **fields}, port.LOCAL_DEVICE)

    def here_view(self):
        return self.service().view(port.LOCAL_DEVICE)

    # -- the Nitro

    def store(self):
        """The Nitro's key store: it outlives every window."""
        kept = self.nitro_store
        return NS(load=lambda: keystore.DeviceKey(kept["key"]) if "key" in kept else port.Refusal("no key"),
                  load_address=lambda: kept.get("addr", port.Refusal("no address")),
                  save=lambda key: kept.__setitem__("key", key),
                  save_address=lambda ip, at: kept.__setitem__("addr", (ip, at)), clear=kept.clear)

    def nap(self, seconds):
        """The client's wait between two tries, kept short; True ends the client."""
        self.slept.append(seconds)
        return threading.Event().wait(0.005)

    def window(self, line=None):
        """The Nitro's window is opened: what connect chooses from its own store."""
        line = line or Line(self)

        def remote(ip, at, key=None):
            client = net_client.RemoteService(ip, at, key, opener=line, clock=self.nap, jitter=lambda s: s)
            self.addCleanup(client.close)
            return client

        choice = connect.choose(self.store(), remote, lambda: connect.ServiceOffService(), pair_factory=remote)
        return NS(line=line, mode=choice.mode, address=choice.address, service=choice.service)

    def pair_nitro(self):
        """The one time that he types a code."""
        code = self.run.host._registry.issue_code(self.wall[0])
        got = connect.UnpairedService(self.store(), pair_factory=lambda ip, at: net_client.RemoteService(
            ip, at, opener=Line(self), clock=self.nap)).pair(HOME, GATE, code, "nitro")
        self.assertIs(str, type(got), got)
        return got

    def seen(self, window):
        """What the window has to draw now: a ViewModel, a Refusal, None or the word of the failure."""
        try:
            return window.service.view()
        except net_client.ServiceUnavailable as gone:
            return str(gone)

    def texts(self, view):
        return [row.text for row in view.rows] if type(view) is port.ViewModel else []

    def wait(self, check, what=""):
        self.assertTrue(until(check, 1000), what)

    def wait_same(self, window):
        """Both windows show the same rows (ids and words)."""
        def rows(view):
            return [(r.entry_id, r.who, r.text) for r in view.rows] if type(view) is port.ViewModel else None
        self.wait(lambda: rows(self.seen(window)) == rows(self.here_view()),
                  "%s / %s" % (self.texts(self.seen(window))[-4:], self.texts(self.here_view())[-4:]))

    def open_nitro(self):
        """Paired, opened, and showing the Predator."""
        self.pair_nitro()
        window = self.window()
        self.wait_view(window)
        return window

    def wait_view(self, window):
        self.wait(lambda: type(self.seen(window)) is port.ViewModel, "the window draws nothing")

    def ask_here(self, text):
        """A sentence at the Predator and its answer."""
        self.here("send_text", text=text)
        self.wait(lambda: "cevap " + text in self.texts(self.here_view()), text)


class SecondPcTests(SecondPcCase):
    """The parts that hold; what is wrong between the parts is in the report of FUNITRO1."""

    def test_the_nitro_may_not_start_work_or_change_this_pcs_switches_by_button_wire_or_words(self):
        nitro = self.open_nitro()
        work = self.here_view().remaining_ids[0]
        for name, fields in (("remaining_start", {"item_id": work}), ("phone_approve_on", {}),
                             ("phone_approve_off", {}),  # HOSTPACK2 (Salih 30 Ara 13:36): brain_choice left this list
                             ("pair_code", {}), ("recap", {}), ("attach_screenshot", {})):
            with self.subTest(name):
                self.assertEqual("local_only", nitro.service.send({"name": name, **fields}).reason)
                status, body = self.run.ask(req("POST", "/command", cmd(name, **fields), key=self.nitro_store["key"]),
                                            TAIL)
                self.assertEqual((200, "local_only"), (status, json.loads(body)["refused"]))
        said = (("yeni iş başlat", "Yeni iş ne olsun?"), ("Deneme işi yap", ""),
                ("evet yaz", "Yeni iş Kalanlar'a yazıldı; başlatılmadı."), ("başlat", "cevap başlat"),
                ("evet başlat", "cevap evet başlat"), ("kalanlardan ilk işi başlat", "cevap kalanlardan"))
        for text, answer in said:  # a spoken sentence reaches the service as the same text
            before = len(self.texts(self.here_view()))
            self.assertIs(port.Command, type(nitro.service.send({"name": "send_text", "text": text})), text)
            self.wait(lambda: any(t.startswith(answer) and t != text
                                  for t in self.texts(self.here_view())[before:]), text)
        self.assertEqual((0, 0), (len(self.intake.calls), len(self.work.calls)))

    def test_a_third_pc_with_a_wrong_key_sees_nothing_and_a_removed_nitro_sees_and_sends_nothing_more(self):
        nitro = self.open_nitro()
        self.ask_here("selam")
        self.wait_same(nitro)
        stranger = NS(service=net_client.RemoteService(HOME, GATE, "A" * 43, opener=Line(self, "100.64.0.9"),
                                                       clock=self.nap, jitter=lambda s: s))
        self.addCleanup(stranger.service.close)
        self.wait(lambda: self.seen(stranger) is not None)
        self.assertEqual("unpaired", self.seen(stranger).reason)
        self.assertIs(port.ViewModel, type(self.seen(nitro)))
        registry = self.run.host._registry
        registry.revoke(next(d.id for d in registry.list() if d.name == "nitro"))
        self.wait(lambda: type(self.seen(nitro)) is port.Refusal, "the removed window still draws")
        self.assertEqual("unpaired", self.seen(nitro).reason)
        self.assertEqual("unpaired", nitro.service.send({"name": "send_text", "text": "duyuyor musun"}).reason)
        self.assertNotIn("duyuyor musun", self.texts(self.here_view()))

    def test_a_message_written_while_the_line_is_down_is_told_as_not_sent_and_never_arrives_later(self):
        nitro = self.open_nitro()
        self.ask_here("selam")
        self.wait_same(nitro)

        def gap(text):
            self.wait(lambda: self.seen(nitro) == "unreachable", "the gap is not shown")
            try:
                answer = nitro.service.send({"name": "send_text", "text": text})
            except net_client.ServiceUnavailable as gone:
                self.assertEqual("unreachable", str(gone))
            else:  # the last view of a Predator that is closing says so itself: refused before the network
                self.assertEqual("link", getattr(answer, "reason", None), text)

        nitro.line.down = True  # the Wi-Fi is off for a minute
        gap("wifi yok")
        nitro.line.down = False
        self.wait_same(nitro)
        self.stop_service()  # the Predator restarts
        gap("predator kapalı")
        self.start_service()
        self.wait_same(nitro)
        nitro.line.down = True  # the Nitro sleeps for a night
        gap("gece")
        self.ask_here("gece predatorda")
        self.wall[0] += DAY / 3
        nitro.line.down = False
        self.wait_same(nitro)
        self.assertIs(port.Command, type(nitro.service.send({"name": "send_text", "text": "günaydın"})))
        self.wait(lambda: "cevap günaydın" in self.texts(self.here_view()))
        self.assertEqual(["selam", "gece predatorda", "günaydın"],
                         [r.text for r in self.here_view().rows if r.text in (
                             "selam", "wifi yok", "predator kapalı", "gece", "gece predatorda", "günaydın")])

    def test_a_file_above_the_limit_never_becomes_a_chip_and_one_of_two_mib_does_on_the_nitro_only(self):
        nitro = self.open_nitro()
        with self.assertRaises(net_client.ServiceUnavailable):
            nitro.service.upload("file", "büyük.md", b"a" * (8 * MIB + 1))
        self.assertEqual((), tuple(self.seen(nitro).draft_chips or ()))
        blob = nitro.service.upload("file", "not.md", b"a" * (2 * MIB))
        self.assertIs(port.Command, type(nitro.service.send({"name": "attach_blob", "blob_id": blob})))
        self.wait(lambda: len(self.seen(nitro).draft_chips or ()) == 1, "no chip")
        self.assertEqual((), tuple(self.here_view().draft_chips or ()))

    def test_a_nitro_newer_than_the_predator_still_shows_the_chat_and_an_unknown_command_does_nothing(self):
        nitro = self.open_nitro()
        self.ask_here("selam")
        nitro.line.older = ("board", "jobs", "remaining", "remaining_ids", "speech_available", "topic_switch", "topics")
        self.ask_here("eski sürüm")
        self.wait(lambda: self.texts(self.seen(nitro))[-1:] == ["cevap eski sürüm"])
        self.assertFalse(self.seen(nitro).remaining_ids)
        rows = self.texts(self.here_view())
        body = cmd("recap").replace(b'"recap"', b'"yarinki_komut"')
        self.assertEqual(400, self.run.ask(req("POST", "/command", body, key=self.nitro_store["key"]), TAIL)[0])
        self.assertEqual(rows, self.texts(self.here_view()))
        self.assertIs(port.ViewModel, type(self.seen(nitro)))

    def test_the_nitro_is_paired_once_and_opens_by_itself_on_the_next_days(self):
        self.assertEqual("service_off", self.window().mode)
        nitro = self.open_nitro()
        self.ask_here("ilk gün")
        self.wait_same(nitro)
        key = self.nitro_store["key"]
        for day in ("ikinci gün", "üçüncü gün"):
            nitro.service.close()
            self.stop_service()
            self.wall[0] += DAY
            self.start_service()
            nitro = self.window()  # no code is typed
            self.assertEqual(("remote", HOME), (nitro.mode, nitro.address))
            self.wait_view(nitro)
            self.ask_here(day)
            self.wait_same(nitro)
        self.assertEqual(key, self.nitro_store["key"])
        self.assertIn("cevap ilk gün", self.texts(self.seen(nitro)))

    def test_a_chat_goes_on_at_the_other_pc_in_one_order_and_each_window_keeps_its_own_place(self):
        nitro = self.open_nitro()
        nitro.service.send({"name": "send_text", "text": "yeni konu"})  # the topic is opened on the Nitro
        self.wait(lambda: "Yeni konunun adı ne olsun?" in self.texts(self.here_view()), "no question")
        nitro.service.send({"name": "send_text", "text": "Araba"})
        self.wait(lambda: any(t["title"] == "Araba" and t["current"] for t in self.here_view().topics["topics"]))
        self.wait_same(nitro)
        for number in range(3):
            nitro.service.send({"name": "send_text", "text": "nitro %d" % number})
            self.wait(lambda: "cevap nitro %d" % number in self.texts(self.here_view()))
            self.ask_here("predator %d" % number)
        self.wait_same(nitro)
        said = [t for t in self.texts(self.seen(nitro)) if t.startswith(("nitro ", "predator "))]
        self.assertEqual(["%s %d" % (pc, n) for n in range(3) for pc in ("nitro", "predator")], said)
        ids = [r.entry_id for r in self.seen(nitro).rows]
        self.assertEqual(len(ids), len(set(ids)))
        for view in (self.seen(nitro), self.here_view()):
            self.assertEqual(["Araba"], [t["title"] for t in view.topics["topics"] if t["current"]])
        for number in range(50):  # more than one page, so that there is something to page back to
            self.ask_here("uzun %d" % number)
        self.wait_same(nitro)
        nitro.service.send({"name": "show_older"})
        self.wait(lambda: self.seen(nitro).newer > 0, "the Nitro did not page back")
        self.assertEqual((0, "cevap uzun 49"), (self.here_view().newer, self.texts(self.here_view())[-1]))
        nitro.service.send({"name": "show_newest"})
        self.wait_same(nitro)

    def test_the_nitro_speaks_and_listens_while_the_predator_is_talking_too(self):
        nitro = self.open_nitro()
        self.ask_here("selam")
        self.wait_same(nitro)
        reply = next(r.entry_id for r in self.here_view().rows if r.text == "cevap selam")
        self.here("speak_request", entry_id=reply)
        nitro.service.send({"name": "speak_request", "entry_id": reply})

        def ready():
            both = [(v.speech or {}) for v in (self.seen(nitro), self.here_view())]
            return both if all(s.get("state") == "done" for s in both) else None
        self.wait(ready, "one of them does not speak")
        there, here = ready()
        self.assertNotEqual(there["job"], here["job"])
        self.assertEqual(b"RIFF", nitro.service.fetch_speech(there["job"], 0))
        blob = nitro.service.upload("audio", "dictation-1.wav", b"RIFFx")
        self.wait(lambda: [t.text for t in self.seen(nitro).transcripts if t.blob_id == blob] == ["yarın ne var"])
        self.assertEqual(here["job"], self.here_view().speech["job"])
        nitro.service.send({"name": "transcript_clear", "blob_id": blob})
        self.wait(lambda: not self.seen(nitro).transcripts)

    # -- NITROONCE1: one message, one turn, although the answer to "Gönder" was lost

    def asked(self, text):
        """How often the question and its answer stand in the chat, once the answer is there and nothing waits."""
        self.wait(lambda: "cevap " + text in self.texts(self.here_view()), text)
        self.ask_here("sonra")  # turns run in order: a second one would have been answered before this
        rows = self.texts(self.here_view())
        return rows.count(text), rows.count("cevap " + text)

    def test_a_lost_answer_and_a_second_press_ask_once(self):
        nitro = self.open_nitro()
        press = {"name": "send_text", "text": "kayıp", "send_id": "c" * 32}
        nitro.line.lose_next_answer = True
        with self.assertRaises(net_client.ServiceUnavailable):
            nitro.service.send(press)
        again = nitro.service.send(press)
        self.assertIs(port.Command, type(again), again)
        self.assertRegex(again.entry_id, r"^in:pc:")
        self.assertEqual((1, 1), self.asked("kayıp"))
        # NITROONCE1FIX (C12b): the real gate tells each window only its own accepted ids
        self.wait(lambda: self.seen(nitro).sent_ids == ("c" * 32,), "the Nitro was not told its id")
        self.assertEqual((), self.here_view().sent_ids)
        self.here("send_text", text="yerel", send_id="e" * 32)
        self.assertEqual(("e" * 32,), self.here_view().sent_ids)
        self.wait_same(nitro)
        self.assertEqual(("c" * 32,), self.seen(nitro).sent_ids)
        self.assertEqual("send_id_used", nitro.service.send({**press, "text": "başka"}).reason)

    def test_the_predators_own_window_asks_once_too_and_shares_no_id_with_the_nitro(self):
        nitro = self.open_nitro()
        here = [self.here("send_text", text="yerel", send_id="d" * 32) for _ in range(2)]
        self.assertEqual(here[0], here[1])
        self.assertIs(port.Command, type(here[0]), here[0])
        there = nitro.service.send({"name": "send_text", "text": "uzak", "send_id": "d" * 32})
        self.assertIs(port.Command, type(there), there)
        self.assertEqual((1, 1), self.asked("uzak"))
        self.assertEqual(1, self.texts(self.here_view()).count("yerel"))

    def test_an_old_service_still_takes_the_message(self):
        class Old(Line):
            refused = 0

            def open(self, request, timeout=None):
                if b"send_id" in (request.data or b""):  # it answers a field that it does not know with 400
                    self.refused += 1
                    return Answer(400, b"")
                return super().open(request, timeout)

        self.pair_nitro()
        line = Old(self)
        line.older = ("sent_ids",)  # its view names no accepted ids: that, and no 400, says it is an old one
        nitro = self.window(line)
        self.wait_view(nitro)
        self.assertIsNone(self.seen(nitro).sent_ids)
        for text in ("eski", "yine"):
            got = nitro.service.send({"name": "send_text", "text": text, "send_id": text[0].encode().hex() * 16})
            self.assertIs(port.Command, type(got), got)
            self.assertEqual((1, 1), self.asked(text))
        self.assertEqual(0, nitro.line.refused)  # the field is left out from the first send on
